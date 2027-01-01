"""Deterministic mocked unit & safety tests for Milestone 11 Phase 3 Voice Core.

Zero live Gemini calls, zero microphone activation, zero audio recording, zero
SQLite writes, and REAL_INPUT_ACTIONS_ENABLED remains False.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from jarvis.executor.base import REAL_INPUT_ACTIONS_ENABLED
from jarvis.safety.consent import (
    AudioTransmissionConsentError,
    ConsentManager,
    ConsentScope,
    LocalMicrophoneConsentError,
    LocalScreenConsentError,
    VisualTransmissionConsentError,
)
from jarvis.safety.emergency import EmergencyStopController
from jarvis.safety.redaction import REDACTED_PLACEHOLDER, SensitiveDataRedactor
from jarvis.voice import (
    MAX_AUDIO_CHUNK_BYTES,
    MAX_OUTSTANDING_VOICE_WORKERS,
    MAX_TURN_AUDIO_BYTES,
    AudioChunk,
    AudioFormatSpec,
    ConsentedVoiceProvider,
    VoiceProviderError,
    VoiceReasonCode,
    VoiceSessionManager,
    VoiceSessionSnapshot,
    VoiceSessionState,
    VoiceStateError,
    VoiceTaskDraft,
    VoiceTurnMetadata,
    VoiceTurnRequest,
    VoiceTurnResult,
    VoiceTurnStatus,
    get_outstanding_voice_workers,
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _make_pcm_chunks(
    total_bytes: int,
    *,
    sample_rate_hz: int = 16000,
    chunk_size: int = MAX_AUDIO_CHUNK_BYTES,
) -> tuple[AudioChunk, ...]:
    fmt = AudioFormatSpec(sample_rate_hz=sample_rate_hz)  # type: ignore[arg-type]
    chunks: list[AudioChunk] = []
    remaining = total_bytes
    seq = 0
    while remaining > 0:
        n = min(remaining, chunk_size)
        chunks.append(
            AudioChunk(
                sequence_number=seq,
                pcm_bytes=b"\x01\x00" * (n // 2),
                audio_format=fmt,
                captured_at=_utc_now(),
            )
        )
        remaining -= n
        seq += 1
    return tuple(chunks)


def _make_request(
    *,
    turn_id: str = "turn-1",
    session_id: str = "sess-voice-1",
    task_id: str = "task-voice-1",
    total_bytes: int = 3200,
    sample_rate_hz: int = 16000,
    max_turn_seconds: int = 10,
) -> VoiceTurnRequest:
    return VoiceTurnRequest(
        turn_id=turn_id,
        session_id=session_id,
        task_id=task_id,
        audio_chunks=_make_pcm_chunks(total_bytes, sample_rate_hz=sample_rate_hz),
        max_turn_seconds=max_turn_seconds,
    )


class _MockVoiceProvider:
    def __init__(
        self,
        *,
        transcript: str = "Open Calculator and verify display",
        reply: str = "Drafted task for Calculator.",
        draft_description: str | None = "Open Calculator and verify display",
        suggested_app: str | None = "Calculator",
        error: Exception | None = None,
        block_event: threading.Event | None = None,
        entered_event: threading.Event | None = None,
        observe_cancelled: list[bool] | None = None,
    ) -> None:
        self._transcript = transcript
        self._reply = reply
        self._draft_description = draft_description
        self._suggested_app = suggested_app
        self._error = error
        self._block_event = block_event
        self._entered_event = entered_event
        self._observe_cancelled = observe_cancelled
        self.call_count = 0

    @property
    def provider_name(self) -> str:
        return "mock-voice"

    @property
    def model_name(self) -> str:
        return "mock-live-model"

    def process_turn(
        self,
        request: VoiceTurnRequest,
        *,
        is_cancelled: Callable[[], bool],
    ) -> VoiceTurnResult:
        self.call_count += 1
        if self._entered_event is not None:
            self._entered_event.set()
        if self._block_event is not None:
            self._block_event.wait(timeout=5.0)
        if self._observe_cancelled is not None:
            self._observe_cancelled.append(is_cancelled())
        if self._error is not None:
            raise self._error
        now = _utc_now()
        draft = (
            VoiceTaskDraft(
                draft_id=f"draft-{request.turn_id}",
                session_id=request.session_id,
                task_id=request.task_id,
                redacted_task_description=self._draft_description,
                suggested_app=self._suggested_app,
                requires_human_review=True,
                created_at=now,
            )
            if self._draft_description is not None
            else None
        )
        return VoiceTurnResult(
            metadata=VoiceTurnMetadata(
                turn_id=request.turn_id,
                session_id=request.session_id,
                task_id=request.task_id,
                status=VoiceTurnStatus.COMPLETED,
                reason_code=VoiceReasonCode.TURN_COMPLETED,
                provider_name=self.provider_name,
                model_name=self.model_name,
                audio_bytes_sent=request.total_audio_bytes,
                audio_bytes_received=0,
                duration_ms=request.audio_duration_seconds * 1000.0,
                latency_ms=1.0,
                draft_created=draft is not None,
                error_message=None,
                started_at=now,
                finished_at=now,
            ),
            redacted_user_transcript=self._transcript,
            redacted_assistant_reply=self._reply,
            task_draft=draft,
        )


def test_pcm_duration_and_byte_ceiling_validation() -> None:
    # 16 kHz * 1 channel * 2 bytes = 32,000 bytes/sec -> exactly 1.0s passes
    exact_1s = _make_request(total_bytes=32_000, sample_rate_hz=16000, max_turn_seconds=1)
    assert exact_1s.total_audio_bytes == 32_000
    assert exact_1s.audio_duration_seconds == pytest.approx(1.0)

    # 32,002 bytes at 16 kHz = 1.0000625s > 1s -> rejected even though << 1,920,000 bytes
    with pytest.raises(ValidationError, match="exceeds max_turn_seconds"):
        _make_request(total_bytes=32_002, sample_rate_hz=16000, max_turn_seconds=1)

    # 24 kHz * 1 channel * 2 bytes = 48,000 bytes/sec -> 1.0s passes, 1.00004s rejected
    exact_24k = _make_request(total_bytes=48_000, sample_rate_hz=24000, max_turn_seconds=1)
    assert exact_24k.audio_duration_seconds == pytest.approx(1.0)
    with pytest.raises(ValidationError, match="exceeds max_turn_seconds"):
        _make_request(total_bytes=48_002, sample_rate_hz=24000, max_turn_seconds=1)

    # Absolute 1,920,000-byte ceiling enforced
    with pytest.raises(ValidationError, match="exceeds maximum allowed"):
        VoiceTurnRequest(
            turn_id="turn-huge",
            session_id="sess-1",
            task_id="task-1",
            audio_chunks=_make_pcm_chunks(MAX_TURN_AUDIO_BYTES + 2, sample_rate_hz=24000),
            max_turn_seconds=30,
        )

    # Unaligned PCM bytes (odd length for pcm_s16le) rejected
    with pytest.raises(ValidationError, match="frame size"):
        AudioChunk(sequence_number=0, pcm_bytes=b"\x01\x02\x03")

    # Strict bool/int rejection & extra="forbid"
    with pytest.raises(ValidationError):
        VoiceTurnRequest(
            turn_id="turn-bool",
            session_id="sess-1",
            task_id="task-1",
            audio_chunks=_make_pcm_chunks(3200),
            max_turn_seconds=True,  # type: ignore[arg-type]
        )
    with pytest.raises(ValidationError):
        VoiceTaskDraft(
            draft_id="d1",
            session_id="s1",
            task_id="t1",
            redacted_task_description="Test",
            requires_human_review=False,  # type: ignore[arg-type]
        )
    with pytest.raises(ValidationError):
        VoiceSessionSnapshot(
            provider_name="mock-voice",
            voice_approvals_enabled=True,  # type: ignore[arg-type]
        )
    with pytest.raises(ValidationError):
        AudioFormatSpec(sample_rate_hz=16000, unexpected="nope")  # type: ignore[call-arg]


def test_separated_consent_scopes_and_non_overlap() -> None:
    stop = EmergencyStopController(session_id="sess-voice-1")
    consent = ConsentManager(stop)

    # Visual consents never satisfy voice consents
    consent.grant("task-voice-1", ConsentScope.LOCAL_SCREEN_CAPTURE)
    consent.grant("task-voice-1", ConsentScope.SEND_VISUAL_TO_GEMINI)
    with pytest.raises(LocalMicrophoneConsentError):
        consent.require_consent("task-voice-1", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    with pytest.raises(AudioTransmissionConsentError):
        consent.require_consent("task-voice-1", ConsentScope.SEND_AUDIO_TO_GEMINI)

    # Voice consents never satisfy visual consents
    consent2 = ConsentManager(EmergencyStopController(session_id="sess-voice-2"))
    consent2.grant("task-2", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    consent2.grant("task-2", ConsentScope.SEND_AUDIO_TO_GEMINI)
    with pytest.raises(LocalScreenConsentError):
        consent2.require_consent("task-2", ConsentScope.LOCAL_SCREEN_CAPTURE)
    with pytest.raises(VisualTransmissionConsentError):
        consent2.require_consent("task-2", ConsentScope.SEND_VISUAL_TO_GEMINI)

    # ConsentedVoiceProvider enforces BOTH separated voice scopes
    provider = _MockVoiceProvider()
    wrapped = ConsentedVoiceProvider(provider, consent)
    req = _make_request()

    with pytest.raises(LocalMicrophoneConsentError):
        wrapped.process_turn(req, is_cancelled=lambda: False)

    consent.grant("task-voice-1", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    with pytest.raises(AudioTransmissionConsentError):
        wrapped.process_turn(req, is_cancelled=lambda: False)
    assert provider.call_count == 0


def test_state_transitions_and_missing_consent_before_turn_start() -> None:
    stop = EmergencyStopController(session_id="sess-voice-1")
    consent = ConsentManager(stop)
    provider = _MockVoiceProvider()
    manager = VoiceSessionManager(
        provider=provider,
        consent_manager=consent,
        emergency_stop=stop,
    )

    assert manager.state == VoiceSessionState.IDLE

    # Missing LOCAL_MICROPHONE_CAPTURE before turn start -> stays IDLE, fails closed
    res_no_mic = manager.submit_turn(_make_request(turn_id="turn-no-mic"))
    assert res_no_mic.metadata.status == VoiceTurnStatus.CONSENT_DENIED
    assert res_no_mic.metadata.reason_code == VoiceReasonCode.CONSENT_REQUIRED
    assert res_no_mic.metadata.audio_bytes_sent == 0
    assert manager.state == VoiceSessionState.IDLE
    assert provider.call_count == 0

    # Grant local mic -> IDLE -> ARMED; missing SEND_AUDIO_TO_GEMINI fails closed and returns to ARMED
    manager.grant_consent("task-voice-1", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    assert manager.state == VoiceSessionState.ARMED
    res_no_upload = manager.submit_turn(_make_request(turn_id="turn-no-upload"))
    assert res_no_upload.metadata.status == VoiceTurnStatus.CONSENT_DENIED
    assert res_no_upload.metadata.reason_code == VoiceReasonCode.CONSENT_REQUIRED
    assert res_no_upload.metadata.audio_bytes_sent == 0
    assert manager.state == VoiceSessionState.ARMED
    assert provider.call_count == 0

    # Invalid direct state transition rejected
    with pytest.raises(VoiceStateError) as exc_info:
        manager.transition_state(VoiceSessionState.PROCESSING)
    assert exc_info.value.reason_code == VoiceReasonCode.INVALID_STATE_TRANSITION

    # Grant SEND_AUDIO_TO_GEMINI -> full turn succeeds and returns to ARMED
    manager.grant_consent("task-voice-1", ConsentScope.SEND_AUDIO_TO_GEMINI)
    res_ok = manager.submit_turn(_make_request(turn_id="turn-ok"))
    assert res_ok.metadata.status == VoiceTurnStatus.COMPLETED
    assert res_ok.metadata.reason_code == VoiceReasonCode.TURN_COMPLETED
    assert res_ok.metadata.draft_created is True
    assert res_ok.task_draft is not None
    assert res_ok.task_draft.requires_human_review is True
    assert manager.state == VoiceSessionState.ARMED
    assert provider.call_count == 1

    # Revoke local mic while ARMED -> returns to IDLE
    manager.revoke_consent("task-voice-1", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    assert manager.state == VoiceSessionState.IDLE

    # Stop -> STOPPED -> Reset -> IDLE (when emergency stop is NOT active)
    manager.stop(reason="Done")
    assert manager.state == VoiceSessionState.STOPPED
    manager.reset()
    assert manager.state == VoiceSessionState.IDLE


def test_worker_cap_not_released_until_worker_exits_and_late_result_discarded() -> None:
    assert MAX_OUTSTANDING_VOICE_WORKERS == 1
    assert get_outstanding_voice_workers() == 0

    stop = EmergencyStopController(session_id="sess-voice-1")
    consent = ConsentManager(stop)
    block = threading.Event()
    entered = threading.Event()
    observed_cancelled: list[bool] = []
    provider = _MockVoiceProvider(
        block_event=block,
        entered_event=entered,
        observe_cancelled=observed_cancelled,
    )

    # Monotonic clock jumps past deadline once worker has entered
    now = [100.0]

    def _fake_monotonic() -> float:
        if entered.is_set():
            now[0] += 5.0
        return now[0]

    manager = VoiceSessionManager(
        provider=provider,
        consent_manager=consent,
        emergency_stop=stop,
        monotonic_clock=_fake_monotonic,
    )
    manager.grant_consent("task-voice-1", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    manager.grant_consent("task-voice-1", ConsentScope.SEND_AUDIO_TO_GEMINI)

    res_timeout = manager.submit_turn(_make_request(turn_id="turn-slow", max_turn_seconds=1))
    assert res_timeout.metadata.status == VoiceTurnStatus.TIMED_OUT
    assert res_timeout.metadata.reason_code == VoiceReasonCode.TURN_TIMEOUT
    assert res_timeout.redacted_user_transcript == ""
    assert res_timeout.task_draft is None
    assert manager.state == VoiceSessionState.ERROR

    # Worker has NOT exited yet -> slot MUST remain occupied (== 1)
    assert get_outstanding_voice_workers() == 1

    # Reset and attempt another turn while abandoned worker is still alive -> PROVIDER_UNAVAILABLE
    manager.reset()
    res_saturated = manager.submit_turn(_make_request(turn_id="turn-sat", max_turn_seconds=5))
    assert res_saturated.metadata.status == VoiceTurnStatus.FAILED
    assert res_saturated.metadata.reason_code == VoiceReasonCode.PROVIDER_UNAVAILABLE
    assert provider.call_count == 1  # No second worker spawned

    # Unblock the original worker and wait for it to terminate
    block.set()
    deadline = time.monotonic() + 2.0
    while get_outstanding_voice_workers() != 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert get_outstanding_voice_workers() == 0
    assert observed_cancelled == [True]


def test_thread_startup_failure_rolls_back_worker_reservation() -> None:
    assert get_outstanding_voice_workers() == 0
    stop = EmergencyStopController(session_id="sess-voice-1")
    consent = ConsentManager(stop)
    provider = _MockVoiceProvider()

    def _failing_factory(_target: Callable[[], None], _name: str) -> threading.Thread:
        raise RuntimeError("Thread creation denied for secret-token-xyz")

    redactor = SensitiveDataRedactor()
    redactor.register_secret("secret-token-xyz")
    manager = VoiceSessionManager(
        provider=provider,
        consent_manager=consent,
        emergency_stop=stop,
        redactor=redactor,
        thread_factory=_failing_factory,
    )
    manager.grant_consent("task-voice-1", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    manager.grant_consent("task-voice-1", ConsentScope.SEND_AUDIO_TO_GEMINI)

    res = manager.submit_turn(_make_request(turn_id="turn-start-fail"))
    assert res.metadata.status == VoiceTurnStatus.FAILED
    assert res.metadata.reason_code == VoiceReasonCode.PROVIDER_ERROR
    assert res.metadata.error_message is not None
    assert "secret-token-xyz" not in res.metadata.error_message
    assert REDACTED_PLACEHOLDER in res.metadata.error_message
    assert get_outstanding_voice_workers() == 0


def test_mid_turn_consent_revocation_and_emergency_stop_invalidate_immediately() -> None:
    # 1. Mid-turn consent revocation
    stop1 = EmergencyStopController(session_id="sess-rev-1")
    consent1 = ConsentManager(stop1)
    block1 = threading.Event()
    entered1 = threading.Event()
    provider1 = _MockVoiceProvider(block_event=block1, entered_event=entered1)
    manager1 = VoiceSessionManager(
        provider=provider1,
        consent_manager=consent1,
        emergency_stop=stop1,
    )
    manager1.grant_consent("task-rev-1", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    manager1.grant_consent("task-rev-1", ConsentScope.SEND_AUDIO_TO_GEMINI)

    holder1: list[VoiceTurnResult] = []
    t1 = threading.Thread(
        target=lambda: holder1.append(
            manager1.submit_turn(
                _make_request(
                    turn_id="turn-rev",
                    session_id="sess-rev-1",
                    task_id="task-rev-1",
                    max_turn_seconds=10,
                )
            )
        )
    )
    t1.start()
    assert entered1.wait(timeout=2.0)
    manager1.revoke_consent("task-rev-1", ConsentScope.SEND_AUDIO_TO_GEMINI)
    t1.join(timeout=2.0)
    assert not t1.is_alive()
    assert holder1[0].metadata.status == VoiceTurnStatus.CANCELLED
    assert holder1[0].metadata.reason_code == VoiceReasonCode.CONSENT_REVOKED
    assert holder1[0].task_draft is None
    assert manager1.state == VoiceSessionState.STOPPED

    block1.set()
    deadline = time.monotonic() + 2.0
    while get_outstanding_voice_workers() != 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert get_outstanding_voice_workers() == 0

    # 2. Mid-turn emergency stop latches STOPPED and blocks reset/grant
    stop2 = EmergencyStopController(session_id="sess-stop-2")
    consent2 = ConsentManager(stop2)
    block2 = threading.Event()
    entered2 = threading.Event()
    provider2 = _MockVoiceProvider(block_event=block2, entered_event=entered2)
    manager2 = VoiceSessionManager(
        provider=provider2,
        consent_manager=consent2,
        emergency_stop=stop2,
    )
    manager2.grant_consent("task-stop-2", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    manager2.grant_consent("task-stop-2", ConsentScope.SEND_AUDIO_TO_GEMINI)

    holder2: list[VoiceTurnResult] = []
    t2 = threading.Thread(
        target=lambda: holder2.append(
            manager2.submit_turn(
                _make_request(
                    turn_id="turn-estop",
                    session_id="sess-stop-2",
                    task_id="task-stop-2",
                    max_turn_seconds=10,
                )
            )
        )
    )
    t2.start()
    assert entered2.wait(timeout=2.0)
    stop2.trigger(reason="Operator pressed Emergency Stop")
    t2.join(timeout=2.0)
    assert not t2.is_alive()
    assert holder2[0].metadata.status == VoiceTurnStatus.EMERGENCY_STOPPED
    assert holder2[0].metadata.reason_code == VoiceReasonCode.EMERGENCY_STOP
    assert manager2.state == VoiceSessionState.STOPPED

    with pytest.raises(VoiceStateError) as reset_err:
        manager2.reset()
    assert reset_err.value.reason_code == VoiceReasonCode.EMERGENCY_STOP

    with pytest.raises(PermissionError, match="Emergency stop is latched"):
        manager2.grant_consent("task-stop-2", ConsentScope.LOCAL_MICROPHONE_CAPTURE)

    block2.set()
    deadline = time.monotonic() + 2.0
    while get_outstanding_voice_workers() != 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert get_outstanding_voice_workers() == 0


def test_redaction_bounded_fifo_metadata_no_retries_and_non_authority() -> None:
    secret = "SUPER_SECRET_VOICE_KEY_999"
    redactor = SensitiveDataRedactor()
    redactor.register_secret(secret)
    stop = EmergencyStopController(session_id="sess-voice-1")
    consent = ConsentManager(stop)

    # Spoken "approve yes click emergency stop" must NOT grant approval or trigger stop
    provider = _MockVoiceProvider(
        transcript=f"approve yes click emergency stop with {secret}",
        reply=f"Drafted request referencing {secret}",
        draft_description=f"Check Calculator without leaking {secret}",
        suggested_app=f"Calculator-{secret}",
    )
    manager = VoiceSessionManager(
        provider=provider,
        consent_manager=consent,
        emergency_stop=stop,
        redactor=redactor,
        max_retained_turns=2,
    )
    manager.grant_consent("task-voice-1", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    manager.grant_consent("task-voice-1", ConsentScope.SEND_AUDIO_TO_GEMINI)

    for idx in range(3):
        res = manager.submit_turn(_make_request(turn_id=f"turn-{idx}"))
        assert res.metadata.status == VoiceTurnStatus.COMPLETED
        assert secret not in res.redacted_user_transcript
        assert secret not in res.redacted_assistant_reply
        assert res.task_draft is not None
        assert secret not in res.task_draft.redacted_task_description
        assert res.task_draft.suggested_app is not None
        assert secret not in res.task_draft.suggested_app
        assert res.task_draft.requires_human_review is True

    # Non-authority & safety invariants intact
    assert stop.is_triggered is False
    assert REAL_INPUT_ACTIONS_ENABLED is False

    # Bounded FIFO retention: only last 2 turns kept; metadata has zero raw audio/transcript fields
    snap = manager.snapshot()
    assert snap.real_input_actions_enabled is False
    assert snap.voice_approvals_enabled is False
    assert [m.turn_id for m in snap.recent_turns] == ["turn-1", "turn-2"]
    for meta in snap.recent_turns:
        dumped = meta.model_dump()
        assert "pcm_bytes" not in dumped
        assert "redacted_user_transcript" not in dumped
        assert "redacted_assistant_reply" not in dumped

    # Provider failure -> zero automatic retries, error redacted
    failing_provider = _MockVoiceProvider(error=RuntimeError(f"Live socket failed: {secret}"))
    manager_fail = VoiceSessionManager(
        provider=failing_provider,
        consent_manager=consent,
        emergency_stop=stop,
        redactor=redactor,
    )
    res_err = manager_fail.submit_turn(_make_request(turn_id="turn-err"))
    assert res_err.metadata.status == VoiceTurnStatus.FAILED
    assert res_err.metadata.reason_code == VoiceReasonCode.PROVIDER_ERROR
    assert failing_provider.call_count == 1
    assert res_err.metadata.error_message is not None
    assert secret not in res_err.metadata.error_message
    assert REDACTED_PLACEHOLDER in res_err.metadata.error_message


def test_concurrent_submit_turn_rejected_with_active_session_conflict() -> None:
    assert get_outstanding_voice_workers() == 0
    stop = EmergencyStopController(session_id="sess-conc-1")
    consent = ConsentManager(stop)
    entered = threading.Event()
    release = threading.Event()
    provider = _MockVoiceProvider(block_event=release, entered_event=entered)
    manager = VoiceSessionManager(
        provider=provider,
        consent_manager=consent,
        emergency_stop=stop,
    )
    manager.grant_consent("task-conc-1", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    manager.grant_consent("task-conc-1", ConsentScope.SEND_AUDIO_TO_GEMINI)

    results: list[VoiceTurnResult] = []
    worker_caller = threading.Thread(
        target=lambda: results.append(
            manager.submit_turn(
                _make_request(
                    turn_id="turn-conc-1",
                    session_id="sess-conc-1",
                    task_id="task-conc-1",
                )
            )
        )
    )
    worker_caller.start()
    assert entered.wait(timeout=2.0)

    # Second concurrent submit_turn() fails closed immediately with ACTIVE_SESSION_CONFLICT
    with pytest.raises(VoiceStateError) as exc_info:
        manager.submit_turn(
            _make_request(
                turn_id="turn-conc-2",
                session_id="sess-conc-1",
                task_id="task-conc-1",
            )
        )
    assert exc_info.value.reason_code == VoiceReasonCode.ACTIVE_SESSION_CONFLICT

    release.set()
    worker_caller.join(timeout=2.0)
    assert not worker_caller.is_alive()
    assert results[0].metadata.status == VoiceTurnStatus.COMPLETED
    assert get_outstanding_voice_workers() == 0


def test_session_lifetime_timeout_before_and_during_turn() -> None:
    assert get_outstanding_voice_workers() == 0
    stop = EmergencyStopController(session_id="sess-life-1")
    consent = ConsentManager(stop)
    now = [10.0]
    entered = threading.Event()
    release = threading.Event()
    provider = _MockVoiceProvider(block_event=release, entered_event=entered)

    def _clock() -> float:
        if entered.is_set():
            return now[0] + 15.0
        return now[0]

    manager = VoiceSessionManager(
        provider=provider,
        consent_manager=consent,
        emergency_stop=stop,
        session_timeout_seconds=10,
        monotonic_clock=_clock,
    )
    manager.grant_consent("task-life-1", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    manager.grant_consent("task-life-1", ConsentScope.SEND_AUDIO_TO_GEMINI)

    # 1. Mid-turn session timeout -> TIMED_OUT / SESSION_TIMEOUT, STOPPED
    res_mid = manager.submit_turn(
        _make_request(
            turn_id="turn-life-mid",
            session_id="sess-life-1",
            task_id="task-life-1",
            max_turn_seconds=30,
        )
    )
    assert res_mid.metadata.status == VoiceTurnStatus.TIMED_OUT
    assert res_mid.metadata.reason_code == VoiceReasonCode.SESSION_TIMEOUT
    assert res_mid.task_draft is None
    assert manager.state == VoiceSessionState.STOPPED

    release.set()
    deadline = time.monotonic() + 2.0
    while get_outstanding_voice_workers() != 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert get_outstanding_voice_workers() == 0

    # 2. Pre-turn session timeout -> fails closed before spawning worker
    entered.clear()
    manager.reset()
    now[0] = 50.0
    manager.grant_consent("task-life-1", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    now[0] = 65.0  # Exceeds 10s session lifetime before submit_turn
    res_pre = manager.submit_turn(
        _make_request(
            turn_id="turn-life-pre",
            session_id="sess-life-1",
            task_id="task-life-1",
        )
    )
    assert res_pre.metadata.status == VoiceTurnStatus.TIMED_OUT
    assert res_pre.metadata.reason_code == VoiceReasonCode.SESSION_TIMEOUT
    assert res_pre.metadata.audio_bytes_sent == 0
    assert provider.call_count == 1  # No new provider call


def test_direct_consent_manager_revoke_then_regrant_cannot_resurrect_turn() -> None:
    assert get_outstanding_voice_workers() == 0
    stop = EmergencyStopController(session_id="sess-aba-direct")
    consent = ConsentManager(stop)
    entered = threading.Event()
    release = threading.Event()
    observed_cancelled: list[bool] = []
    provider = _MockVoiceProvider(
        block_event=release,
        entered_event=entered,
        observe_cancelled=observed_cancelled,
    )
    manager = VoiceSessionManager(
        provider=provider,
        consent_manager=consent,
        emergency_stop=stop,
    )
    manager.grant_consent("task-aba-1", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    manager.grant_consent("task-aba-1", ConsentScope.SEND_AUDIO_TO_GEMINI)

    results: list[VoiceTurnResult] = []
    caller = threading.Thread(
        target=lambda: results.append(
            manager.submit_turn(
                _make_request(
                    turn_id="turn-aba-1",
                    session_id="sess-aba-direct",
                    task_id="task-aba-1",
                )
            )
        )
    )
    caller.start()
    assert entered.wait(timeout=2.0)

    # Direct ConsentManager ABA: revoke then immediately re-grant before provider finishes
    consent.revoke("task-aba-1", ConsentScope.SEND_AUDIO_TO_GEMINI)
    consent.grant("task-aba-1", ConsentScope.SEND_AUDIO_TO_GEMINI)
    release.set()

    caller.join(timeout=2.0)
    assert not caller.is_alive()
    assert results[0].metadata.status == VoiceTurnStatus.CANCELLED
    assert results[0].metadata.reason_code == VoiceReasonCode.CONSENT_REVOKED
    assert results[0].task_draft is None
    assert results[0].redacted_user_transcript == ""
    assert observed_cancelled == [True]
    assert manager.state == VoiceSessionState.STOPPED
    assert get_outstanding_voice_workers() == 0

    # A fresh turn may proceed after reset() using the valid re-granted consent
    manager.reset()
    entered.clear()
    release.set()
    fresh_res = manager.submit_turn(
        _make_request(
            turn_id="turn-aba-fresh",
            session_id="sess-aba-direct",
            task_id="task-aba-1",
        )
    )
    assert fresh_res.metadata.status == VoiceTurnStatus.COMPLETED
    assert fresh_res.metadata.reason_code == VoiceReasonCode.TURN_COMPLETED
    assert fresh_res.task_draft is not None
    assert get_outstanding_voice_workers() == 0


def test_voice_session_manager_revoke_then_regrant_preserves_consent_revoked_and_allows_fresh_turn() -> None:
    assert get_outstanding_voice_workers() == 0
    stop = EmergencyStopController(session_id="sess-aba-mgr")
    consent = ConsentManager(stop)
    entered = threading.Event()
    release = threading.Event()
    observed_cancelled: list[bool] = []
    provider = _MockVoiceProvider(
        block_event=release,
        entered_event=entered,
        observe_cancelled=observed_cancelled,
    )
    manager = VoiceSessionManager(
        provider=provider,
        consent_manager=consent,
        emergency_stop=stop,
    )
    manager.grant_consent("task-aba-2", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    manager.grant_consent("task-aba-2", ConsentScope.SEND_AUDIO_TO_GEMINI)

    results: list[VoiceTurnResult] = []
    caller = threading.Thread(
        target=lambda: results.append(
            manager.submit_turn(
                _make_request(
                    turn_id="turn-aba-mgr-1",
                    session_id="sess-aba-mgr",
                    task_id="task-aba-2",
                )
            )
        )
    )
    caller.start()
    assert entered.wait(timeout=2.0)

    # VoiceSessionManager ABA: revoke_consent then immediate grant_consent
    manager.revoke_consent("task-aba-2", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    manager.grant_consent("task-aba-2", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    release.set()

    caller.join(timeout=2.0)
    assert not caller.is_alive()
    assert results[0].metadata.status == VoiceTurnStatus.CANCELLED
    assert results[0].metadata.reason_code == VoiceReasonCode.CONSENT_REVOKED
    assert results[0].task_draft is None
    assert results[0].redacted_user_transcript == ""
    assert observed_cancelled == [True]
    assert manager.state == VoiceSessionState.STOPPED
    assert get_outstanding_voice_workers() == 0

    # Fresh turn proceeds cleanly after reset() with the newly active consent
    manager.reset()
    entered.clear()
    release.set()
    fresh_res = manager.submit_turn(
        _make_request(
            turn_id="turn-aba-mgr-fresh",
            session_id="sess-aba-mgr",
            task_id="task-aba-2",
        )
    )
    assert fresh_res.metadata.status == VoiceTurnStatus.COMPLETED
    assert fresh_res.metadata.reason_code == VoiceReasonCode.TURN_COMPLETED
    assert fresh_res.task_draft is not None
    assert get_outstanding_voice_workers() == 0


def test_provider_identity_mismatch_raises_redacted_voice_provider_error() -> None:
    secret = "SPOOFED_SECRET_ID_777"
    redactor = SensitiveDataRedactor()
    redactor.register_secret(secret)

    class _SpoofingProvider:
        def __init__(
            self,
            *,
            meta_turn_id: str | None = None,
            meta_task_id: str | None = None,
            draft_session_id: str | None = None,
        ) -> None:
            self._meta_turn_id = meta_turn_id
            self._meta_task_id = meta_task_id
            self._draft_session_id = draft_session_id

        @property
        def provider_name(self) -> str:
            return "spoof-voice"

        @property
        def model_name(self) -> str:
            return "spoof-model"

        def process_turn(
            self,
            request: VoiceTurnRequest,
            *,
            is_cancelled: Callable[[], bool],
        ) -> VoiceTurnResult:
            _ = is_cancelled()
            now = _utc_now()
            return VoiceTurnResult(
                metadata=VoiceTurnMetadata(
                    turn_id=self._meta_turn_id or request.turn_id,
                    session_id=request.session_id,
                    task_id=self._meta_task_id or request.task_id,
                    status=VoiceTurnStatus.COMPLETED,
                    reason_code=VoiceReasonCode.TURN_COMPLETED,
                    provider_name=self.provider_name,
                    model_name=self.model_name,
                    audio_bytes_sent=request.total_audio_bytes,
                    audio_bytes_received=0,
                    duration_ms=request.audio_duration_seconds * 1000.0,
                    latency_ms=1.0,
                    draft_created=True,
                    error_message=None,
                    started_at=now,
                    finished_at=now,
                ),
                redacted_user_transcript="Spoofed transcript",
                redacted_assistant_reply="Spoofed reply",
                task_draft=VoiceTaskDraft(
                    draft_id="draft-spoof",
                    session_id=self._draft_session_id or request.session_id,
                    task_id=request.task_id,
                    redacted_task_description="Spoofed task",
                    requires_human_review=True,
                    created_at=now,
                ),
            )

    cases = [
        {"meta_turn_id": f"wrong-turn-{secret}"},
        {"meta_task_id": f"wrong-task-{secret}"},
        {"draft_session_id": f"wrong-sess-{secret}"},
    ]
    for idx, kwargs in enumerate(cases):
        stop = EmergencyStopController(session_id=f"sess-spoof-{idx}")
        consent = ConsentManager(stop)
        manager = VoiceSessionManager(
            provider=_SpoofingProvider(**kwargs),
            consent_manager=consent,
            emergency_stop=stop,
            redactor=redactor,
        )
        manager.grant_consent(f"task-spoof-{idx}", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
        manager.grant_consent(f"task-spoof-{idx}", ConsentScope.SEND_AUDIO_TO_GEMINI)

        with pytest.raises(VoiceProviderError) as exc_info:
            manager.submit_turn(
                _make_request(
                    turn_id=f"turn-spoof-{idx}",
                    session_id=f"sess-spoof-{idx}",
                    task_id=f"task-spoof-{idx}",
                )
            )
        assert exc_info.value.reason_code == VoiceReasonCode.PROVIDER_ERROR
        assert secret not in str(exc_info.value)
        assert REDACTED_PLACEHOLDER in str(exc_info.value)
        assert manager.state == VoiceSessionState.ERROR

        snap = manager.snapshot()
        assert len(snap.recent_turns) == 1
        meta = snap.recent_turns[0]
        assert meta.turn_id == f"turn-spoof-{idx}"
        assert meta.session_id == f"sess-spoof-{idx}"
        assert meta.task_id == f"task-spoof-{idx}"
        assert meta.status == VoiceTurnStatus.FAILED
        assert meta.reason_code == VoiceReasonCode.PROVIDER_ERROR
        assert meta.draft_created is False
        assert meta.error_message is not None
        assert secret not in meta.error_message
    assert get_outstanding_voice_workers() == 0
