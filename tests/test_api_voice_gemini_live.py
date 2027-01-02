"""End-to-end mocked FastAPI + GeminiLiveVoiceProvider integration tests (M11 Phase 5B).

Zero live Gemini API calls, zero microphone access, zero audio playback/persistence,
and REAL_INPUT_ACTIONS_ENABLED remains False.
"""

from __future__ import annotations

import asyncio
import base64
import threading
import time
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from jarvis import (
    ConsentManager,
    EmergencyStopController,
    JarvisSettings,
    VoiceReasonCode,
    VoiceSessionManager,
    VoiceStateError,
    VoiceTurnRequest,
    VoiceTurnResult,
    VoiceTurnStatus,
    VoiceUnavailableError,
    create_app,
    get_outstanding_voice_workers,
)
from jarvis.executor.base import REAL_INPUT_ACTIONS_ENABLED
from jarvis.safety.redaction import REDACTED_PLACEHOLDER

_API_TOKEN = "m11-5b-local-api-token-xyz"
_HEADERS = {
    "Host": "127.0.0.1:8765",
    "X-Jarvis-Token": _API_TOKEN,
}


def _pcm_base64(byte_count: int = 3200) -> str:
    return base64.b64encode(b"\x01\x00" * (byte_count // 2)).decode("ascii")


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


class _MockLiveSession:
    def __init__(
        self,
        *,
        messages: list[Any] | None = None,
        send_hook: Callable[[dict[str, Any]], Any] | None = None,
        receive_hook: Callable[[], Any] | None = None,
    ) -> None:
        self.messages = messages if messages is not None else []
        self.send_hook = send_hook
        self.receive_hook = receive_hook
        self.close_calls = 0

    async def send_realtime_input(self, **kwargs: Any) -> None:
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


class _MockLiveCtx:
    def __init__(
        self,
        session: _MockLiveSession,
        *,
        enter_hook: Callable[[], Any] | None = None,
    ) -> None:
        self.session = session
        self.enter_hook = enter_hook
        self.aexit_count = 0

    async def __aenter__(self) -> _MockLiveSession:
        if self.enter_hook is not None:
            res = self.enter_hook()
            if asyncio.iscoroutine(res):
                await res
        return self.session

    async def __aexit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.aexit_count += 1


def test_default_disabled_startup_fail_closed_and_explicit_manager_precedence() -> None:
    # 1. Default jarvis_voice_live_enabled=False -> 503 VOICE_DISABLED
    app_default = create_app(
        settings=JarvisSettings(_env_file=None, jarvis_voice_live_enabled=False),
        api_token=_API_TOKEN,
    )
    with TestClient(app_default) as client:
        r = client.get("/api/v1/voice/status", headers=_HEADERS)
        assert r.status_code == 503
        assert r.json()["error_code"] == "VOICE_DISABLED"

    # 2. Enabled without GEMINI_API_KEY and without mocked session_factory -> fails closed at startup
    with pytest.raises(VoiceUnavailableError, match="GEMINI_API_KEY"):
        create_app(
            settings=JarvisSettings(
                _env_file=None,
                jarvis_voice_live_enabled=True,
                gemini_api_key=None,
            ),
            api_token=_API_TOKEN,
        )

    # 3. Explicit voice_manager always takes precedence even when jarvis_voice_live_enabled=True
    class _ExplicitProvider:
        @property
        def provider_name(self) -> str:
            return "explicit-custom-provider"

        @property
        def model_name(self) -> str:
            return "custom-model"

        def process_turn(
            self,
            request: VoiceTurnRequest,
            *,
            is_cancelled: Callable[[], bool],
        ) -> VoiceTurnResult:
            raise AssertionError("Should not be called in status test")

    stop = EmergencyStopController(session_id="sess-explicit-prec")
    explicit_vmgr = VoiceSessionManager(
        provider=_ExplicitProvider(),
        consent_manager=ConsentManager(stop),
        emergency_stop=stop,
    )
    app_prec = create_app(
        settings=JarvisSettings(
            _env_file=None,
            jarvis_voice_live_enabled=True,
            gemini_api_key=None,
        ),
        voice_manager=explicit_vmgr,
        api_token=_API_TOKEN,
    )
    with TestClient(app_prec) as client:
        r = client.get("/api/v1/voice/status", headers=_HEADERS)
        assert r.status_code == 200
        assert r.json()["provider_name"] == "explicit-custom-provider"
        assert r.json()["session_id"] == "sess-explicit-prec"


def test_end_to_end_http_happy_path_redaction_quota_and_lifespan_shutdown() -> None:
    assert REAL_INPUT_ACTIONS_ENABLED is False
    assert get_outstanding_voice_workers() == 0
    secret = "LIVE_5B_GEMINI_KEY_777"
    connect_calls = 0
    contexts: list[_MockLiveCtx] = []

    def _factory(_model: str, _cfg: Any) -> _MockLiveCtx:
        nonlocal connect_calls
        connect_calls += 1
        session = _MockLiveSession(
            messages=[
                _make_server_msg(
                    in_text=f"Check Calculator with {secret}",
                    out_text=(
                        f"Understood ({secret}).\n"
                        f"DRAFT_TASK: Verify Calculator safely without {secret}\n"
                        "SUGGESTED_APP: Calculator"
                    ),
                    audio_bytes=b"\x00\x01" * 50,
                    turn_complete=True,
                )
            ]
        )
        ctx = _MockLiveCtx(session)
        contexts.append(ctx)
        return ctx

    settings = JarvisSettings(
        _env_file=None,
        gemini_api_key=secret,
        jarvis_voice_live_enabled=True,
        jarvis_voice_max_turns_per_session=2,
    )
    app = create_app(
        settings=settings,
        voice_session_factory=_factory,
        api_token=_API_TOKEN,
    )

    with TestClient(app) as client:
        s0 = client.get("/api/v1/voice/status", headers=_HEADERS)
        assert s0.status_code == 200
        assert s0.json()["provider_name"] == "gemini-live"
        assert s0.json()["state"] == "idle"
        assert s0.json()["real_input_actions_enabled"] is False
        assert s0.json()["voice_approvals_enabled"] is False

        # Grant both separated voice consents
        assert (
            client.post(
                "/api/v1/voice/consent",
                headers=_HEADERS,
                json={
                    "task_id": "task-5b",
                    "scope": "local_microphone_capture",
                    "granted": True,
                },
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/v1/voice/consent",
                headers=_HEADERS,
                json={
                    "task_id": "task-5b",
                    "scope": "send_audio_to_gemini",
                    "granted": True,
                },
            ).status_code
            == 200
        )

        # Turn 1 & Turn 2 succeed with redacted draft and single __aexit__
        for i in (1, 2):
            resp = client.post(
                "/api/v1/voice/turns",
                headers=_HEADERS,
                json={
                    "turn_id": f"turn-5b-{i}",
                    "task_id": "task-5b",
                    "audio_base64": _pcm_base64(3200),
                },
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["metadata"]["status"] == "completed"
            assert body["metadata"]["provider_name"] == "gemini-live"
            assert body["task_draft"]["requires_human_review"] is True
            assert body["task_draft"]["suggested_app"] == "Calculator"
            assert secret not in resp.text
            assert REDACTED_PLACEHOLDER in body["task_draft"]["redacted_task_description"]

        assert connect_calls == 2
        assert all(c.aexit_count == 1 for c in contexts)

        # Turn 3 exceeds per-session quota (max=2) -> 503 VOICE_PROVIDER_UNAVAILABLE before connect()
        r_quota = client.post(
            "/api/v1/voice/turns",
            headers=_HEADERS,
            json={
                "turn_id": "turn-5b-3",
                "task_id": "task-5b",
                "audio_base64": _pcm_base64(3200),
            },
        )
        assert r_quota.status_code == 503
        assert r_quota.json()["error_code"] == "VOICE_PROVIDER_UNAVAILABLE"
        assert connect_calls == 2

    # Lifespan shutdown cleanly stopped the wired voice manager
    assert app.state.voice_manager.state.value == "stopped"
    assert get_outstanding_voice_workers() == 0


def test_http_typed_error_mapping_timeout_incomplete_sdk_error_and_conflict() -> None:
    assert get_outstanding_voice_workers() == 0
    secret = "LIVE_ERR_KEY_456"

    # 1. Provider connect timeout -> 504 VOICE_TIMEOUT (not 502)
    async def _slow_connect() -> None:
        await asyncio.sleep(5.0)

    settings_to = JarvisSettings(
        _env_file=None,
        gemini_api_key=secret,
        jarvis_voice_live_enabled=True,
        jarvis_voice_connect_timeout_seconds=1,
    )
    app_to = create_app(
        settings=settings_to,
        voice_session_factory=lambda _m, _c: _MockLiveCtx(
            _MockLiveSession(), enter_hook=_slow_connect
        ),
        api_token=_API_TOKEN,
    )
    with TestClient(app_to) as client:
        for scope in ("local_microphone_capture", "send_audio_to_gemini"):
            client.post(
                "/api/v1/voice/consent",
                headers=_HEADERS,
                json={"task_id": "t-to", "scope": scope, "granted": True},
            )
        r_to = client.post(
            "/api/v1/voice/turns",
            headers=_HEADERS,
            json={
                "turn_id": "turn-to",
                "task_id": "t-to",
                "audio_base64": _pcm_base64(3200),
                "max_turn_seconds": 1,
            },
        )
        assert r_to.status_code == 504
        assert r_to.json()["error_code"] == "VOICE_TIMEOUT"

    deadline = time.monotonic() + 2.0
    while get_outstanding_voice_workers() != 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert get_outstanding_voice_workers() == 0

    # 2. Incomplete receive (no turn_complete) & SDK error with secret -> 502 VOICE_PROVIDER_ERROR (redacted)
    app_inc = create_app(
        settings=JarvisSettings(
            _env_file=None,
            gemini_api_key=secret,
            jarvis_voice_live_enabled=True,
        ),
        voice_session_factory=lambda _m, _c: _MockLiveCtx(
            _MockLiveSession(
                messages=[
                    _make_server_msg(out_text="DRAFT_TASK: Incomplete", turn_complete=False)
                ]
            )
        ),
        api_token=_API_TOKEN,
    )
    with TestClient(app_inc) as client:
        for scope in ("local_microphone_capture", "send_audio_to_gemini"):
            client.post(
                "/api/v1/voice/consent",
                headers=_HEADERS,
                json={"task_id": "t-inc", "scope": scope, "granted": True},
            )
        r_inc = client.post(
            "/api/v1/voice/turns",
            headers=_HEADERS,
            json={
                "turn_id": "turn-inc",
                "task_id": "t-inc",
                "audio_base64": _pcm_base64(3200),
            },
        )
        assert r_inc.status_code == 502
        assert r_inc.json()["error_code"] == "VOICE_PROVIDER_ERROR"
        assert secret not in r_inc.text

    # 3. Provider raising VoiceStateError(ACTIVE_SESSION_CONFLICT) -> 409 ACTIVE_VOICE_SESSION_CONFLICT
    class _ConflictProvider:
        @property
        def provider_name(self) -> str:
            return "gemini-live"

        @property
        def model_name(self) -> str:
            return "gemini-2.5-flash-native-audio-preview-12-2025"

        def process_turn(
            self,
            request: VoiceTurnRequest,
            *,
            is_cancelled: Callable[[], bool],
        ) -> VoiceTurnResult:
            raise VoiceStateError(
                "A voice turn is already active.",
                reason_code=VoiceReasonCode.ACTIVE_SESSION_CONFLICT,
            )

    stop_c = EmergencyStopController(session_id="sess-conflict-5b")
    vmgr_c = VoiceSessionManager(
        provider=_ConflictProvider(),
        consent_manager=ConsentManager(stop_c),
        emergency_stop=stop_c,
    )
    app_c = create_app(voice_manager=vmgr_c, api_token=_API_TOKEN)
    with TestClient(app_c) as client:
        for scope in ("local_microphone_capture", "send_audio_to_gemini"):
            client.post(
                "/api/v1/voice/consent",
                headers=_HEADERS,
                json={"task_id": "t-c", "scope": scope, "granted": True},
            )
        r_c = client.post(
            "/api/v1/voice/turns",
            headers=_HEADERS,
            json={
                "turn_id": "turn-c",
                "task_id": "t-c",
                "audio_base64": _pcm_base64(3200),
            },
        )
        assert r_c.status_code == 409
        assert r_c.json()["error_code"] == "ACTIVE_VOICE_SESSION_CONFLICT"


def test_http_mid_turn_consent_revocation_and_emergency_stop_on_wired_live_provider() -> None:
    assert get_outstanding_voice_workers() == 0

    # 1. Mid-turn consent revocation -> 200 OK (cancelled / consent_revoked, task_draft=None)
    entered1 = threading.Event()
    release1 = threading.Event()

    async def _wait_rx1() -> None:
        entered1.set()
        while not release1.is_set():
            await asyncio.sleep(0.01)

    app1 = create_app(
        settings=JarvisSettings(
            _env_file=None,
            gemini_api_key="FAKE_KEY_1",
            jarvis_voice_live_enabled=True,
        ),
        voice_session_factory=lambda _m, _c: _MockLiveCtx(
            _MockLiveSession(
                messages=[_make_server_msg(out_text="DRAFT_TASK: Discard", turn_complete=True)],
                receive_hook=_wait_rx1,
            )
        ),
        api_token=_API_TOKEN,
    )
    with TestClient(app1) as client:
        for scope in ("local_microphone_capture", "send_audio_to_gemini"):
            client.post(
                "/api/v1/voice/consent",
                headers=_HEADERS,
                json={"task_id": "t-rev", "scope": scope, "granted": True},
            )

        holder: list[dict[str, Any]] = []
        t = threading.Thread(
            target=lambda: holder.append(
                client.post(
                    "/api/v1/voice/turns",
                    headers=_HEADERS,
                    json={
                        "turn_id": "turn-rev-5b",
                        "task_id": "t-rev",
                        "audio_base64": _pcm_base64(3200),
                    },
                ).json()
            )
        )
        t.start()
        assert entered1.wait(timeout=2.0)

        r_rev = client.post(
            "/api/v1/voice/consent",
            headers=_HEADERS,
            json={
                "task_id": "t-rev",
                "scope": "send_audio_to_gemini",
                "granted": False,
            },
        )
        assert r_rev.status_code == 200
        release1.set()
        t.join(timeout=3.0)
        assert not t.is_alive()
        assert holder[0]["metadata"]["status"] == VoiceTurnStatus.CANCELLED.value
        assert holder[0]["metadata"]["reason_code"] == VoiceReasonCode.CONSENT_REVOKED.value
        assert holder[0]["task_draft"] is None

    deadline = time.monotonic() + 2.0
    while get_outstanding_voice_workers() != 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert get_outstanding_voice_workers() == 0

    # 2. HTTP Emergency Stop controls the auto-wired Gemini Live voice session
    app2 = create_app(
        settings=JarvisSettings(
            _env_file=None,
            gemini_api_key="FAKE_KEY_2",
            jarvis_voice_live_enabled=True,
        ),
        voice_session_factory=lambda _m, _c: _MockLiveCtx(_MockLiveSession()),
        api_token=_API_TOKEN,
    )
    with TestClient(app2) as client:
        session_id = client.get("/api/v1/voice/status", headers=_HEADERS).json()["session_id"]
        assert session_id

        r_stop = client.post(
            f"/api/v1/sessions/{session_id}/emergency-stop",
            headers=_HEADERS,
            json={"reason": "Operator halted live voice"},
        )
        assert r_stop.status_code == 200
        assert r_stop.json()["emergency_stop_triggered"] is True

        # Subsequent reset & consent rejected with 409 EMERGENCY_STOP_ACTIVE
        assert (
            client.post("/api/v1/voice/reset", headers=_HEADERS).json()["error_code"]
            == "EMERGENCY_STOP_ACTIVE"
        )
        assert (
            client.post(
                "/api/v1/voice/consent",
                headers=_HEADERS,
                json={
                    "task_id": "t-es",
                    "scope": "local_microphone_capture",
                    "granted": True,
                },
            ).json()["error_code"]
            == "EMERGENCY_STOP_ACTIVE"
        )
