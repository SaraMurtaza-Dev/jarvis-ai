"""Whole-plan deterministic default-deny validator for Milestone 7 bounded plans.

Evaluates every step in an `ActionPlan` BEFORE presenting the plan for upfront
human approval:
- Rejects oversized plans (`len(plan.steps) > effective_max_steps`) with
  `TerminalReasonCode.PLAN_STEP_LIMIT_EXCEEDED`.
- Verifies task binding (`plan.task_id == task_id`).
- Runs `PermissionEngine.evaluate(step)` independently on every step.
- Hard-blocks `ActionType.CLICK` and `ActionType.TYPE_TEXT` (`REAL_INPUT_ACTIONS_ENABLED = False`)
  and any non-`COMPLETE` action outside `M5_ALLOWED_DESKTOP_ACTIONS`.
- Verifies desktop steps against `RealDesktopAuthorization` (`authorized_app`, `allowed_actions`).
- Fails closed on the entire plan if any single step fails validation.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from jarvis.executor.base import (
    M5_ALLOWED_DESKTOP_ACTIONS,
    REAL_INPUT_ACTIONS_ENABLED,
    RealDesktopAuthorization,
)
from jarvis.orchestrator.models import TerminalReasonCode
from jarvis.planning.models import ActionPlan
from jarvis.safety.policy import PermissionEngine, PolicyEvaluation
from jarvis.schemas import ActionType


class PlanValidationResult(BaseModel):
    """Immutable deterministic result of whole-plan validation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    allowed: bool
    reason_code: TerminalReasonCode | None = None
    reason: str = ""
    failed_step_number: int | None = Field(default=None, ge=1)
    step_evaluations: tuple[PolicyEvaluation, ...] = ()


class PlanValidator:
    """Independent default-deny validator for bounded multi-step `ActionPlan` candidates."""

    def __init__(
        self,
        *,
        task_id: str,
        permission_engine: PermissionEngine,
        authorization: RealDesktopAuthorization,
        effective_max_steps: int,
    ) -> None:
        cleaned_task = task_id.strip() if isinstance(task_id, str) else ""
        if not cleaned_task:
            raise ValueError("task_id must not be blank.")
        if (
            isinstance(effective_max_steps, bool)
            or not isinstance(effective_max_steps, int)
            or effective_max_steps < 1
        ):
            raise ValueError("effective_max_steps must be a positive integer >= 1.")

        self._task_id = cleaned_task
        self._permission_engine = permission_engine
        self._authorization = authorization
        self._effective_max_steps = effective_max_steps

    def validate(self, plan: ActionPlan) -> PlanValidationResult:
        """Validate all steps of `plan`; fail closed on the entire plan if any check fails."""
        if not isinstance(plan, ActionPlan):
            raise TypeError("PlanValidator.validate requires a Pydantic-validated ActionPlan.")

        if plan.task_id != self._task_id:
            return PlanValidationResult(
                allowed=False,
                reason_code=TerminalReasonCode.MODEL_VALIDATION_FAILED,
                reason=(
                    f"Plan task_id '{plan.task_id}' does not match bound task_id "
                    f"'{self._task_id}'."
                ),
            )

        if len(plan.steps) > self._effective_max_steps:
            return PlanValidationResult(
                allowed=False,
                reason_code=TerminalReasonCode.PLAN_STEP_LIMIT_EXCEEDED,
                reason=(
                    f"Plan contains {len(plan.steps)} steps, exceeding the effective "
                    f"step budget ({self._effective_max_steps})."
                ),
            )

        evaluations: list[PolicyEvaluation] = []
        auth_app = self._authorization.authorized_app.strip().lower()

        for step in plan.steps:
            policy_eval = self._permission_engine.evaluate(step)
            evaluations.append(policy_eval)

            if not policy_eval.allowed:
                if policy_eval.denial_code == "emergency_stop":
                    return PlanValidationResult(
                        allowed=False,
                        reason_code=TerminalReasonCode.EMERGENCY_STOP,
                        reason=f"Step {step.step_number} blocked: {policy_eval.reason}",
                        failed_step_number=step.step_number,
                        step_evaluations=tuple(evaluations),
                    )
                return PlanValidationResult(
                    allowed=False,
                    reason_code=TerminalReasonCode.POLICY_DENIED,
                    reason=(
                        f"Step {step.step_number} blocked by PermissionEngine "
                        f"({policy_eval.denial_code}): {policy_eval.reason}"
                    ),
                    failed_step_number=step.step_number,
                    step_evaluations=tuple(evaluations),
                )

            # Hard capability lock: real click & type_text remain permanently prohibited.
            if (
                step.action_type in (ActionType.CLICK, ActionType.TYPE_TEXT)
                and not REAL_INPUT_ACTIONS_ENABLED
            ) or (
                step.action_type != ActionType.COMPLETE
                and step.action_type not in M5_ALLOWED_DESKTOP_ACTIONS
            ):
                return PlanValidationResult(
                    allowed=False,
                    reason_code=TerminalReasonCode.ACTION_HARD_DISABLED,
                    reason=(
                        f"Step {step.step_number} action '{step.action_type.value}' is "
                        "hard-disabled (REAL_INPUT_ACTIONS_ENABLED=False)."
                    ),
                    failed_step_number=step.step_number,
                    step_evaluations=tuple(evaluations),
                )

            # Desktop steps must strictly match RealDesktopAuthorization scope.
            if step.action_type != ActionType.COMPLETE:
                if step.target_app.strip().lower() != auth_app:
                    return PlanValidationResult(
                        allowed=False,
                        reason_code=TerminalReasonCode.AUTHORIZATION_MISMATCH,
                        reason=(
                            f"Step {step.step_number} target_app '{step.target_app}' does not "
                            f"match authorized_app '{self._authorization.authorized_app}'."
                        ),
                        failed_step_number=step.step_number,
                        step_evaluations=tuple(evaluations),
                    )
                if step.action_type not in self._authorization.allowed_actions:
                    return PlanValidationResult(
                        allowed=False,
                        reason_code=TerminalReasonCode.AUTHORIZATION_MISMATCH,
                        reason=(
                            f"Step {step.step_number} action '{step.action_type.value}' is not "
                            "included in RealDesktopAuthorization.allowed_actions."
                        ),
                        failed_step_number=step.step_number,
                        step_evaluations=tuple(evaluations),
                    )

        return PlanValidationResult(
            allowed=True,
            reason="All plan steps passed schema, policy, capability, and authorization checks.",
            step_evaluations=tuple(evaluations),
        )
