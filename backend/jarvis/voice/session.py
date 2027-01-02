"""Bounded, fail-closed, push-to-talk VoiceSessionManager (M11 Phase 3).

Enforces:
- Explicit state machine transitions (`_ALLOWED_TRANSITIONS`).
- Single active voice turn per manager and a process-wide cap of
  `MAX_OUTSTANDING_VOICE_WORKERS = 1` (slot released ONLY when the underlying
  worker thread actually terminates).
- Separated `LOCAL_MICROPHONE_CAPTURE` and `SEND_AUDIO_TO_GEMINI` consents,
  rechecked before capture, at transmission boundaries, and continuously
  during active turns.
- Immediate turn invalidation on consent revocation or emergency stop, with
  late provider results discarded.
- Zero automatic retries, zero raw audio or transcript persistence, staging
  buffer disposal, configured secret redaction, and bounded FIFO metadata
  retention (`VoiceTurnMetadata` only).
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from jarvis.safety.consent import (
    AudioTransmissionConsentError,
    ConsentError,
    ConsentManager,
    ConsentRecord,
    ConsentScope,
    LocalMicrophoneConsentError,
)
from jarvis.safety.emergency import EmergencyStopController
from jarvis.safety.redaction import SensitiveDataRedactor
from jarvis.voice.base import (
    VoiceProviderError,
    VoiceSessionProvider,
    VoiceStateError,
    VoiceTimeoutError,
    VoiceUnavailableError,
)
from jarvis.voice.consent import ConsentedVoiceProvider
from jarvis.voice.models import (
    DEFAULT_RETAINED_VOICE_TURNS,
    MAX_RETAINED_VOICE_TURNS,
    VoiceConsentStatus,
    VoiceReasonCode,
    VoiceSessionSnapshot,
    VoiceSessionState,
    VoiceTaskDraft,
    VoiceTurnMetadata,
    VoiceTurnRequest,
    VoiceTurnResult,
    VoiceTurnStatus,
)

MAX_OUTSTANDING_VOICE_WORKERS = 1
DEFAULT_SESSION_TIMEOUT_SECONDS = 300
MIN_SESSION_TIMEOUT_SECONDS = 10
MAX_SESSION_TIMEOUT_SECONDS = 600
_POLL_INTERVAL_SECONDS = 0.01

_VOICE_WORKER_LOCK = threading.Lock()
_OUTSTANDING_VOICE_WORKERS = 0

_ALLOWED_TRANSITIONS: dict[VoiceSessionState, frozenset[VoiceSessionState]] = {
    VoiceSessionState.IDLE: frozenset(
        {
            VoiceSessionState.ARMED,
            VoiceSessionState.STOPPED,
            VoiceSessionState.ERROR,
        }
    ),
    VoiceSessionState.ARMED: frozenset(
        {
            VoiceSessionState.IDLE,
            VoiceSessionState.CAPTURING,
            VoiceSessionState.STOPPED,
            VoiceSessionState.ERROR,
        }
    ),
    VoiceSessionState.CAPTURING: frozenset(
        {
            VoiceSessionState.ARMED,
            VoiceSessionState.IDLE,
            VoiceSessionState.STREAMING,
            VoiceSessionState.STOPPED,
            VoiceSessionState.ERROR,
        }
    ),
    VoiceSessionState.STREAMING: frozenset(
        {
            VoiceSessionState.PROCESSING,
            VoiceSessionState.STOPPED,
            VoiceSessionState.ERROR,
        }
    ),
    VoiceSessionState.PROCESSING: frozenset(
        {
            VoiceSessionState.ARMED,
            VoiceSessionState.IDLE,
            VoiceSessionState.STOPPED,
            VoiceSessionState.ERROR,
        }
    ),
    VoiceSessionState.STOPPED: frozenset({VoiceSessionState.IDLE}),
    VoiceSessionState.ERROR: frozenset(
        {
            VoiceSessionState.IDLE,
            VoiceSessionState.STOPPED,
        }
    ),
}


def get_outstanding_voice_workers() -> int:
    """Return the current process-wide count of live voice provider worker threads."""
    with _VOICE_WORKER_LOCK:
        return _OUTSTANDING_VOICE_WORKERS


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _default_thread_factory(
    target: Callable[[], None],
    name: str,
) -> threading.Thread:
    return threading.Thread(target=target, name=name, daemon=True)


class VoiceSessionManager:
    """Bounded single-session push-to-talk manager with strict consent and stop isolation."""

    def __init__(
        self,
        *,
        provider: VoiceSessionProvider,
        consent_manager: ConsentManager,
        emergency_stop: EmergencyStopController,
        redactor: SensitiveDataRedactor | None = None,
        max_retained_turns: int = DEFAULT_RETAINED_VOICE_TURNS,
        session_timeout_seconds: int = DEFAULT_SESSION_TIMEOUT_SECONDS,
        clock: Callable[[], datetime] = _utc_now,
        monotonic_clock: Callable[[], float] = time.monotonic,
        thread_factory: Callable[[Callable[[], None], str], threading.Thread] = _default_thread_factory,
    ) -> None:
        if not isinstance(provider, VoiceSessionProvider):
            raise TypeError("provider must implement the VoiceSessionProvider protocol.")
        if type(max_retained_turns) is not int or not (
            1 <= max_retained_turns <= MAX_RETAINED_VOICE_TURNS
        ):
            raise ValueError(
                f"max_retained_turns must be an integer between 1 and {MAX_RETAINED_VOICE_TURNS}."
            )
        if type(session_timeout_seconds) is not int or not (
            MIN_SESSION_TIMEOUT_SECONDS <= session_timeout_seconds <= MAX_SESSION_TIMEOUT_SECONDS
        ):
            raise ValueError(
                f"session_timeout_seconds must be an integer between "
                f"{MIN_SESSION_TIMEOUT_SECONDS} and {MAX_SESSION_TIMEOUT_SECONDS}."
            )

        self._consented_provider = (
            provider
            if isinstance(provider, ConsentedVoiceProvider)
            else ConsentedVoiceProvider(provider, consent_manager)
        )
        self._consent = consent_manager
        self._emergency_stop = emergency_stop
        self._redactor = redactor or SensitiveDataRedactor()
        self._session_timeout_seconds = session_timeout_seconds
        self._clock = clock
        self._monotonic = monotonic_clock
        self._thread_factory = thread_factory

        self._state_lock = threading.Lock()
        self._turn_lock = threading.Lock()
        self._state = VoiceSessionState.IDLE
        self._active_task_id: str | None = None
        self._active_turn_id: str | None = None
        self._active_cancel_event: threading.Event | None = None
        self._active_consent_revoked_event: threading.Event | None = None
        self._session_started_monotonic: float | None = None
        self._recent_turns: deque[VoiceTurnMetadata] = deque(maxlen=max_retained_turns)

    @property
    def session_id(self) -> str:
        return self._emergency_stop.session_id

    @property
    def state(self) -> VoiceSessionState:
        with self._state_lock:
            if self._emergency_stop.is_triggered and self._state != VoiceSessionState.STOPPED:
                self._state = VoiceSessionState.STOPPED
            return self._state

    def _transition_locked(self, target: VoiceSessionState) -> None:
        if target == self._state:
            return
        allowed = _ALLOWED_TRANSITIONS.get(self._state, frozenset())
        if target not in allowed:
            raise VoiceStateError(
                f"Invalid voice state transition: '{self._state.value}' -> '{target.value}'.",
                reason_code=VoiceReasonCode.INVALID_STATE_TRANSITION,
            )
        self._state = target

    def transition_state(self, target: VoiceSessionState) -> VoiceSessionState:
        """Explicitly validate and apply a state transition under lock."""
        with self._state_lock:
            if self._emergency_stop.is_triggered and target != VoiceSessionState.STOPPED:
                self._state = VoiceSessionState.STOPPED
                raise VoiceStateError(
                    "Cannot transition out of STOPPED while emergency stop is active.",
                    reason_code=VoiceReasonCode.EMERGENCY_STOP,
                )
            self._transition_locked(target)
            return self._state

    def grant_consent(
        self,
        task_id: str,
        scope: ConsentScope,
        *,
        granted_by: str = "user",
    ) -> ConsentRecord:
        """Grant a voice consent scope and arm the session when local mic consent is granted."""
        if scope not in (
            ConsentScope.LOCAL_MICROPHONE_CAPTURE,
            ConsentScope.SEND_AUDIO_TO_GEMINI,
        ):
            raise ValueError(
                "VoiceSessionManager only manages LOCAL_MICROPHONE_CAPTURE and SEND_AUDIO_TO_GEMINI."
            )
        if self._emergency_stop.is_triggered:
            with self._state_lock:
                self._state = VoiceSessionState.STOPPED
            self._emergency_stop.assert_not_triggered()

        record = self._consent.grant(task_id, scope, granted_by=granted_by)
        with self._state_lock:
            if self._active_task_id is None:
                self._active_task_id = record.task_id
            if self._session_started_monotonic is None:
                self._session_started_monotonic = self._monotonic()
            if (
                scope == ConsentScope.LOCAL_MICROPHONE_CAPTURE
                and self._state == VoiceSessionState.IDLE
            ):
                self._transition_locked(VoiceSessionState.ARMED)
        return record

    def revoke_consent(
        self,
        task_id: str,
        scope: ConsentScope,
        *,
        revoked_by: str = "user",
    ) -> ConsentRecord:
        """Revoke a voice consent scope and immediately invalidate any active turn."""
        if scope not in (
            ConsentScope.LOCAL_MICROPHONE_CAPTURE,
            ConsentScope.SEND_AUDIO_TO_GEMINI,
        ):
            raise ValueError(
                "VoiceSessionManager only manages LOCAL_MICROPHONE_CAPTURE and SEND_AUDIO_TO_GEMINI."
            )
        record = self._consent.revoke(task_id, scope, revoked_by=revoked_by)
        with self._state_lock:
            if self._active_consent_revoked_event is not None:
                self._active_consent_revoked_event.set()
            if self._active_cancel_event is not None:
                self._active_cancel_event.set()
            if (
                scope == ConsentScope.LOCAL_MICROPHONE_CAPTURE
                and self._state == VoiceSessionState.ARMED
            ):
                self._transition_locked(VoiceSessionState.IDLE)
        return record

    def stop(self, *, reason: str = "User stopped voice session") -> VoiceSessionSnapshot:
        """Immediately stop any active voice turn and transition to STOPPED."""
        _ = self._redactor.redact_text(reason)
        with self._state_lock:
            if self._active_cancel_event is not None:
                self._active_cancel_event.set()
            if self._state != VoiceSessionState.STOPPED:
                self._transition_locked(VoiceSessionState.STOPPED)
        return self.snapshot()

    def trigger_emergency_stop(
        self,
        *,
        reason: str = "Emergency stop triggered.",
    ) -> VoiceSessionSnapshot:
        """Idempotently latch emergency stop, cancel any active turn, and lock STOPPED."""
        scrubbed_reason = self._redactor.redact_text(reason)
        self._emergency_stop.trigger(scrubbed_reason)
        with self._state_lock:
            if self._active_cancel_event is not None:
                self._active_cancel_event.set()
            self._state = VoiceSessionState.STOPPED
        return self.snapshot()

    def reset(self) -> VoiceSessionSnapshot:
        """Return a STOPPED or ERROR voice session to IDLE if emergency stop is clear."""
        with self._state_lock:
            if self._emergency_stop.is_triggered:
                self._state = VoiceSessionState.STOPPED
                raise VoiceStateError(
                    "Voice session cannot be reset while emergency stop is latched.",
                    reason_code=VoiceReasonCode.EMERGENCY_STOP,
                )
            if self._active_turn_id is not None:
                raise VoiceStateError(
                    "Cannot reset voice session while a turn is active.",
                    reason_code=VoiceReasonCode.ACTIVE_SESSION_CONFLICT,
                )
            if self._state in (VoiceSessionState.STOPPED, VoiceSessionState.ERROR):
                self._transition_locked(VoiceSessionState.IDLE)
            elif self._state != VoiceSessionState.IDLE:
                raise VoiceStateError(
                    f"Cannot reset voice session from state '{self._state.value}'.",
                    reason_code=VoiceReasonCode.INVALID_STATE_TRANSITION,
                )
            self._session_started_monotonic = None
        return self.snapshot()

    def shutdown(self) -> None:
        """Cancel any active turn during graceful application shutdown."""
        self.stop(reason="Application shutdown")

    def get_consent_status(self, task_id: str) -> VoiceConsentStatus:
        """Return the current separated consent snapshot for `task_id`."""
        return VoiceConsentStatus(
            session_id=self.session_id,
            task_id=task_id,
            local_microphone_capture=self._consent.has_consent(
                task_id, ConsentScope.LOCAL_MICROPHONE_CAPTURE
            ),
            send_audio_to_gemini=self._consent.has_consent(
                task_id, ConsentScope.SEND_AUDIO_TO_GEMINI
            ),
            emergency_stop_active=self._emergency_stop.is_triggered,
            updated_at=self._clock(),
        )

    def snapshot(self, *, task_id: str | None = None) -> VoiceSessionSnapshot:
        """Return a sanitized live snapshot for API and dashboard indicators."""
        with self._state_lock:
            if self._emergency_stop.is_triggered and self._state != VoiceSessionState.STOPPED:
                self._state = VoiceSessionState.STOPPED
            resolved_task = task_id or self._active_task_id
            consent_view = (
                self.get_consent_status(resolved_task) if resolved_task is not None else None
            )
            return VoiceSessionSnapshot(
                session_id=self.session_id,
                task_id=resolved_task,
                state=self._state,
                consent=consent_view,
                active_turn_id=self._active_turn_id,
                provider_name=self._consented_provider.provider_name,
                real_input_actions_enabled=False,
                voice_approvals_enabled=False,
                recent_turns=tuple(self._recent_turns),
                updated_at=self._clock(),
            )

    def _record_metadata(self, metadata: VoiceTurnMetadata) -> None:
        with self._state_lock:
            self._recent_turns.append(metadata)

    def _validate_provider_result_identity(
        self,
        request: VoiceTurnRequest,
        raw_result: VoiceTurnResult,
    ) -> str | None:
        mismatches: list[str] = []
        if raw_result.metadata.turn_id != request.turn_id:
            mismatches.append(
                f"metadata.turn_id '{raw_result.metadata.turn_id}' != '{request.turn_id}'"
            )
        if raw_result.metadata.session_id != request.session_id:
            mismatches.append(
                f"metadata.session_id '{raw_result.metadata.session_id}' != '{request.session_id}'"
            )
        if raw_result.metadata.task_id != request.task_id:
            mismatches.append(
                f"metadata.task_id '{raw_result.metadata.task_id}' != '{request.task_id}'"
            )
        if raw_result.task_draft is not None:
            if raw_result.task_draft.session_id != request.session_id:
                mismatches.append(
                    f"task_draft.session_id '{raw_result.task_draft.session_id}' != '{request.session_id}'"
                )
            if raw_result.task_draft.task_id != request.task_id:
                mismatches.append(
                    f"task_draft.task_id '{raw_result.task_draft.task_id}' != '{request.task_id}'"
                )
        if not mismatches:
            return None
        return self._redactor.redact_text(
            "Voice provider returned mismatched identifiers: " + "; ".join(mismatches)
        )

    def _sanitize_result(
        self,
        request: VoiceTurnRequest,
        raw_result: VoiceTurnResult,
        *,
        started_at: datetime,
        finished_at: datetime,
        duration_ms: float,
        latency_ms: float,
        audio_bytes_sent: int,
    ) -> VoiceTurnResult:
        redacted_transcript = self._redactor.redact_text(raw_result.redacted_user_transcript)
        redacted_reply = self._redactor.redact_text(raw_result.redacted_assistant_reply)
        sanitized_draft: VoiceTaskDraft | None = None
        if raw_result.task_draft is not None:
            sanitized_draft = VoiceTaskDraft(
                draft_id=raw_result.task_draft.draft_id,
                session_id=request.session_id,
                task_id=request.task_id,
                redacted_task_description=self._redactor.redact_text(
                    raw_result.task_draft.redacted_task_description
                ),
                suggested_app=(
                    self._redactor.redact_text(raw_result.task_draft.suggested_app)
                    if raw_result.task_draft.suggested_app is not None
                    else None
                ),
                requires_human_review=True,
                created_at=raw_result.task_draft.created_at,
            )
        metadata = VoiceTurnMetadata(
            turn_id=request.turn_id,
            session_id=request.session_id,
            task_id=request.task_id,
            status=VoiceTurnStatus.COMPLETED,
            reason_code=VoiceReasonCode.TURN_COMPLETED,
            provider_name=self._consented_provider.provider_name,
            model_name=self._consented_provider.model_name,
            audio_bytes_sent=audio_bytes_sent,
            audio_bytes_received=raw_result.metadata.audio_bytes_received,
            duration_ms=duration_ms,
            latency_ms=latency_ms,
            draft_created=sanitized_draft is not None,
            error_message=None,
            started_at=started_at,
            finished_at=finished_at,
        )
        return VoiceTurnResult(
            metadata=metadata,
            redacted_user_transcript=redacted_transcript,
            redacted_assistant_reply=redacted_reply,
            task_draft=sanitized_draft,
        )

    def _build_terminal_result(
        self,
        request: VoiceTurnRequest,
        *,
        status: VoiceTurnStatus,
        reason_code: VoiceReasonCode,
        started_at: datetime,
        finished_at: datetime,
        audio_bytes_sent: int,
        latency_ms: float,
        error_message: str | None = None,
    ) -> VoiceTurnResult:
        scrubbed_err = (
            self._redactor.redact_text(error_message) if error_message is not None else None
        )
        metadata = VoiceTurnMetadata(
            turn_id=request.turn_id,
            session_id=request.session_id,
            task_id=request.task_id,
            status=status,
            reason_code=reason_code,
            provider_name=self._consented_provider.provider_name,
            model_name=self._consented_provider.model_name,
            audio_bytes_sent=audio_bytes_sent,
            audio_bytes_received=0,
            duration_ms=request.audio_duration_seconds * 1000.0,
            latency_ms=max(0.0, latency_ms),
            draft_created=False,
            error_message=scrubbed_err,
            started_at=started_at,
            finished_at=finished_at,
        )
        return VoiceTurnResult(
            metadata=metadata,
            redacted_user_transcript="",
            redacted_assistant_reply="",
            task_draft=None,
        )

    def submit_turn(self, request: VoiceTurnRequest) -> VoiceTurnResult:
        """Process a single bounded push-to-talk voice turn with fail-closed safety gates."""
        if request.session_id != self.session_id:
            raise VoiceStateError(
                f"VoiceTurnRequest session_id '{request.session_id}' does not match "
                f"manager session_id '{self.session_id}'.",
                reason_code=VoiceReasonCode.INVALID_STATE_TRANSITION,
            )

        if not self._turn_lock.acquire(blocking=False):
            raise VoiceStateError(
                "Another voice turn is already active in this session.",
                reason_code=VoiceReasonCode.ACTIVE_SESSION_CONFLICT,
            )

        started_at = self._clock()
        t0 = self._monotonic()
        staging_buffer = bytearray()
        cancel_event = threading.Event()
        consent_revoked_event = threading.Event()
        mismatch_error_message: str | None = None

        try:
            # 1. Emergency stop precedence before any capture or state advance.
            if self._emergency_stop.is_triggered:
                with self._state_lock:
                    self._state = VoiceSessionState.STOPPED
                result = self._build_terminal_result(
                    request,
                    status=VoiceTurnStatus.EMERGENCY_STOPPED,
                    reason_code=VoiceReasonCode.EMERGENCY_STOP,
                    started_at=started_at,
                    finished_at=self._clock(),
                    audio_bytes_sent=0,
                    latency_ms=(self._monotonic() - t0) * 1000.0,
                    error_message="Emergency stop is active.",
                )
                self._record_metadata(result.metadata)
                return result

            # 2. Session lifetime enforcement.
            session_timed_out = False
            with self._state_lock:
                if self._session_started_monotonic is not None and (
                    self._monotonic() - self._session_started_monotonic
                    >= self._session_timeout_seconds
                ):
                    self._transition_locked(VoiceSessionState.STOPPED)
                    session_timed_out = True
            if session_timed_out:
                result = self._build_terminal_result(
                    request,
                    status=VoiceTurnStatus.TIMED_OUT,
                    reason_code=VoiceReasonCode.SESSION_TIMEOUT,
                    started_at=started_at,
                    finished_at=self._clock(),
                    audio_bytes_sent=0,
                    latency_ms=(self._monotonic() - t0) * 1000.0,
                    error_message="Voice session timeout exceeded.",
                )
                self._record_metadata(result.metadata)
                return result

            # 3. Missing LOCAL_MICROPHONE_CAPTURE before turn start -> stay IDLE, fail closed.
            try:
                self._consent.require_consent(
                    request.task_id, ConsentScope.LOCAL_MICROPHONE_CAPTURE
                )
            except (LocalMicrophoneConsentError, ConsentError) as exc:
                result = self._build_terminal_result(
                    request,
                    status=VoiceTurnStatus.CONSENT_DENIED,
                    reason_code=VoiceReasonCode.CONSENT_REQUIRED,
                    started_at=started_at,
                    finished_at=self._clock(),
                    audio_bytes_sent=0,
                    latency_ms=(self._monotonic() - t0) * 1000.0,
                    error_message=str(exc),
                )
                self._record_metadata(result.metadata)
                return result

            mic_generation = self._consent.get_grant_generation(
                request.task_id, ConsentScope.LOCAL_MICROPHONE_CAPTURE
            )
            if mic_generation is None:
                result = self._build_terminal_result(
                    request,
                    status=VoiceTurnStatus.CONSENT_DENIED,
                    reason_code=VoiceReasonCode.CONSENT_REQUIRED,
                    started_at=started_at,
                    finished_at=self._clock(),
                    audio_bytes_sent=0,
                    latency_ms=(self._monotonic() - t0) * 1000.0,
                    error_message="Local microphone capture consent is not active.",
                )
                self._record_metadata(result.metadata)
                return result

            # 4. Validate state is ARMED (or IDLE when consent was granted externally on ConsentManager).
            with self._state_lock:
                if self._state == VoiceSessionState.IDLE:
                    self._transition_locked(VoiceSessionState.ARMED)
                if self._state != VoiceSessionState.ARMED:
                    raise VoiceStateError(
                        f"Cannot start voice turn from state '{self._state.value}'.",
                        reason_code=VoiceReasonCode.INVALID_STATE_TRANSITION,
                    )
                if self._session_started_monotonic is None:
                    self._session_started_monotonic = t0
                self._active_task_id = request.task_id
                self._active_turn_id = request.turn_id
                self._active_cancel_event = cancel_event
                self._active_consent_revoked_event = consent_revoked_event
                self._transition_locked(VoiceSessionState.CAPTURING)

            # 5. Stage audio bytes in memory (cleared in finally) and recheck transmission consent.
            for chunk in request.audio_chunks:
                staging_buffer.extend(chunk.pcm_bytes)

            try:
                self._consent.require_consent(
                    request.task_id, ConsentScope.SEND_AUDIO_TO_GEMINI
                )
            except (AudioTransmissionConsentError, ConsentError) as exc:
                with self._state_lock:
                    next_state = (
                        VoiceSessionState.ARMED
                        if self._consent.is_grant_generation_active(
                            request.task_id,
                            ConsentScope.LOCAL_MICROPHONE_CAPTURE,
                            mic_generation,
                        )
                        else VoiceSessionState.IDLE
                    )
                    self._transition_locked(next_state)
                result = self._build_terminal_result(
                    request,
                    status=VoiceTurnStatus.CONSENT_DENIED,
                    reason_code=VoiceReasonCode.CONSENT_REQUIRED,
                    started_at=started_at,
                    finished_at=self._clock(),
                    audio_bytes_sent=0,
                    latency_ms=(self._monotonic() - t0) * 1000.0,
                    error_message=str(exc),
                )
                self._record_metadata(result.metadata)
                return result

            upload_generation = self._consent.get_grant_generation(
                request.task_id, ConsentScope.SEND_AUDIO_TO_GEMINI
            )
            if upload_generation is None or not self._consent.is_grant_generation_active(
                request.task_id,
                ConsentScope.LOCAL_MICROPHONE_CAPTURE,
                mic_generation,
            ):
                consent_revoked_event.set()
                cancel_event.set()
                with self._state_lock:
                    self._transition_locked(VoiceSessionState.STOPPED)
                result = self._build_terminal_result(
                    request,
                    status=VoiceTurnStatus.CANCELLED,
                    reason_code=VoiceReasonCode.CONSENT_REVOKED,
                    started_at=started_at,
                    finished_at=self._clock(),
                    audio_bytes_sent=0,
                    latency_ms=(self._monotonic() - t0) * 1000.0,
                    error_message="Voice consent revoked before transmission.",
                )
                self._record_metadata(result.metadata)
                return result

            # 6. Reserve process-wide single voice worker slot atomically.
            global _OUTSTANDING_VOICE_WORKERS
            with _VOICE_WORKER_LOCK:
                if _OUTSTANDING_VOICE_WORKERS >= MAX_OUTSTANDING_VOICE_WORKERS:
                    with self._state_lock:
                        self._transition_locked(VoiceSessionState.ERROR)
                    result = self._build_terminal_result(
                        request,
                        status=VoiceTurnStatus.FAILED,
                        reason_code=VoiceReasonCode.PROVIDER_UNAVAILABLE,
                        started_at=started_at,
                        finished_at=self._clock(),
                        audio_bytes_sent=0,
                        latency_ms=(self._monotonic() - t0) * 1000.0,
                        error_message="Voice provider worker slot is saturated.",
                    )
                    self._record_metadata(result.metadata)
                    return result
                _OUTSTANDING_VOICE_WORKERS += 1

            with self._state_lock:
                self._transition_locked(VoiceSessionState.STREAMING)
                self._transition_locked(VoiceSessionState.PROCESSING)

            done_event = threading.Event()
            outcome: dict[str, Any] = {"result": None, "error": None}
            audio_bytes = len(staging_buffer)

            def _is_consent_revoked() -> bool:
                if consent_revoked_event.is_set():
                    return True
                if not self._consent.is_grant_generation_active(
                    request.task_id,
                    ConsentScope.LOCAL_MICROPHONE_CAPTURE,
                    mic_generation,
                ) or not self._consent.is_grant_generation_active(
                    request.task_id,
                    ConsentScope.SEND_AUDIO_TO_GEMINI,
                    upload_generation,
                ):
                    consent_revoked_event.set()
                    cancel_event.set()
                    return True
                return False

            def _is_cancelled() -> bool:
                return (
                    self._emergency_stop.is_triggered
                    or _is_consent_revoked()
                    or cancel_event.is_set()
                )

            def _worker() -> None:
                global _OUTSTANDING_VOICE_WORKERS
                try:
                    raw = self._consented_provider.process_turn(
                        request,
                        is_cancelled=_is_cancelled,
                    )
                    if not _is_cancelled():
                        outcome["result"] = raw
                except BaseException as exc:  # noqa: BLE001
                    if not _is_cancelled():
                        outcome["error"] = exc
                finally:
                    with _VOICE_WORKER_LOCK:
                        _OUTSTANDING_VOICE_WORKERS -= 1
                    done_event.set()

            worker_started = False
            try:
                worker = self._thread_factory(_worker, f"jarvis-voice-{request.turn_id}")
                worker.start()
                worker_started = True
            except BaseException as start_exc:  # noqa: BLE001
                if not worker_started:
                    with _VOICE_WORKER_LOCK:
                        _OUTSTANDING_VOICE_WORKERS -= 1
                with self._state_lock:
                    self._transition_locked(VoiceSessionState.ERROR)
                result = self._build_terminal_result(
                    request,
                    status=VoiceTurnStatus.FAILED,
                    reason_code=VoiceReasonCode.PROVIDER_ERROR,
                    started_at=started_at,
                    finished_at=self._clock(),
                    audio_bytes_sent=0,
                    latency_ms=(self._monotonic() - t0) * 1000.0,
                    error_message=f"Failed to start voice worker: {start_exc}",
                )
                self._record_metadata(result.metadata)
                return result

            # 7. Poll until completion, emergency stop, consent revocation, cancel, or deadline.
            deadline = t0 + float(request.max_turn_seconds)
            session_deadline = (
                (self._session_started_monotonic + float(self._session_timeout_seconds))
                if self._session_started_monotonic is not None
                else deadline
            )

            while not done_event.is_set():
                if self._emergency_stop.is_triggered:
                    cancel_event.set()
                    with self._state_lock:
                        self._state = VoiceSessionState.STOPPED
                    result = self._build_terminal_result(
                        request,
                        status=VoiceTurnStatus.EMERGENCY_STOPPED,
                        reason_code=VoiceReasonCode.EMERGENCY_STOP,
                        started_at=started_at,
                        finished_at=self._clock(),
                        audio_bytes_sent=audio_bytes,
                        latency_ms=(self._monotonic() - t0) * 1000.0,
                        error_message="Voice turn aborted by emergency stop.",
                    )
                    self._record_metadata(result.metadata)
                    return result

                if _is_consent_revoked():
                    cancel_event.set()
                    with self._state_lock:
                        if self._state != VoiceSessionState.STOPPED:
                            self._transition_locked(VoiceSessionState.STOPPED)
                    result = self._build_terminal_result(
                        request,
                        status=VoiceTurnStatus.CANCELLED,
                        reason_code=VoiceReasonCode.CONSENT_REVOKED,
                        started_at=started_at,
                        finished_at=self._clock(),
                        audio_bytes_sent=audio_bytes,
                        latency_ms=(self._monotonic() - t0) * 1000.0,
                        error_message="Voice consent revoked during active turn.",
                    )
                    self._record_metadata(result.metadata)
                    return result

                if cancel_event.is_set():
                    with self._state_lock:
                        if self._state != VoiceSessionState.STOPPED:
                            self._transition_locked(VoiceSessionState.STOPPED)
                    result = self._build_terminal_result(
                        request,
                        status=VoiceTurnStatus.CANCELLED,
                        reason_code=VoiceReasonCode.USER_CANCELLED,
                        started_at=started_at,
                        finished_at=self._clock(),
                        audio_bytes_sent=audio_bytes,
                        latency_ms=(self._monotonic() - t0) * 1000.0,
                        error_message="Voice turn cancelled.",
                    )
                    self._record_metadata(result.metadata)
                    return result

                now_mono = self._monotonic()
                if now_mono >= session_deadline:
                    cancel_event.set()
                    with self._state_lock:
                        self._transition_locked(VoiceSessionState.STOPPED)
                    result = self._build_terminal_result(
                        request,
                        status=VoiceTurnStatus.TIMED_OUT,
                        reason_code=VoiceReasonCode.SESSION_TIMEOUT,
                        started_at=started_at,
                        finished_at=self._clock(),
                        audio_bytes_sent=audio_bytes,
                        latency_ms=(now_mono - t0) * 1000.0,
                        error_message="Voice session timeout exceeded.",
                    )
                    self._record_metadata(result.metadata)
                    return result

                if now_mono >= deadline:
                    cancel_event.set()
                    with self._state_lock:
                        self._transition_locked(VoiceSessionState.ERROR)
                    result = self._build_terminal_result(
                        request,
                        status=VoiceTurnStatus.TIMED_OUT,
                        reason_code=VoiceReasonCode.TURN_TIMEOUT,
                        started_at=started_at,
                        finished_at=self._clock(),
                        audio_bytes_sent=audio_bytes,
                        latency_ms=(now_mono - t0) * 1000.0,
                        error_message="Voice turn timed out waiting for provider response.",
                    )
                    self._record_metadata(result.metadata)
                    return result

                done_event.wait(timeout=_POLL_INTERVAL_SECONDS)

            # 8. Post-completion safety recheck before accepting provider result.
            if self._emergency_stop.is_triggered:
                with self._state_lock:
                    self._state = VoiceSessionState.STOPPED
                result = self._build_terminal_result(
                    request,
                    status=VoiceTurnStatus.EMERGENCY_STOPPED,
                    reason_code=VoiceReasonCode.EMERGENCY_STOP,
                    started_at=started_at,
                    finished_at=self._clock(),
                    audio_bytes_sent=audio_bytes,
                    latency_ms=(self._monotonic() - t0) * 1000.0,
                    error_message="Voice turn aborted by emergency stop.",
                )
                self._record_metadata(result.metadata)
                return result

            if _is_consent_revoked():
                with self._state_lock:
                    if self._state != VoiceSessionState.STOPPED:
                        self._transition_locked(VoiceSessionState.STOPPED)
                result = self._build_terminal_result(
                    request,
                    status=VoiceTurnStatus.CANCELLED,
                    reason_code=VoiceReasonCode.CONSENT_REVOKED,
                    started_at=started_at,
                    finished_at=self._clock(),
                    audio_bytes_sent=audio_bytes,
                    latency_ms=(self._monotonic() - t0) * 1000.0,
                    error_message="Voice consent revoked before turn completion.",
                )
                self._record_metadata(result.metadata)
                return result

            if cancel_event.is_set():
                with self._state_lock:
                    if self._state != VoiceSessionState.STOPPED:
                        self._transition_locked(VoiceSessionState.STOPPED)
                result = self._build_terminal_result(
                    request,
                    status=VoiceTurnStatus.CANCELLED,
                    reason_code=VoiceReasonCode.USER_CANCELLED,
                    started_at=started_at,
                    finished_at=self._clock(),
                    audio_bytes_sent=audio_bytes,
                    latency_ms=(self._monotonic() - t0) * 1000.0,
                    error_message="Voice turn cancelled.",
                )
                self._record_metadata(result.metadata)
                return result

            err = outcome["error"]
            if err is not None:
                if isinstance(err, ConsentError):
                    with self._state_lock:
                        self._transition_locked(VoiceSessionState.STOPPED)
                    status = VoiceTurnStatus.CONSENT_DENIED
                    code = VoiceReasonCode.CONSENT_REQUIRED
                elif isinstance(err, PermissionError) and self._emergency_stop.is_triggered:
                    with self._state_lock:
                        self._state = VoiceSessionState.STOPPED
                    status = VoiceTurnStatus.EMERGENCY_STOPPED
                    code = VoiceReasonCode.EMERGENCY_STOP
                elif isinstance(err, VoiceTimeoutError):
                    with self._state_lock:
                        self._transition_locked(VoiceSessionState.ERROR)
                    status = VoiceTurnStatus.TIMED_OUT
                    code = err.reason_code
                elif isinstance(err, VoiceUnavailableError):
                    with self._state_lock:
                        self._transition_locked(VoiceSessionState.ERROR)
                    status = VoiceTurnStatus.FAILED
                    code = err.reason_code
                elif isinstance(err, VoiceStateError):
                    with self._state_lock:
                        self._transition_locked(VoiceSessionState.ERROR)
                    status = VoiceTurnStatus.FAILED
                    code = err.reason_code
                else:
                    with self._state_lock:
                        self._transition_locked(VoiceSessionState.ERROR)
                    status = VoiceTurnStatus.FAILED
                    code = VoiceReasonCode.PROVIDER_ERROR
                result = self._build_terminal_result(
                    request,
                    status=status,
                    reason_code=code,
                    started_at=started_at,
                    finished_at=self._clock(),
                    audio_bytes_sent=audio_bytes,
                    latency_ms=(self._monotonic() - t0) * 1000.0,
                    error_message=str(err),
                )
                self._record_metadata(result.metadata)
                return result

            raw_result = outcome["result"]
            if not isinstance(raw_result, VoiceTurnResult):
                with self._state_lock:
                    self._transition_locked(VoiceSessionState.ERROR)
                result = self._build_terminal_result(
                    request,
                    status=VoiceTurnStatus.FAILED,
                    reason_code=VoiceReasonCode.PROVIDER_ERROR,
                    started_at=started_at,
                    finished_at=self._clock(),
                    audio_bytes_sent=audio_bytes,
                    latency_ms=(self._monotonic() - t0) * 1000.0,
                    error_message="Voice provider returned an invalid result object.",
                )
                self._record_metadata(result.metadata)
                return result

            mismatch_error_message = self._validate_provider_result_identity(
                request, raw_result
            )
            if mismatch_error_message is not None:
                with self._state_lock:
                    self._transition_locked(VoiceSessionState.ERROR)
                failed = self._build_terminal_result(
                    request,
                    status=VoiceTurnStatus.FAILED,
                    reason_code=VoiceReasonCode.PROVIDER_ERROR,
                    started_at=started_at,
                    finished_at=self._clock(),
                    audio_bytes_sent=audio_bytes,
                    latency_ms=(self._monotonic() - t0) * 1000.0,
                    error_message=mismatch_error_message,
                )
                self._record_metadata(failed.metadata)
            else:
                finished_at = self._clock()
                latency_ms = max(0.0, (self._monotonic() - t0) * 1000.0)
                sanitized = self._sanitize_result(
                    request,
                    raw_result,
                    started_at=started_at,
                    finished_at=finished_at,
                    duration_ms=request.audio_duration_seconds * 1000.0,
                    latency_ms=latency_ms,
                    audio_bytes_sent=audio_bytes,
                )
                with self._state_lock:
                    next_state = (
                        VoiceSessionState.ARMED
                        if self._consent.is_grant_generation_active(
                            request.task_id,
                            ConsentScope.LOCAL_MICROPHONE_CAPTURE,
                            mic_generation,
                        )
                        else VoiceSessionState.IDLE
                    )
                    self._transition_locked(next_state)
                self._record_metadata(sanitized.metadata)
                return sanitized
        finally:
            staging_buffer.clear()
            with self._state_lock:
                self._active_turn_id = None
                self._active_cancel_event = None
                self._active_consent_revoked_event = None
            self._turn_lock.release()

        raise VoiceProviderError(
            mismatch_error_message,
            reason_code=VoiceReasonCode.PROVIDER_ERROR,
        )
