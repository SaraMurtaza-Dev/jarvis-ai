"""Milestone 5 desktop execution contracts, authorizations, and typed exceptions.

Safety invariants (Milestone 5 Phase 5A):
- Real `click` and `type_text` are hard-disabled in M5 (`M5_ALLOWED_DESKTOP_ACTIONS`
  permits ONLY `noop`, `wait`, and `focus_app`) and cannot be unlocked by
  agent-generated parameters or configuration settings.
- Every desktop action requires a separate `RealDesktopAuthorization` distinct
  from screen-capture consent, Gemini-upload consent, and per-action approval.
- Partial execution is reported accurately with `auto_retry_allowed = False`.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Final, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from jarvis.safety.policy import BLOCKED_SENSITIVE_APPS
from jarvis.schemas import ActionProposal, ActionType, ApprovalDecision, TargetStateSnapshot

# Hard-coded M5 capability lock: real click and type_text cannot be enabled via
# config, environment variables, or agent-generated arguments in Milestone 5.
REAL_INPUT_ACTIONS_ENABLED: Final[bool] = False
M5_ALLOWED_DESKTOP_ACTIONS: Final[frozenset[ActionType]] = frozenset(
    {ActionType.NOOP, ActionType.WAIT, ActionType.FOCUS_APP}
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class DesktopExecutionError(Exception):
    """Base exception for desktop executor failures."""


class DesktopAuthorizationError(DesktopExecutionError, PermissionError):
    """Raised when explicit `RealDesktopAuthorization` is missing, mismatched, or revoked."""


class InputActionDisabledError(DesktopExecutionError, PermissionError):
    """Raised when real `click` or `type_text` is requested while disabled in M5."""


class TargetVerificationError(DesktopExecutionError):
    """Raised when live app/window/screen identity cannot be reliably established (fail-closed)."""


class TargetStateChangedError(DesktopExecutionError):
    """Raised when the live app, window, or screen state drifted since approval."""


class DesktopFailSafeTriggeredError(DesktopExecutionError):
    """Raised when a physical corner fail-safe or KeyboardInterrupt triggers emergency stop."""


class DesktopExecutionStatus(StrEnum):
    """Detailed disposition returned by `DesktopExecutionResult`."""

    EXECUTED = "executed"
    PARTIAL = "partial"
    ABORTED_INPUT_DISABLED = "aborted_input_disabled"
    ABORTED_UNAUTHORIZED = "aborted_unauthorized"
    ABORTED_TARGET_CHANGED = "aborted_target_changed"
    ABORTED_UNEXPECTED_FOCUS = "aborted_unexpected_focus"
    ABORTED_VERIFICATION_FAILED = "aborted_verification_failed"
    ABORTED_EMERGENCY_STOP = "aborted_emergency_stop"


class AppIdentity(BaseModel):
    """Stable frontmost macOS application identity without requiring full screen capture."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    app_name: str = Field(min_length=1)
    bundle_id: str = Field(min_length=1)
    pid: int = Field(gt=0)
    window_id: str = Field(min_length=1)
    window_title: str = Field(min_length=1)

    @field_validator("app_name", "bundle_id", "window_id", "window_title")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Application/window identity fields must not be blank.")
        return cleaned


class RealDesktopAuthorization(BaseModel):
    """Separate explicit human authorization required for any real desktop action in M5.

    Strictly distinct from `LOCAL_SCREEN_CAPTURE` consent, `SEND_VISUAL_TO_GEMINI`
    consent, and per-action `ApprovalDecision`. Only permits harmless Phase 5A
    actions (`noop`, `wait`, `focus_app`) on a single explicitly selected app.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    authorized_app: str = Field(min_length=1)
    authorized_bundle_id: str | None = None
    allowed_actions: tuple[ActionType, ...] = Field(
        default=(ActionType.NOOP, ActionType.WAIT, ActionType.FOCUS_APP),
        min_length=1,
    )
    authorized_by: str = Field(min_length=1)
    explicit_human_authorization: Literal[True] = True
    granted_at: datetime = Field(default_factory=_utc_now)

    @field_validator("session_id", "task_id", "authorized_app", "authorized_by")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Authorization fields must not be blank.")
        return cleaned

    @field_validator("authorized_app")
    @classmethod
    def _reject_blocked_sensitive_app(cls, value: str) -> str:
        if value.strip().lower() in BLOCKED_SENSITIVE_APPS:
            raise ValueError(
                f"Application '{value}' is prohibited for desktop authorization in MVP."
            )
        return value.strip()

    @field_validator("authorized_bundle_id")
    @classmethod
    def _normalize_bundle_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().lower()
        if not cleaned:
            raise ValueError("authorized_bundle_id must not be blank when provided.")
        return cleaned

    @field_validator("allowed_actions")
    @classmethod
    def _enforce_m5_action_lock(cls, value: tuple[ActionType, ...]) -> tuple[ActionType, ...]:
        deduped = tuple(dict.fromkeys(value))
        for action in deduped:
            if action not in M5_ALLOWED_DESKTOP_ACTIONS:
                raise ValueError(
                    f"Action '{action.value}' cannot be authorized in Milestone 5. "
                    "Real click and type_text require separate human authorization in a future milestone."
                )
        return deduped

    @model_validator(mode="after")
    def _require_bundle_id_for_focus_app(self) -> RealDesktopAuthorization:
        if ActionType.FOCUS_APP in self.allowed_actions and not self.authorized_bundle_id:
            raise ValueError(
                "authorized_bundle_id is required whenever 'focus_app' is authorized; "
                "do not rely solely on application names."
            )
        return self


class DesktopExecutionResult(BaseModel):
    """Immutable outcome record for desktop execution, including accurate partial-execution state."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(min_length=1)
    proposal_id: str = Field(min_length=1)
    step_number: int = Field(ge=1)
    action_type: ActionType
    status: DesktopExecutionStatus
    executed: bool
    partial: bool = False
    completed_chunks: int = Field(default=0, ge=0)
    total_chunks: int = Field(default=0, ge=0)
    approval_invalidated: bool = False
    auto_retry_allowed: Literal[False] = False
    verified_destination: AppIdentity | None = None
    detail: str = ""
    recorded_at: datetime = Field(default_factory=_utc_now)


@runtime_checkable
class TargetStateVerifier(Protocol):
    """Read-only verifier establishing stable live macOS app, window, and screen state."""

    def observe_target_state(self) -> TargetStateSnapshot:
        """Return live `(app_name, bundle_id, pid, window_id, window_title, screen_state_hash)`."""
        ...

    def observe_frontmost_app(self) -> AppIdentity:
        """Return live frontmost `(app_name, bundle_id, pid, window_id, window_title)`."""
        ...


@runtime_checkable
class DesktopExecutor(Protocol):
    """Contract for gated desktop execution (mocked in tests, tightly scoped in M5)."""

    def execute_approved(
        self,
        proposal: ActionProposal,
        decision: ApprovalDecision,
        *,
        authorization: RealDesktopAuthorization,
        now: datetime | None = None,
    ) -> DesktopExecutionResult:
        """Execute one approved action after full M4+M5 verification."""
        ...
