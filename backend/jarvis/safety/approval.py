"""Terminal approval gate with non-interfering timeouts, stop polling, and 5-tuple binding (M4)."""

from __future__ import annotations

import json
import select
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import IO, TYPE_CHECKING

from jarvis.config import JarvisSettings

if TYPE_CHECKING:
    from jarvis.planning.models import ActionPlan, PlanApprovalDecision
    from jarvis.planning.validator import PlanValidationResult
from jarvis.safety.emergency import EmergencyStopController
from jarvis.safety.policy import ActionRiskTier, PolicyEvaluation
from jarvis.safety.redaction import SensitiveDataRedactor
from jarvis.schemas import (
    ActionProposal,
    ApprovalDecision,
    ApprovalStatus,
    TargetStateSnapshot,
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class TerminalApprovalGate:
    """Interactive terminal `[y/N]` / higher-risk `[yes/N]` approval gate.

    - Default-deny on empty input, invalid input, EOF, error, or timeout.
    - Higher-risk actions (`click`, `type_text`) display an explicit `[HIGHER-RISK]`
      warning and require typing `'yes'` (not just `'y'`).
    - Supports non-blocking `select`-based stream reading (`input_stream`) so a
      timed-out prompt leaves zero background reader threads to interfere with
      subsequent prompts.
    - For custom injectable `input_fn` callables, isolates each prompt's response
      buffer and refuses overlapping prompts if a prior timed-out reader is still
      blocked (failing closed rather than allowing cross-prompt interference).
    - Binds every `ApprovalDecision` to `(session_id, task_id, proposal_id,
      step_number, proposal_fingerprint)` with an explicit `expires_at` timestamp.
    """

    def __init__(
        self,
        settings: JarvisSettings,
        *,
        emergency_stop: EmergencyStopController,
        redactor: SensitiveDataRedactor | None = None,
        input_fn: Callable[[str], str] | None = None,
        input_stream: IO[str] | None = None,
        output_fn: Callable[[str], None] = print,
        clock: Callable[[], datetime] = _utc_now,
        timeout_seconds: float | None = None,
        poll_interval_seconds: float = 0.01,
    ) -> None:
        if input_fn is not None and input_stream is not None:
            raise ValueError("Specify either input_fn or input_stream, not both.")

        self._settings = settings
        self._emergency_stop = emergency_stop
        self._redactor = redactor or SensitiveDataRedactor.from_settings(settings)
        self._input_fn = input_fn
        self._input_stream = input_stream if input_fn is None else None
        self._output_fn = output_fn
        self._clock = clock
        self._timeout_seconds = (
            float(timeout_seconds)
            if timeout_seconds is not None
            else float(settings.jarvis_approval_timeout_seconds)
        )
        if self._timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be > 0.")
        self._poll_interval_seconds = max(0.002, float(poll_interval_seconds))
        self._prompt_lock = threading.Lock()
        self._active_reader: threading.Thread | None = None

    def _build_decision(
        self,
        proposal: ActionProposal,
        policy_eval: PolicyEvaluation,
        status: ApprovalStatus,
        reason: str,
        *,
        target_snapshot: TargetStateSnapshot | None = None,
    ) -> ApprovalDecision:
        decided_at = self._clock()
        expires_at = decided_at + timedelta(seconds=self._timeout_seconds)
        return ApprovalDecision(
            proposal_id=proposal.proposal_id,
            proposal_fingerprint=proposal.payload_fingerprint(),
            status=status,
            reason=self._redactor.redact_text(reason),
            decided_at=decided_at,
            task_id=proposal.task_id,
            session_id=self._emergency_stop.session_id,
            step_number=proposal.step_number,
            expires_at=expires_at,
            risk_tier=policy_eval.risk_tier.value,
            target_snapshot=target_snapshot,
        )

    def _format_summary(
        self,
        proposal: ActionProposal,
        policy_eval: PolicyEvaluation,
        *,
        target_snapshot: TargetStateSnapshot | None = None,
    ) -> tuple[str, str]:
        redacted_params = self._redactor.redact_mapping(proposal.parameters)
        redacted_rationale = self._redactor.redact_text(proposal.rationale)
        risk_banner = (
            "[HIGHER-RISK ACTION]"
            if policy_eval.risk_tier == ActionRiskTier.ELEVATED
            else "[LOW-RISK ACTION]"
        )
        lines = [
            f"--- JARVIS Approval Request {risk_banner} ---",
            f"Session:     {self._emergency_stop.session_id}",
            f"Task / Step: {proposal.task_id} / step {proposal.step_number}",
            f"Proposal ID: {proposal.proposal_id} (fp={proposal.payload_fingerprint()[:12]})",
            f"Action:      {proposal.action_type.value} -> {proposal.target_app}",
            f"Parameters:  {json.dumps(redacted_params, sort_keys=True)}",
            f"Rationale:   {redacted_rationale}",
        ]
        if target_snapshot is not None:
            redacted_title = self._redactor.redact_text(target_snapshot.window_title)
            lines.append(
                f"Target:      {target_snapshot.app_name} ({target_snapshot.bundle_id}, "
                f"pid={target_snapshot.pid}, win={target_snapshot.window_id}, "
                f"title={redacted_title!r}, hash={target_snapshot.screen_state_hash[:12]})"
            )
        summary = "\n".join(lines)
        if policy_eval.requires_elevated_confirmation:
            prompt = "Higher-risk action — type 'yes' to approve (default deny) [yes/N]: "
        else:
            prompt = "Approve this action? [y/N]: "
        return summary, prompt

    def _read_from_selectable_stream(
        self,
        stream: IO[str],
        prompt: str,
    ) -> tuple[str | None, ApprovalStatus | None, str]:
        """Wait for input via `select.select` without leaving any background reader thread on timeout."""
        self._output_fn(prompt)
        deadline = time.monotonic() + self._timeout_seconds

        while True:
            if self._emergency_stop.is_triggered:
                return (
                    None,
                    ApprovalStatus.DENIED,
                    "Emergency stop triggered during terminal approval prompt.",
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return (
                    None,
                    ApprovalStatus.EXPIRED,
                    f"Approval prompt timed out after {self._timeout_seconds:.1f}s.",
                )
            wait_time = min(self._poll_interval_seconds, remaining)
            try:
                ready, _, _ = select.select([stream], [], [], wait_time)
            except KeyboardInterrupt:
                self._emergency_stop.trigger("KeyboardInterrupt during approval prompt.")
                return (
                    None,
                    ApprovalStatus.DENIED,
                    "Approval interrupted by KeyboardInterrupt; emergency stop latched.",
                )
            except (OSError, ValueError) as exc:
                return (
                    None,
                    ApprovalStatus.DENIED,
                    f"Approval stream error ({type(exc).__name__}); defaulting to deny.",
                )

            if ready:
                try:
                    line = stream.readline()
                except KeyboardInterrupt:
                    self._emergency_stop.trigger("KeyboardInterrupt during approval prompt.")
                    return (
                        None,
                        ApprovalStatus.DENIED,
                        "Approval interrupted by KeyboardInterrupt; emergency stop latched.",
                    )
                except OSError as exc:
                    return (
                        None,
                        ApprovalStatus.DENIED,
                        f"Approval stream read failed ({type(exc).__name__}); defaulting to deny.",
                    )
                if line == "":
                    return (
                        None,
                        ApprovalStatus.DENIED,
                        "Approval stream reached EOF; defaulting to deny.",
                    )
                return line, None, ""

    def _read_from_input_fn(
        self,
        input_fn: Callable[[str], str],
        prompt: str,
    ) -> tuple[str | None, ApprovalStatus | None, str]:
        """Read via an injectable `input_fn` while preventing timed-out threads from interfering."""
        if self._active_reader is not None and self._active_reader.is_alive():
            return (
                None,
                ApprovalStatus.DENIED,
                "Previous timed-out approval prompt reader is still active; failing closed "
                "to prevent input interference.",
            )

        response_box: dict[str, object] = {}
        done_event = threading.Event()
        cancelled = threading.Event()

        def _read_input() -> None:
            try:
                answer = input_fn(prompt)
                if not cancelled.is_set():
                    response_box["answer"] = answer
            except BaseException as exc:  # noqa: BLE001 - capture EOFError / KeyboardInterrupt
                if not cancelled.is_set():
                    response_box["error"] = exc
            finally:
                done_event.set()

        reader = threading.Thread(target=_read_input, daemon=True)
        self._active_reader = reader
        reader.start()

        deadline = time.monotonic() + self._timeout_seconds
        while not done_event.is_set():
            if self._emergency_stop.is_triggered:
                cancelled.set()
                return (
                    None,
                    ApprovalStatus.DENIED,
                    "Emergency stop triggered during terminal approval prompt.",
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                cancelled.set()
                return (
                    None,
                    ApprovalStatus.EXPIRED,
                    f"Approval prompt timed out after {self._timeout_seconds:.1f}s.",
                )
            done_event.wait(timeout=min(self._poll_interval_seconds, remaining))

        self._active_reader = None

        if self._emergency_stop.is_triggered:
            return (
                None,
                ApprovalStatus.DENIED,
                "Emergency stop triggered during terminal approval prompt.",
            )

        if "error" in response_box:
            err = response_box["error"]
            if isinstance(err, KeyboardInterrupt):
                self._emergency_stop.trigger("KeyboardInterrupt during approval prompt.")
                return (
                    None,
                    ApprovalStatus.DENIED,
                    "Approval interrupted by KeyboardInterrupt; emergency stop latched.",
                )
            return (
                None,
                ApprovalStatus.DENIED,
                f"Approval input failed ({type(err).__name__}); defaulting to deny.",
            )

        return str(response_box.get("answer", "")), None, ""

    def request_approval(
        self,
        proposal: ActionProposal,
        policy_eval: PolicyEvaluation,
        *,
        target_snapshot: TargetStateSnapshot | None = None,
    ) -> ApprovalDecision:
        """Prompt the user in the terminal with reliable timeout and emergency-stop handling."""
        if not isinstance(proposal, ActionProposal):
            raise TypeError("TerminalApprovalGate requires a validated ActionProposal.")
        if not isinstance(policy_eval, PolicyEvaluation):
            raise TypeError("TerminalApprovalGate requires a PolicyEvaluation.")
        if target_snapshot is not None and not isinstance(target_snapshot, TargetStateSnapshot):
            raise TypeError("target_snapshot must be a TargetStateSnapshot or None.")

        with self._prompt_lock:
            if not policy_eval.allowed:
                return self._build_decision(
                    proposal,
                    policy_eval,
                    ApprovalStatus.DENIED,
                    f"Blocked by PermissionEngine: {policy_eval.reason}",
                    target_snapshot=target_snapshot,
                )

            if self._emergency_stop.is_triggered:
                return self._build_decision(
                    proposal,
                    policy_eval,
                    ApprovalStatus.DENIED,
                    "Emergency stop is latched before approval prompt.",
                    target_snapshot=target_snapshot,
                )

            summary, prompt = self._format_summary(
                proposal,
                policy_eval,
                target_snapshot=target_snapshot,
            )
            self._output_fn(summary)

            if self._input_stream is not None:
                raw_text, early_status, early_reason = self._read_from_selectable_stream(
                    self._input_stream,
                    prompt,
                )
            elif self._input_fn is not None:
                raw_text, early_status, early_reason = self._read_from_input_fn(
                    self._input_fn,
                    prompt,
                )
            else:
                raw_text, early_status, early_reason = self._read_from_selectable_stream(
                    sys.stdin,
                    prompt,
                )

            if early_status is not None:
                return self._build_decision(
                    proposal,
                    policy_eval,
                    early_status,
                    early_reason,
                    target_snapshot=target_snapshot,
                )

            # Final emergency-stop check before issuing APPROVED.
            if self._emergency_stop.is_triggered:
                return self._build_decision(
                    proposal,
                    policy_eval,
                    ApprovalStatus.DENIED,
                    "Emergency stop triggered during terminal approval prompt.",
                    target_snapshot=target_snapshot,
                )

            raw_answer = (raw_text or "").strip().lower()
            if policy_eval.requires_elevated_confirmation:
                if raw_answer == "yes":
                    return self._build_decision(
                        proposal,
                        policy_eval,
                        ApprovalStatus.APPROVED,
                        "Explicit 'yes' confirmation granted for higher-risk action.",
                        target_snapshot=target_snapshot,
                    )
                return self._build_decision(
                    proposal,
                    policy_eval,
                    ApprovalStatus.DENIED,
                    "Higher-risk action requires explicit 'yes' confirmation; denied.",
                    target_snapshot=target_snapshot,
                )

            if raw_answer in ("y", "yes"):
                return self._build_decision(
                    proposal,
                    policy_eval,
                    ApprovalStatus.APPROVED,
                    "Explicit user approval granted in terminal.",
                    target_snapshot=target_snapshot,
                )

            return self._build_decision(
                proposal,
                policy_eval,
                ApprovalStatus.DENIED,
                "User denied or provided non-affirmative response.",
                target_snapshot=target_snapshot,
            )

    def _build_plan_decision(
        self,
        plan: ActionPlan,
        initial_target_snapshot: TargetStateSnapshot,
        status: ApprovalStatus,
        reason: str,
    ) -> PlanApprovalDecision:
        from jarvis.planning.models import PlanApprovalDecision

        decided_at = self._clock()
        expires_at = decided_at + timedelta(seconds=self._timeout_seconds)
        return PlanApprovalDecision(
            plan_id=plan.plan_id,
            plan_fingerprint=plan.plan_fingerprint(),
            session_id=self._emergency_stop.session_id,
            task_id=plan.task_id,
            step_count=len(plan.steps),
            initial_target_snapshot=initial_target_snapshot,
            status=status,
            reason=self._redactor.redact_text(reason),
            decided_at=decided_at,
            expires_at=expires_at,
        )

    def _format_plan_summary(
        self,
        plan: ActionPlan,
        initial_target_snapshot: TargetStateSnapshot,
    ) -> tuple[str, str]:
        redacted_summary = self._redactor.redact_text(plan.summary)
        redacted_title = self._redactor.redact_text(initial_target_snapshot.window_title)
        lines = [
            "--- JARVIS Bounded Plan Approval Request [LEVEL 2 OPT-IN] ---",
            f"Session:     {self._emergency_stop.session_id}",
            f"Task / Plan: {plan.task_id} / {plan.plan_id} (fp={plan.plan_fingerprint()[:12]})",
            f"Steps:       {len(plan.steps)}",
            f"Summary:     {redacted_summary}",
            f"Target:      {initial_target_snapshot.app_name} ({initial_target_snapshot.bundle_id}, "
            f"pid={initial_target_snapshot.pid}, win={initial_target_snapshot.window_id}, "
            f"title={redacted_title!r}, hash={initial_target_snapshot.screen_state_hash[:12]})",
        ]
        for step in plan.steps:
            redacted_params = self._redactor.redact_mapping(step.parameters)
            redacted_rationale = self._redactor.redact_text(step.rationale)
            lines.append(
                f"  Step {step.step_number}: {step.action_type.value} -> {step.target_app} "
                f"params={json.dumps(redacted_params, sort_keys=True)} "
                f"({redacted_rationale})"
            )
        prompt = "Approve this bounded multi-step plan? Type 'yes' to approve (default deny) [yes/N]: "
        return "\n".join(lines), prompt

    def request_plan_approval(
        self,
        plan: ActionPlan,
        validation: PlanValidationResult,
        *,
        initial_target_snapshot: TargetStateSnapshot,
    ) -> PlanApprovalDecision:
        """Prompt the user upfront for explicit Level 2 bounded plan approval (default-deny)."""
        from jarvis.planning.models import ActionPlan
        from jarvis.planning.validator import PlanValidationResult

        if not isinstance(plan, ActionPlan):
            raise TypeError("TerminalApprovalGate.request_plan_approval requires an ActionPlan.")
        if not isinstance(validation, PlanValidationResult):
            raise TypeError(
                "TerminalApprovalGate.request_plan_approval requires a PlanValidationResult."
            )
        if not isinstance(initial_target_snapshot, TargetStateSnapshot):
            raise TypeError(
                "initial_target_snapshot must be a TargetStateSnapshot for plan approval."
            )

        with self._prompt_lock:
            if not validation.allowed:
                return self._build_plan_decision(
                    plan,
                    initial_target_snapshot,
                    ApprovalStatus.DENIED,
                    f"Blocked by PlanValidator: {validation.reason}",
                )

            if self._emergency_stop.is_triggered:
                return self._build_plan_decision(
                    plan,
                    initial_target_snapshot,
                    ApprovalStatus.DENIED,
                    "Emergency stop is latched before plan approval prompt.",
                )

            summary, prompt = self._format_plan_summary(plan, initial_target_snapshot)
            self._output_fn(summary)

            if self._input_stream is not None:
                raw_text, early_status, early_reason = self._read_from_selectable_stream(
                    self._input_stream,
                    prompt,
                )
            elif self._input_fn is not None:
                raw_text, early_status, early_reason = self._read_from_input_fn(
                    self._input_fn,
                    prompt,
                )
            else:
                raw_text, early_status, early_reason = self._read_from_selectable_stream(
                    sys.stdin,
                    prompt,
                )

            if early_status is not None:
                return self._build_plan_decision(
                    plan,
                    initial_target_snapshot,
                    early_status,
                    early_reason,
                )

            if self._emergency_stop.is_triggered:
                return self._build_plan_decision(
                    plan,
                    initial_target_snapshot,
                    ApprovalStatus.DENIED,
                    "Emergency stop triggered during terminal plan approval prompt.",
                )

            raw_answer = (raw_text or "").strip().lower()
            if raw_answer == "yes":
                return self._build_plan_decision(
                    plan,
                    initial_target_snapshot,
                    ApprovalStatus.APPROVED,
                    "Explicit 'yes' confirmation granted for bounded multi-step plan.",
                )

            return self._build_plan_decision(
                plan,
                initial_target_snapshot,
                ApprovalStatus.DENIED,
                "Bounded plan approval requires explicit 'yes' confirmation; denied.",
            )
