"""Frozen Milestone 7 Phase 1 planning contracts and sanitized plan summaries.

Design invariants:
- Level 1 (`ExecutionLoopOrchestrator`) remains the default; Level 2 requires an
  explicit, human-constructed `BoundedPlanOptIn(explicit_level2_opt_in=True)`.
- Every model uses `ConfigDict(extra="forbid", frozen=True)` and enforces
  UTC-aware `datetime` fields (naive datetimes are rejected with `ValidationError`).
- `ActionPlan.plan_fingerprint()` cryptographically binds `plan_id`, `task_id`,
  user-visible `summary`, and every step's `(step_number, proposal_id,
  proposal_fingerprint, rationale)`.
- `ActionType.COMPLETE` is optional; when present, it may appear at most once
  and only as the final step, counting toward the step budget.
- `SanitizedPlanSummary` and `PlanRunResult` apply default pattern redaction on
  all free-text fields (and never expose raw parameter values or full 64-char
  digests); Phase 3's runner additionally applies the configured
  `SensitiveDataRedactor.from_settings(settings)` for registered literal secrets.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated, Literal, Protocol, runtime_checkable

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    field_validator,
    model_validator,
)

from jarvis.model.base import TokenUsage, VisualContext
from jarvis.orchestrator.models import (
    LoopAuditEvent,
    LoopStepRecord,
    SanitizedProposalSummary,
    TaskRunStatus,
    TerminalReasonCode,
)
from jarvis.safety.redaction import SensitiveDataRedactor
from jarvis.schemas import (
    ActionProposal,
    ActionType,
    ApprovalStatus,
    TargetStateSnapshot,
)

_DEFAULT_REDACTOR = SensitiveDataRedactor()


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _require_utc_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Datetime fields must be timezone-aware (UTC).")
    return value.astimezone(UTC)


AwareUTC = Annotated[datetime, AfterValidator(_require_utc_aware)]


class BoundedPlanOptIn(BaseModel):
    """Explicit, human-controlled per-run opt-in required for Level 2 bounded plan execution."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    explicit_level2_opt_in: Literal[True]
    max_plan_steps: StrictInt = Field(ge=1, le=100)
    authorized_by: str = Field(min_length=1)
    granted_at: AwareUTC = Field(default_factory=_utc_now)

    @field_validator("explicit_level2_opt_in", mode="before")
    @classmethod
    def _require_strict_bool_true(cls, value: object) -> bool:
        if type(value) is not bool or value is not True:
            raise ValueError("explicit_level2_opt_in must be the exact boolean True.")
        return True

    @field_validator("session_id", "task_id", "authorized_by")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Opt-in fields must not be blank.")
        return cleaned


