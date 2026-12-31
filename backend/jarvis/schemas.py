"""Pydantic contracts for proposed actions, approvals, and mocked execution records.

Enforces ADR-002 mandatory schema validation prior to approval gating or execution.
All `ActionProposal` payloads—including nested parameter structures—are deeply
immutable so approved proposals cannot be mutated in-place after validation.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, PlainValidator, field_validator

ScalarParameter = str | int | float | bool
type FrozenParameterValue = (
    ScalarParameter
    | tuple[FrozenParameterValue, ...]
    | Mapping[str, FrozenParameterValue]
)

FORBIDDEN_PARAMETER_SUBSTRINGS: tuple[str, ...] = (
    "password",
    "passcode",
    "secret",
    "api_key",
    "apikey",
    "token",
    "credential",
    "private_key",
    "pin",
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _validate_and_freeze_parameter_value(value: Any) -> FrozenParameterValue:
    """Recursively validate and convert parameter values into deeply immutable objects."""
    if isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        frozen_dict: dict[str, FrozenParameterValue] = {}
        for raw_key, nested_val in value.items():
            if not isinstance(raw_key, str):
                raise ValueError("All parameter keys must be strings.")
            normalized_key = raw_key.strip().lower()
            if not normalized_key:
                raise ValueError("Parameter keys must not be empty.")
            for forbidden in FORBIDDEN_PARAMETER_SUBSTRINGS:
                if forbidden in normalized_key:
                    raise ValueError(
                        f"Credential or secret parameter '{raw_key}' is prohibited by safety policy."
                    )
            frozen_dict[raw_key] = _validate_and_freeze_parameter_value(nested_val)
        return MappingProxyType(frozen_dict)
    if isinstance(value, (list, tuple)):
        return tuple(_validate_and_freeze_parameter_value(item) for item in value)
    raise ValueError(
        f"Unsupported parameter value type '{type(value).__name__}'. "
        "Allowed types: str, int, float, bool, mapping, or sequence."
    )


def _to_plain_json_data(value: Any) -> Any:
    """Recursively convert frozen MappingProxyType/tuple structures to JSON-serializable data."""
    if isinstance(value, Mapping):
        return {k: _to_plain_json_data(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_to_plain_json_data(item) for item in value]
    return value


class ActionType(StrEnum):
    """Low-risk candidate action types modeled as pure data schemas."""

    NOOP = "noop"
    FOCUS_APP = "focus_app"
    CLICK = "click"
    TYPE_TEXT = "type_text"
    WAIT = "wait"
    COMPLETE = "complete"


def _validate_and_freeze_parameters(value: Any) -> Mapping[str, FrozenParameterValue]:
    if value is None:
        return MappingProxyType({})
    if not isinstance(value, Mapping):
        raise ValueError("parameters must be a mapping.")
    frozen = _validate_and_freeze_parameter_value(value)
    assert isinstance(frozen, MappingProxyType)
    return frozen


FrozenParameters = Annotated[
    Mapping[str, Any],
    PlainValidator(_validate_and_freeze_parameters),
    PlainSerializer(_to_plain_json_data, return_type=dict[str, Any]),
]


class ActionProposal(BaseModel):
    """Deeply immutable structured candidate action proposed for evaluation and human approval."""

    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True)

    proposal_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    step_number: int = Field(ge=1, le=1000)
    action_type: ActionType
    target_app: str = Field(min_length=1)
    parameters: FrozenParameters = Field(default_factory=lambda: MappingProxyType({}))
    rationale: str = Field(min_length=1)
    created_at: datetime = Field(default_factory=_utc_now)

    @field_validator("proposal_id", "task_id", "target_app", "rationale")
    @classmethod
    def _strip_and_require_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be blank or whitespace-only.")
        return cleaned

    def payload_fingerprint(self) -> str:
        """Compute a deterministic SHA-256 fingerprint binding approval to payload fields."""
        canonical = json.dumps(
            {
                "proposal_id": self.proposal_id,
                "task_id": self.task_id,
                "step_number": self.step_number,
                "action_type": self.action_type.value,
                "target_app": self.target_app,
                "parameters": _to_plain_json_data(self.parameters),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ApprovalStatus(StrEnum):
    """Outcome of an approval gate check."""

    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"


class TargetStateSnapshot(BaseModel):
    """Immutable snapshot of stable macOS target identity and observed screen state.

    Binds action approvals to stable application and window identifiers
    (`app_name`, `bundle_id`, `pid`, `window_id`, `window_title`) plus the
    observed `screen_state_hash` so drift or ambiguous identity fails closed.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    app_name: str = Field(min_length=1)
    bundle_id: str = Field(min_length=1)
    pid: int = Field(gt=0)
    window_id: str = Field(min_length=1)
    window_title: str = Field(min_length=1)
    screen_state_hash: str = Field(min_length=64, max_length=64)
    captured_at: datetime = Field(default_factory=_utc_now)

    @field_validator("app_name", "bundle_id", "window_id", "window_title", "screen_state_hash")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Target identity fields must not be blank.")
        return cleaned

    def identity_tuple(self) -> tuple[str, str, int, str, str, str]:
        """Return normalized identity tuple for deterministic comparison."""
        return (
            self.app_name.lower(),
            self.bundle_id.lower(),
            self.pid,
            self.window_id,
            self.window_title,
            self.screen_state_hash.lower(),
        )


