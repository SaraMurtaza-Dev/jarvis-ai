"""Pydantic contracts for proposed actions, approvals, and mocked execution records.

Enforces ADR-002 mandatory schema validation prior to approval gating or execution.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

ScalarParameter = str | int | float | bool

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


class ActionType(StrEnum):
    """Low-risk candidate action types modeled as pure data schemas."""

    NOOP = "noop"
    FOCUS_APP = "focus_app"
    CLICK = "click"
    TYPE_TEXT = "type_text"
    WAIT = "wait"
    COMPLETE = "complete"


class ActionProposal(BaseModel):
    """Structured candidate action proposed for evaluation and human approval."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    proposal_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    step_number: int = Field(ge=1, le=1000)
    action_type: ActionType
    target_app: str = Field(min_length=1)
    parameters: dict[str, ScalarParameter] = Field(default_factory=dict)
    rationale: str = Field(min_length=1)
    created_at: datetime = Field(default_factory=_utc_now)

    @field_validator("proposal_id", "task_id", "target_app", "rationale")
    @classmethod
    def _strip_and_require_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be blank or whitespace-only.")
        return cleaned

    @field_validator("parameters")
    @classmethod
    def _reject_credential_parameters(
        cls, value: dict[str, ScalarParameter]
    ) -> dict[str, ScalarParameter]:
        for key in value:
            normalized_key = key.strip().lower()
            if not normalized_key:
                raise ValueError("Parameter keys must not be empty.")
            for forbidden in FORBIDDEN_PARAMETER_SUBSTRINGS:
                if forbidden in normalized_key:
                    raise ValueError(
                        f"Credential or secret parameter '{key}' is prohibited by safety policy."
                    )
        return value

    def payload_fingerprint(self) -> str:
        """Compute a deterministic SHA-256 fingerprint binding approval to payload fields."""
        canonical = json.dumps(
            {
                "proposal_id": self.proposal_id,
                "task_id": self.task_id,
                "step_number": self.step_number,
                "action_type": self.action_type.value,
                "target_app": self.target_app,
                "parameters": self.parameters,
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


class ApprovalDecision(BaseModel):
    """Immutable decision record produced by an approval gate for a specific proposal."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    proposal_id: str = Field(min_length=1)
    proposal_fingerprint: str = Field(min_length=64, max_length=64)
    status: ApprovalStatus
    reason: str = ""
    decided_at: datetime = Field(default_factory=_utc_now)

    @property
    def is_approved(self) -> bool:
        """Return True strictly when status is APPROVED."""
        return self.status == ApprovalStatus.APPROVED


class StepOutcomeStatus(StrEnum):
    """Terminal disposition of a single step in the Milestone 1 mocked loop."""

    EXECUTED_MOCK = "executed_mock"
    BLOCKED_VALIDATION = "blocked_validation"
    BLOCKED_UNAPPROVED = "blocked_unapproved"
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