class ActionPlan(BaseModel):
    """Deeply immutable, ordered, bounded multi-step action plan."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    plan_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    steps: tuple[ActionProposal, ...] = Field(min_length=1, max_length=100)
    summary: str = Field(min_length=1)
    created_at: AwareUTC = Field(default_factory=_utc_now)

    @field_validator("plan_id", "task_id", "summary")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("ActionPlan fields must not be blank.")
        return cleaned

    @model_validator(mode="after")
    def _validate_plan_structure(self) -> ActionPlan:
        seen_proposal_ids: set[str] = set()
        total = len(self.steps)
        for index, step in enumerate(self.steps, start=1):
            if step.step_number != index:
                raise ValueError(
                    f"ActionPlan steps must be numbered sequentially 1..{total}; "
                    f"step at position {index} has step_number={step.step_number}."
                )
            if step.task_id != self.task_id:
                raise ValueError(
                    f"Step {index} task_id '{step.task_id}' does not match "
                    f"plan task_id '{self.task_id}'."
                )
            if step.proposal_id in seen_proposal_ids:
                raise ValueError(
                    f"Duplicate proposal_id '{step.proposal_id}' in ActionPlan '{self.plan_id}'."
                )
            seen_proposal_ids.add(step.proposal_id)

            if step.action_type == ActionType.COMPLETE and index != total:
                raise ValueError(
                    "ActionType.COMPLETE may appear at most once and only as the final step."
                )
        return self

    def plan_fingerprint(self) -> str:
        """Compute deterministic SHA-256 over plan identity, user-visible summary, and all steps."""
        canonical = json.dumps(
            {
                "plan_id": self.plan_id,
                "task_id": self.task_id,
                "summary": self.summary,
                "steps": [
                    {
                        "step_number": step.step_number,
                        "proposal_id": step.proposal_id,
                        "proposal_fingerprint": step.payload_fingerprint(),
                        "rationale": step.rationale,
                    }
                    for step in self.steps
                ],
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class PlanRequest(BaseModel):
    """Immutable, provider-neutral request for a bounded multi-step `ActionPlan`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(min_length=1)
    task_description: str = Field(min_length=1)
    max_plan_steps: StrictInt = Field(ge=1, le=100)
    allowed_apps: tuple[str, ...] = Field(min_length=1)
    visual_context: VisualContext | None = None
    prior_outcomes: tuple[str, ...] = ()

    @field_validator("task_id", "task_description")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("PlanRequest fields must not be blank.")
        return cleaned

    @field_validator("allowed_apps")
    @classmethod
    def _validate_allowed_apps(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = tuple(dict.fromkeys(app.strip() for app in value if app.strip()))
        if not cleaned:
            raise ValueError("allowed_apps must include at least one non-empty app name.")
        return cleaned


class PlanProposalResult(BaseModel):
    """Validated bounded plan proposal alongside empirical latency and token telemetry."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    plan: ActionPlan
    provider: str = Field(min_length=1)
    model_name: str = Field(min_length=1)
    latency_ms: float = Field(ge=0.0)
    usage: TokenUsage = Field(default_factory=TokenUsage)
    raw_response_id: str | None = None


@runtime_checkable
class PlanProvider(Protocol):
    """Provider-neutral contract for generating structured `ActionPlan` candidates."""

    @property
    def provider_name(self) -> str:
        """Stable identifier for the underlying plan provider."""
        ...

    @property
    def model_name(self) -> str:
        """Configured model identifier used for plan generation."""
        ...

    def propose_plan(self, request: PlanRequest) -> PlanProposalResult:
        """Generate and validate a single bounded `ActionPlan` for `request`."""
        ...


class PlanApprovalDecision(BaseModel):
    """Immutable upfront human approval decision bound to a complete `ActionPlan`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    plan_id: str = Field(min_length=1)
    plan_fingerprint: str = Field(min_length=64, max_length=64)
    session_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    step_count: int = Field(ge=1)
    initial_target_snapshot: TargetStateSnapshot
    status: ApprovalStatus
    reason: str = ""
    decided_at: AwareUTC = Field(default_factory=_utc_now)
    expires_at: AwareUTC

    @field_validator("plan_id", "plan_fingerprint", "session_id", "task_id")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("PlanApprovalDecision identity fields must not be blank.")
        return cleaned

    @field_validator("reason")
    @classmethod
    def _redact_reason(cls, value: str) -> str:
        return _DEFAULT_REDACTOR.redact_text(value)

    @model_validator(mode="after")
    def _validate_expiry_window(self) -> PlanApprovalDecision:
        if self.expires_at <= self.decided_at:
            raise ValueError("PlanApprovalDecision expires_at must be strictly after decided_at.")
        return self

    @property
    def is_approved(self) -> bool:
        """Return True strictly when status is APPROVED."""
        return self.status == ApprovalStatus.APPROVED

    def is_expired(self, *, now: datetime | None = None) -> bool:
        """Return True if marked EXPIRED or at/past `expires_at` (`now >= expires_at`)."""
        if self.status == ApprovalStatus.EXPIRED:
            return True
        current = _require_utc_aware(now) if now is not None else _utc_now()
        return current >= self.expires_at

    def binding_key(self) -> tuple[str, str, str, str]:
        """Return the 4-tuple binding key preventing cross-task or cross-session plan reuse."""
        return (self.session_id, self.task_id, self.plan_id, self.plan_fingerprint)


class SanitizedPlanSummary(BaseModel):
    """Allowlisted, redacted summary of an `ActionPlan` (12-char fingerprint prefix only)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    plan_id: str = Field(min_length=1)
    plan_fingerprint_prefix: str = Field(min_length=12, max_length=12)
    step_count: int = Field(ge=1)
    steps: tuple[SanitizedProposalSummary, ...] = Field(min_length=1)
    redacted_summary: str = Field(min_length=1)

    @field_validator("plan_id", "plan_fingerprint_prefix", "redacted_summary")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("SanitizedPlanSummary fields must not be blank.")
        return cleaned

    @field_validator("redacted_summary")
    @classmethod
    def _redact_summary(cls, value: str) -> str:
        return _DEFAULT_REDACTOR.redact_text(value)

    @model_validator(mode="after")
    def _validate_step_count(self) -> SanitizedPlanSummary:
        if len(self.steps) != self.step_count:
            raise ValueError(
                f"SanitizedPlanSummary step_count ({self.step_count}) does not match "
                f"len(steps) ({len(self.steps)})."
            )
        return self

    @classmethod
    def from_plan(
        cls,
        plan: ActionPlan,
        redactor: SensitiveDataRedactor,
    ) -> SanitizedPlanSummary:
        """Build a sanitized summary from an ephemeral `ActionPlan`."""
        return cls(
            plan_id=plan.plan_id,
            plan_fingerprint_prefix=plan.plan_fingerprint()[:12],
            step_count=len(plan.steps),
            steps=tuple(
                SanitizedProposalSummary.from_proposal(step, redactor) for step in plan.steps
            ),
            redacted_summary=redactor.redact_text(plan.summary),
        )


class PlanRunResult(BaseModel):
    """Immutable, sanitized terminal result of a Level 2 bounded plan run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    redacted_task_description: str = Field(min_length=1)
    autonomy_level: Literal[2] = 2
    plan_summary: SanitizedPlanSummary | None = None
    plan_approved: bool = False
    terminal_status: TaskRunStatus
    reason_code: TerminalReasonCode
    reason: str = ""
    steps_planned: int = Field(default=0, ge=0)
    steps_attempted: int = Field(default=0, ge=0)
    steps_completed: int = Field(default=0, ge=0)
    step_records: tuple[LoopStepRecord, ...] = ()
    audit_events: tuple[LoopAuditEvent, ...] = ()
    total_latency_ms: float = Field(ge=0.0)
    total_prompt_tokens: int = Field(default=0, ge=0)
    total_completion_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    started_at: AwareUTC
    finished_at: AwareUTC

    @field_validator("redacted_task_description", "reason")
    @classmethod
    def _redact_text_fields(cls, value: str) -> str:
        return _DEFAULT_REDACTOR.redact_text(value)

    @model_validator(mode="after")
    def _validate_result_invariants(self) -> PlanRunResult:
        if self.finished_at < self.started_at:
            raise ValueError("PlanRunResult finished_at must be >= started_at.")
        if self.steps_completed > self.steps_attempted:
            raise ValueError("PlanRunResult steps_completed cannot exceed steps_attempted.")
        if len(self.step_records) != self.steps_attempted:
            raise ValueError(
                f"PlanRunResult len(step_records) ({len(self.step_records)}) must equal "
                f"steps_attempted ({self.steps_attempted})."
            )
        if self.steps_planned > 0 and self.steps_attempted > self.steps_planned:
            raise ValueError("PlanRunResult steps_attempted cannot exceed steps_planned.")
        if self.terminal_status == TaskRunStatus.COMPLETED:
            if not self.plan_approved:
                raise ValueError("COMPLETED PlanRunResult requires plan_approved=True.")
            if self.steps_planned < 1 or self.steps_completed != self.steps_planned:
                raise ValueError(
                    "COMPLETED PlanRunResult requires steps_planned >= 1 and "
                    "steps_completed == steps_planned."
                )
        return self
