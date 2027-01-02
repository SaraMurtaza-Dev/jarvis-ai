"""Comprehensive mocked unit & integration tests for Milestone 11 Phase 5A Gemini Live.

Zero live Gemini API calls, zero microphone access, zero desktop automation,
and REAL_INPUT_ACTIONS_ENABLED remains False.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from google.genai import types

from jarvis import (
    AudioChunk,
    AudioFormatSpec,
    ConsentManager,
    ConsentScope,
    EmergencyStopController,
    GeminiLiveVoiceProvider,
    JarvisSettings,
    SensitiveDataRedactor,
    VoiceProviderError,
    VoiceQuotaTracker,
    VoiceReasonCode,
    VoiceSessionManager,
    VoiceStateError,
    VoiceTimeoutError,
    VoiceTurnRequest,
    VoiceTurnStatus,
    VoiceUnavailableError,
    get_outstanding_voice_workers,
    parse_voice_task_draft,
)
from jarvis.executor.base import REAL_INPUT_ACTIONS_ENABLED
from jarvis.safety.redaction import REDACTED_PLACEHOLDER


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _make_settings(**overrides: Any) -> JarvisSettings:
    defaults: dict[str, Any] = {
        "gemini_api_key": "FAKE_TEST_GEMINI_KEY_999",
        "jarvis_voice_live_enabled": True,
        "jarvis_voice_live_model": "gemini-2.5-flash-native-audio-preview-12-2025",
        "jarvis_voice_max_turns_per_session": 20,
        "jarvis_voice_max_audio_bytes_per_session": 10_000_000,
        "jarvis_voice_connect_timeout_seconds": 5,
    }
    defaults.update(overrides)
    return JarvisSettings(_env_file=None, **defaults)


def _make_request(
    *,
    turn_id: str = "turn-live-1",
    session_id: str = "sess-live-1",
    task_id: str = "task-live-1",
    chunk_count: int = 2,
    chunk_bytes: int = 1600,
    max_turn_seconds: int = 5,
) -> VoiceTurnRequest:
    fmt = AudioFormatSpec(sample_rate_hz=16000)
    chunks = tuple(
        AudioChunk(
            sequence_number=i,
            pcm_bytes=b"\x01\x00" * (chunk_bytes // 2),
            audio_format=fmt,
            captured_at=_utc_now(),
        )
        for i in range(chunk_count)
    )
    return VoiceTurnRequest(
        turn_id=turn_id,
        session_id=session_id,
        task_id=task_id,
        audio_chunks=chunks,
        max_turn_seconds=max_turn_seconds,
    )


def _make_server_msg(
    *,
    in_text: str | None = None,
    out_text: str | None = None,
    audio_bytes: bytes | None = None,
    turn_complete: bool = False,
    interrupted: bool = False,
) -> Any:
    parts = (
        [SimpleNamespace(inline_data=SimpleNamespace(data=audio_bytes))]
        if audio_bytes is not None
        else []
    )
    return SimpleNamespace(
        server_content=SimpleNamespace(
            input_transcription=SimpleNamespace(text=in_text) if in_text is not None else None,
            output_transcription=SimpleNamespace(text=out_text) if out_text is not None else None,
            model_turn=SimpleNamespace(parts=parts) if parts else None,
            turn_complete=turn_complete,
            interrupted=interrupted,
        )
    )


class _FakeAsyncSession:
    def __init__(
        self,
        *,
        messages: list[Any] | None = None,
        events: list[str] | None = None,
        send_hook: Callable[[dict[str, Any]], Any] | None = None,
        receive_hook: Callable[[], Any] | None = None,
        close_hook: Callable[[], Any] | None = None,
    ) -> None:
        self.messages = messages if messages is not None else []
        self.events = events if events is not None else []
        self.send_hook = send_hook
        self.receive_hook = receive_hook
        self.close_hook = close_hook
        self.sent_calls: list[dict[str, Any]] = []
        self.close_calls = 0
        self.close_in_progress = False

    async def send_realtime_input(self, **kwargs: Any) -> None:
        self.sent_calls.append(kwargs)
        if self.send_hook is not None:
            res = self.send_hook(kwargs)
            if asyncio.iscoroutine(res):
                await res

    async def receive(self) -> AsyncIterator[Any]:
        if self.receive_hook is not None:
            res = self.receive_hook()
            if asyncio.iscoroutine(res):
                await res
        for msg in self.messages:
            yield msg

    async def close(self) -> None:
        self.close_calls += 1
        self.close_in_progress = True
        self.events.append("close_start")
        try:
            if self.close_hook is not None:
                res = self.close_hook()
                if asyncio.iscoroutine(res):
                    await res
        finally:
            self.close_in_progress = False
            self.events.append("close_done")


class _FakeLiveContext:
    def __init__(
        self,
        session: _FakeAsyncSession,
        *,
        events: list[str] | None = None,
        enter_hook: Callable[[], Any] | None = None,
        aexit_error: Exception | None = None,
        assert_no_concurrent_close: bool = True,
    ) -> None:
        self.session = session
        self.events = events if events is not None else session.events
        self.enter_hook = enter_hook
        self.aexit_error = aexit_error
        self.assert_no_concurrent_close = assert_no_concurrent_close
        self.aexit_calls: list[tuple[Any, Any, Any]] = []
        self.concurrent_close_detected = False

    async def __aenter__(self) -> _FakeAsyncSession:
        self.events.append("aenter_start")
        if self.enter_hook is not None:
            res = self.enter_hook()
            if asyncio.iscoroutine(res):
                await res
        self.events.append("aenter_done")
        return self.session

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.assert_no_concurrent_close and self.session.close_in_progress:
            self.concurrent_close_detected = True
        self.events.append("aexit_start")
        self.aexit_calls.append((exc_type, exc, tb))
        if self.aexit_error is not None:
            self.events.append("aexit_error")
            raise self.aexit_error
        self.events.append("aexit_done")


def test_feature_flag_and_api_key_gating_and_config_redacted_summary() -> None:
    disabled_settings = _make_settings(jarvis_voice_live_enabled=False)
    summary = disabled_settings.redacted_summary()
    assert summary["jarvis_voice_live_enabled"] is False
    assert summary["jarvis_voice_live_model"] == "gemini-2.5-flash-native-audio-preview-12-2025"
    assert summary["jarvis_voice_max_turns_per_session"] == 20
    assert summary["jarvis_voice_max_audio_bytes_per_session"] == 10_000_000
    assert summary["jarvis_voice_connect_timeout_seconds"] == 5

    connect_calls = 0

    def _factory(_m: str, _c: types.LiveConnectConfig) -> _FakeLiveContext:
        nonlocal connect_calls
        connect_calls += 1
        return _FakeLiveContext(_FakeAsyncSession())

    provider_disabled = GeminiLiveVoiceProvider(
        settings=disabled_settings,
        session_factory=_factory,
    )
    with pytest.raises(VoiceUnavailableError):
        provider_disabled.process_turn(_make_request(), is_cancelled=lambda: False)
    assert connect_calls == 0

    no_key_settings = _make_settings(gemini_api_key=None)
    provider_no_key = GeminiLiveVoiceProvider(settings=no_key_settings)
    with pytest.raises(VoiceUnavailableError, match="GEMINI_API_KEY"):
        provider_no_key.process_turn(_make_request(), is_cancelled=lambda: False)


def test_normal_path_modality_contract_draft_extraction_and_single_aexit() -> None:
    secret = "FAKE_TEST_GEMINI_KEY_999"
    settings = _make_settings(gemini_api_key=secret)
    events: list[str] = []
    captured_configs: list[tuple[str, types.LiveConnectConfig]] = []

    session = _FakeAsyncSession(
        events=events,
        messages=[
            _make_server_msg(
                in_text=f"Open Calculator with {secret}",
                out_text=(
                    f"Acknowledged request without {secret}.\n"
                    f"DRAFT_TASK: Verify Calculator display safely ({secret})\n"
                    "SUGGESTED_APP: Calculator"
                ),
                audio_bytes=b"\x00\x01" * 100,
                turn_complete=True,
            )
        ],
    )
    ctx = _FakeLiveContext(session, events=events)

    def _factory(model: str, cfg: types.LiveConnectConfig) -> _FakeLiveContext:
        captured_configs.append((model, cfg))
        return ctx

    provider = GeminiLiveVoiceProvider(settings=settings, session_factory=_factory)
    result = provider.process_turn(_make_request(), is_cancelled=lambda: False)

    assert len(captured_configs) == 1
    model_used, live_cfg = captured_configs[0]
    assert model_used == "gemini-2.5-flash-native-audio-preview-12-2025"
    assert live_cfg.response_modalities == [types.Modality.AUDIO]
    assert live_cfg.input_audio_transcription is not None
    assert live_cfg.output_audio_transcription is not None
    assert live_cfg.tools is None

    # 2 PCM chunks + 1 audio_stream_end=True
    assert len(session.sent_calls) == 3
    assert session.sent_calls[0]["audio"].mime_type == "audio/pcm;rate=16000"
    assert session.sent_calls[2] == {"audio_stream_end": True}

    # Normal path: zero forced close(), exactly one __aexit__(None, None, None)
    assert session.close_calls == 0
    assert ctx.aexit_calls == [(None, None, None)]
    assert result.metadata.status == VoiceTurnStatus.COMPLETED
    assert result.metadata.audio_bytes_received == 200
    assert secret not in result.redacted_user_transcript
    assert secret not in result.redacted_assistant_reply
    assert result.task_draft is not None
    assert result.task_draft.requires_human_review is True
    assert result.task_draft.suggested_app == "Calculator"
    assert secret not in result.task_draft.redacted_task_description
    assert REDACTED_PLACEHOLDER in result.task_draft.redacted_task_description

    # Missing/malformed/over-length transcription -> task_draft=None
    redactor = SensitiveDataRedactor()
    assert (
        parse_voice_task_draft(
            "Just a conversational reply with no draft marker.",
            session_id="s1",
            task_id="t1",
            redactor=redactor,
            created_at=_utc_now(),
        )
        is None
    )
    assert (
        parse_voice_task_draft(
            f"DRAFT_TASK: {'x' * 1200}",
            session_id="s1",
            task_id="t1",
            redactor=redactor,
            created_at=_utc_now(),
        )
        is None
    )


def test_incomplete_receive_and_interrupted_turn_discard_partial_drafts() -> None:
    settings = _make_settings()

    # 1. Async iterator exhaustion WITHOUT turn_complete=True
    session_incomplete = _FakeAsyncSession(
        messages=[
            _make_server_msg(
                in_text="Open Calculator",
                out_text="DRAFT_TASK: Open Calculator",
                turn_complete=False,
            )
        ]
    )
    provider1 = GeminiLiveVoiceProvider(
        settings=settings,
        session_factory=lambda _m, _c: _FakeLiveContext(session_incomplete),
    )
    with pytest.raises(VoiceProviderError, match="turn_complete"):
        provider1.process_turn(_make_request(), is_cancelled=lambda: False)

    # 2. interrupted=True even if turn_complete=True
    session_interrupted = _FakeAsyncSession(
        messages=[
            _make_server_msg(
                out_text="DRAFT_TASK: Partial",
                turn_complete=True,
                interrupted=True,
            )
        ]
    )
    provider2 = GeminiLiveVoiceProvider(
        settings=settings,
        session_factory=lambda _m, _c: _FakeLiveContext(session_interrupted),
    )
    with pytest.raises(VoiceProviderError, match="turn_complete"):
        provider2.process_turn(_make_request(), is_cancelled=lambda: False)


def test_simultaneous_receive_and_watchdog_prioritizes_cancellation_and_deadline() -> None:
    # 1. Simultaneous receive completion + cancellation -> must reject
    cancelled = [False]

    def _on_receive() -> None:
        cancelled[0] = True

    session1 = _FakeAsyncSession(
        messages=[_make_server_msg(out_text="DRAFT_TASK: Do not accept", turn_complete=True)],
        receive_hook=_on_receive,
    )
    provider1 = GeminiLiveVoiceProvider(
        settings=_make_settings(),
        session_factory=lambda _m, _c: _FakeLiveContext(session1),
        watch_poll_seconds=0.005,
    )
    with pytest.raises(VoiceProviderError, match="cancelled"):
        provider1.process_turn(_make_request(), is_cancelled=lambda: cancelled[0])

    # 2. Deadline reached immediately before response acceptance -> VoiceTimeoutError
    now = [100.0]

    def _on_receive_deadline() -> None:
        now[0] = 200.0  # Past max_turn_seconds

    session2 = _FakeAsyncSession(
        messages=[_make_server_msg(out_text="DRAFT_TASK: Too late", turn_complete=True)],
        receive_hook=_on_receive_deadline,
    )
    provider2 = GeminiLiveVoiceProvider(
        settings=_make_settings(),
        session_factory=lambda _m, _c: _FakeLiveContext(session2),
        monotonic_clock=lambda: now[0],
        watch_poll_seconds=0.005,
    )
    with pytest.raises(VoiceTimeoutError, match="deadline"):
        provider2.process_turn(
            _make_request(max_turn_seconds=2), is_cancelled=lambda: False
        )


def test_bounded_sending_stalled_pcm_stalled_eof_and_mid_send_cancellation() -> None:
    # 1. Stalled PCM chunk send -> VoiceTimeoutError + forced close + sequential aexit
    events1: list[str] = []
    now1 = [10.0]

    async def _stall_pcm(_kwargs: dict[str, Any]) -> None:
        now1[0] = 50.0
        await asyncio.sleep(5.0)

    session1 = _FakeAsyncSession(events=events1, send_hook=_stall_pcm)
    ctx1 = _FakeLiveContext(session1, events=events1)
    provider1 = GeminiLiveVoiceProvider(
        settings=_make_settings(),
        session_factory=lambda _m, _c: ctx1,
        monotonic_clock=lambda: now1[0],
        cleanup_timeout_seconds=0.05,
        watch_poll_seconds=0.005,
    )
    with pytest.raises(VoiceTimeoutError, match="audio chunk 0"):
        provider1.process_turn(_make_request(max_turn_seconds=2), is_cancelled=lambda: False)
    assert session1.close_calls == 1
    assert len(ctx1.aexit_calls) == 1
    assert events1.index("close_done") < events1.index("aexit_start")
    assert ctx1.concurrent_close_detected is False

    # 2. Stalled audio_stream_end=True send -> VoiceTimeoutError
    now2 = [10.0]

    async def _stall_eof(kwargs: dict[str, Any]) -> None:
        if kwargs.get("audio_stream_end"):
            now2[0] = 50.0
            await asyncio.sleep(5.0)

    session2 = _FakeAsyncSession(send_hook=_stall_eof)
    ctx2 = _FakeLiveContext(session2)
    provider2 = GeminiLiveVoiceProvider(
        settings=_make_settings(),
        session_factory=lambda _m, _c: ctx2,
        monotonic_clock=lambda: now2[0],
        cleanup_timeout_seconds=0.05,
        watch_poll_seconds=0.005,
    )
    with pytest.raises(VoiceTimeoutError, match="audio_stream_end"):
        provider2.process_turn(_make_request(max_turn_seconds=2), is_cancelled=lambda: False)
    assert session2.close_calls == 1

    # 3. Mid-send cancellation during chunk 0 -> cancels send, never sends chunk 1
    cancelled = [False]

    async def _cancel_mid_send(_kwargs: dict[str, Any]) -> None:
        cancelled[0] = True
        await asyncio.sleep(5.0)

    session3 = _FakeAsyncSession(send_hook=_cancel_mid_send)
    provider3 = GeminiLiveVoiceProvider(
        settings=_make_settings(),
        session_factory=lambda _m, _c: _FakeLiveContext(session3),
        cleanup_timeout_seconds=0.05,
        watch_poll_seconds=0.005,
    )
    with pytest.raises(VoiceProviderError, match="cancelled"):
        provider3.process_turn(
            _make_request(chunk_count=2), is_cancelled=lambda: cancelled[0]
        )
    assert len(session3.sent_calls) == 1  # Chunk 1 never sent


def test_sequential_close_pending_then_unblocked_and_primary_exception_preservation() -> None:
    secret = "PRIMARY_ERR_SECRET_555"
    settings = _make_settings(gemini_api_key=secret)
    events: list[str] = []
    close_entered = threading.Event()
    unblock_close = threading.Event()

    async def _pending_then_unblocked_close() -> None:
        close_entered.set()
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            # Simulate cancellation-resistant close waiting until external unblock
            while not unblock_close.is_set():
                await asyncio.sleep(0.01)
            raise RuntimeError(f"Close failed with {secret}") from None

    receive_started = threading.Event()

    async def _stall_receive() -> None:
        receive_started.set()
        await asyncio.sleep(5.0)

    session = _FakeAsyncSession(
        events=events,
        receive_hook=_stall_receive,
        close_hook=_pending_then_unblocked_close,
    )
    ctx = _FakeLiveContext(
        session,
        events=events,
        aexit_error=RuntimeError(f"Aexit failed with {secret}"),
    )

    now = [100.0]

    def _clock() -> float:
        if receive_started.is_set():
            return 200.0
        return now[0]

    provider = GeminiLiveVoiceProvider(
        settings=settings,
        session_factory=lambda _m, _c: ctx,
        monotonic_clock=_clock,
        cleanup_timeout_seconds=0.02,
        watch_poll_seconds=0.005,
    )

    # Wire through VoiceSessionManager to prove worker slot stays occupied while close blocks
    stop = EmergencyStopController(session_id="sess-seq-close")
    consent = ConsentManager(stop)
    vmgr = VoiceSessionManager(
        provider=provider,
        consent_manager=consent,
        emergency_stop=stop,
    )
    vmgr.grant_consent("task-seq", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    vmgr.grant_consent("task-seq", ConsentScope.SEND_AUDIO_TO_GEMINI)

    result_holder: list[Any] = []
    t = threading.Thread(
        target=lambda: result_holder.append(
            vmgr.submit_turn(
                _make_request(
                    turn_id="turn-seq",
                    session_id="sess-seq-close",
                    task_id="task-seq",
                    max_turn_seconds=2,
                )
            )
        )
    )
    t.start()
    assert close_entered.wait(timeout=2.0)

    # While close_task is blocked: aexit MUST NOT have started and worker slot == 1
    assert "aexit_start" not in events
    assert get_outstanding_voice_workers() == 1

    # Unblock close -> close finishes, then aexit runs sequentially, worker releases to 0
    unblock_close.set()
    t.join(timeout=3.0)
    assert not t.is_alive()
    deadline = time.monotonic() + 2.0
    while get_outstanding_voice_workers() != 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert get_outstanding_voice_workers() == 0
    assert ctx.concurrent_close_detected is False
    assert events.index("close_done") < events.index("aexit_start")

    # Also test direct primary provider exception preserved when both close & aexit fail
    session_err = _FakeAsyncSession(
        send_hook=lambda _kw: (_ for _ in ()).throw(
            RuntimeError(f"Primary send boom {secret}")
        ),
        close_hook=lambda: (_ for _ in ()).throw(RuntimeError("Secondary close boom")),
    )
    ctx_err = _FakeLiveContext(
        session_err, aexit_error=RuntimeError("Tertiary aexit boom")
    )
    provider_err = GeminiLiveVoiceProvider(
        settings=settings,
        session_factory=lambda _m, _c: ctx_err,
    )
    with pytest.raises(VoiceProviderError) as exc_info:
        provider_err.process_turn(_make_request(), is_cancelled=lambda: False)
    assert "Primary send boom" in str(exc_info.value)
    assert secret not in str(exc_info.value)
    assert REDACTED_PLACEHOLDER in str(exc_info.value)

    # Normal success path where __aexit__ fails -> fails closed with redacted VoiceProviderError
    session_ok = _FakeAsyncSession(
        messages=[_make_server_msg(out_text="DRAFT_TASK: Test", turn_complete=True)]
    )
    ctx_aexit_fail = _FakeLiveContext(
        session_ok, aexit_error=RuntimeError(f"Teardown error {secret}")
    )
    provider_aexit_fail = GeminiLiveVoiceProvider(
        settings=settings,
        session_factory=lambda _m, _c: ctx_aexit_fail,
    )
    with pytest.raises(VoiceProviderError) as exit_exc:
        provider_aexit_fail.process_turn(_make_request(), is_cancelled=lambda: False)
    assert secret not in str(exit_exc.value)


def test_partial_aenter_timeout_and_same_tick_yield_race_cleanup() -> None:
    # 1. Timeout during __aenter__ handshake -> cancels enter_task, releases quota active_turns
    now = [10.0]

    async def _slow_aenter() -> None:
        now[0] = 50.0
        await asyncio.sleep(5.0)

    session1 = _FakeAsyncSession()
    ctx1 = _FakeLiveContext(session1, enter_hook=_slow_aenter)
    quota = VoiceQuotaTracker(monotonic_clock=lambda: now[0])
    provider = GeminiLiveVoiceProvider(
        settings=_make_settings(jarvis_voice_connect_timeout_seconds=1),
        quota_tracker=quota,
        session_factory=lambda _m, _c: ctx1,
        monotonic_clock=lambda: now[0],
        cleanup_timeout_seconds=0.05,
        watch_poll_seconds=0.005,
    )
    with pytest.raises(VoiceTimeoutError, match="connection timed out"):
        provider.process_turn(
            _make_request(session_id="sess-enter-to"), is_cancelled=lambda: False
        )
    usage = quota.get_usage("sess-enter-to")
    assert usage is not None
    assert usage[2] == 0  # active_turns released in finally

    # 2. Same-tick yield race: __aenter__ completes right as deadline passes -> aexit still closes it
    now2 = [10.0]

    async def _race_aenter() -> None:
        now2[0] = 50.0  # Expires deadline right before returning session

    session2 = _FakeAsyncSession()
    ctx2 = _FakeLiveContext(session2, enter_hook=_race_aenter)
    provider2 = GeminiLiveVoiceProvider(
        settings=_make_settings(jarvis_voice_connect_timeout_seconds=1),
        session_factory=lambda _m, _c: ctx2,
        monotonic_clock=lambda: now2[0],
        watch_poll_seconds=0.005,
    )
    with pytest.raises(VoiceTimeoutError):
        provider2.process_turn(
            _make_request(session_id="sess-enter-race"), is_cancelled=lambda: False
        )
    assert len(ctx2.aexit_calls) == 1
    assert len(session2.sent_calls) == 0


def test_quota_persistence_capacity_protection_and_same_session_concurrency() -> None:
    now = [1000.0]
    quota = VoiceQuotaTracker(
        max_turns_per_session=2,
        max_audio_bytes_per_session=10_000,
        max_tracked_sessions=2,
        session_ttl_seconds=3600,
        monotonic_clock=lambda: now[0],
    )

    # 1. Cumulative turns survive across turns; 3rd turn rejected before connect
    quota.try_consume("sess-q1", 3200)
    assert quota.get_usage("sess-q1") == (1, 3200, 1)

    # Same-session concurrent turn rejected atomically without inflating totals
    with pytest.raises(VoiceStateError) as conc_err:
        quota.try_consume("sess-q1", 3200)
    assert conc_err.value.reason_code == VoiceReasonCode.ACTIVE_SESSION_CONFLICT
    assert quota.get_usage("sess-q1") == (1, 3200, 1)

    quota.release_turn("sess-q1")
    assert quota.get_usage("sess-q1") == (1, 3200, 0)

    quota.try_consume("sess-q1", 3200)
    quota.release_turn("sess-q1")
    assert quota.get_usage("sess-q1") == (2, 6400, 0)

    with pytest.raises(VoiceUnavailableError, match="turn quota"):
        quota.try_consume("sess-q1", 3200)

    # 2. Capacity exhaustion with unexpired/active sessions NEVER evicts sess-q1
    quota.try_consume("sess-q2", 3200)
    with pytest.raises(VoiceUnavailableError, match="capacity exhausted"):
        quota.try_consume("sess-q3", 3200)
    assert quota.get_usage("sess-q1") == (2, 6400, 0)  # Cannot regain fresh quota!

    # 3. After TTL expires for inactive sess-q1 (while sess-q2 still active), only sess-q1 prunes
    now[0] += 3601.0
    quota.try_consume("sess-q3", 3200)
    assert quota.get_usage("sess-q1") is None
    assert quota.get_usage("sess-q2") == (1, 3200, 1)  # Active session preserved
    assert quota.get_usage("sess-q3") == (1, 3200, 1)
    quota.release_turn("sess-q2")
    quota.release_turn("sess-q3")


def test_end_to_end_voice_session_manager_aba_revocation_and_emergency_stop() -> None:
    assert REAL_INPUT_ACTIONS_ENABLED is False
    assert get_outstanding_voice_workers() == 0

    stop = EmergencyStopController(session_id="sess-e2e-live")
    consent = ConsentManager(stop)
    entered = threading.Event()
    release = threading.Event()

    async def _wait_in_receive() -> None:
        entered.set()
        while not release.is_set():
            await asyncio.sleep(0.01)

    session = _FakeAsyncSession(
        messages=[_make_server_msg(out_text="DRAFT_TASK: Must discard", turn_complete=True)],
        receive_hook=_wait_in_receive,
    )
    provider = GeminiLiveVoiceProvider(
        settings=_make_settings(),
        session_factory=lambda _m, _c: _FakeLiveContext(session),
        cleanup_timeout_seconds=0.05,
        watch_poll_seconds=0.005,
    )
    vmgr = VoiceSessionManager(
        provider=provider,
        consent_manager=consent,
        emergency_stop=stop,
    )
    vmgr.grant_consent("task-e2e", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    vmgr.grant_consent("task-e2e", ConsentScope.SEND_AUDIO_TO_GEMINI)

    holder: list[Any] = []
    t = threading.Thread(
        target=lambda: holder.append(
            vmgr.submit_turn(
                _make_request(
                    turn_id="turn-e2e-aba",
                    session_id="sess-e2e-live",
                    task_id="task-e2e",
                    max_turn_seconds=5,
                )
            )
        )
    )
    t.start()
    assert entered.wait(timeout=2.0)

    # Direct ABA revoke + immediate re-grant cancels turn permanently
    consent.revoke("task-e2e", ConsentScope.SEND_AUDIO_TO_GEMINI)
    consent.grant("task-e2e", ConsentScope.SEND_AUDIO_TO_GEMINI)
    release.set()
    t.join(timeout=3.0)
    assert not t.is_alive()

    res = holder[0]
    assert res.metadata.status == VoiceTurnStatus.CANCELLED
    assert res.metadata.reason_code == VoiceReasonCode.CONSENT_REVOKED
    assert res.task_draft is None

    deadline = time.monotonic() + 2.0
    while get_outstanding_voice_workers() != 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert get_outstanding_voice_workers() == 0