class ApprovalDecision(BaseModel):
    """Immutable decision record produced by an approval gate for a specific proposal.

    In M4+, approvals are bound to `(session_id, task_id, proposal_id, step_number,
    proposal_fingerprint)` and carry an explicit `expires_at` deadline. In M5+,
    desktop execution approvals additionally bind to `target_snapshot`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    proposal_id: str = Field(min_length=1)
    proposal_fingerprint: str = Field(min_length=64, max_length=64)
    status: ApprovalStatus
    reason: str = ""
    decided_at: datetime = Field(default_factory=_utc_now)
    task_id: str | None = None
    session_id: str | None = None
    step_number: int | None = Field(default=None, ge=1)
    expires_at: datetime | None = None
    risk_tier: str | None = None
    target_snapshot: TargetStateSnapshot | None = None

    @property
    def is_approved(self) -> bool:
        """Return True strictly when status is APPROVED."""
        return self.status == ApprovalStatus.APPROVED

    def is_expired(self, *, now: datetime | None = None) -> bool:
        """Return True if marked EXPIRED or past `expires_at`."""
        if self.status == ApprovalStatus.EXPIRED:
            return True
        if self.expires_at is None:
            return False
        current = now or _utc_now()
        return current >= self.expires_at

    def binding_key(self) -> tuple[str | None, str | None, str, int | None, str]:
        """Return the 5-tuple binding key preventing cross-task or cross-session reuse."""
        return (
            self.session_id,
            self.task_id,
            self.proposal_id,
            self.step_number,
            self.proposal_fingerprint,
        )


class StepOutcomeStatus(StrEnum):
    """Terminal disposition of a single step in the loop."""

    EXECUTED_MOCK = "executed_mock"
    EXECUTED_DESKTOP = "executed_desktop"
    PARTIAL_EXECUTION = "partial_execution"
    BLOCKED_VALIDATION = "blocked_validation"
    BLOCKED_POLICY = "blocked_policy"
    BLOCKED_CONSENT = "blocked_consent"
    BLOCKED_RATE_OR_TIME_LIMIT = "blocked_rate_or_time_limit"
    BLOCKED_MODEL_ERROR = "blocked_model_error"
    BLOCKED_STEP_MISMATCH = "blocked_step_mismatch"
    BLOCKED_UNAPPROVED = "blocked_unapproved"
    BLOCKED_TARGET_CHANGED = "blocked_target_changed"
    BLOCKED_EMERGENCY_STOP = "blocked_emergency_stop"
    BLOCKED_STEP_LIMIT = "blocked_step_limit"


class MockExecutionRecord(BaseModel):
    """Audit record produced by the Milestone 1 mocked loop."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(min_length=1)
    proposal_id: str | None = None
    step_number: int = Field(ge=1)
    outcome: StepOutcomeStatus
    executed: bool
    detail: str
    recorded_at: datetime = Field(default_factory=_utc_now)
