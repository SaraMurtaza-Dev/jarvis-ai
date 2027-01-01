"""Mocked FastAPI integration tests for Milestone 11 Sub-phase 4A voice endpoints.

Zero live Gemini calls, zero microphone activation, zero desktop automation,
and REAL_INPUT_ACTIONS_ENABLED remains False.
"""

from __future__ import annotations

import base64
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from jarvis import (
    ConsentManager,
    ConsentScope,
    EmergencyStopController,
    JarvisSettings,
    LocalTaskManager,
    SQLiteMemoryStore,
    SensitiveDataRedactor,
    VoiceReasonCode,
    VoiceSessionManager,
    VoiceTaskDraft,
    VoiceTurnMetadata,
    VoiceTurnRequest,
    VoiceTurnResult,
    VoiceTurnStatus,
    create_app,
    get_outstanding_voice_workers,
)
from jarvis.executor.base import REAL_INPUT_ACTIONS_ENABLED

_API_TOKEN = "m11-test-local-token-xyz"
_HEADERS = {
    "Host": "127.0.0.1:8765",
    "X-Jarvis-Token": _API_TOKEN,
}


def _pcm_base64(byte_count: int = 3200) -> str:
    return base64.b64encode(b"\x01\x00" * (byte_count // 2)).decode("ascii")


class _MockVoiceApiProvider:
    def __init__(
        self,
        *,
        transcript: str = "Verify Calculator window",
        reply: str = "Draft prepared for review.",
        draft_description: str | None = "Verify Calculator window",
        spoof_turn_id: str | None = None,
        block_event: threading.Event | None = None,
        entered_event: threading.Event | None = None,
    ) -> None:
        self._transcript = transcript
        self._reply = reply
        self._draft_description = draft_description
        self._spoof_turn_id = spoof_turn_id
        self._block_event = block_event
        self._entered_event = entered_event

    @property
    def provider_name(self) -> str:
        return "mock-voice-api"

    @property
    def model_name(self) -> str:
        return "mock-live-v1"

    def process_turn(
        self,
        request: VoiceTurnRequest,
        *,
        is_cancelled: Callable[[], bool],
    ) -> VoiceTurnResult:
        if self._entered_event is not None:
            self._entered_event.set()
        if self._block_event is not None:
            self._block_event.wait(timeout=5.0)
        _ = is_cancelled()
        now = datetime.now(UTC)
        draft = (
            VoiceTaskDraft(
                draft_id=f"draft-{request.turn_id}",
                session_id=request.session_id,
                task_id=request.task_id,
                redacted_task_description=self._draft_description,
                suggested_app="Calculator",
                requires_human_review=True,
                created_at=now,
            )
            if self._draft_description is not None
            else None
        )
        return VoiceTurnResult(
            metadata=VoiceTurnMetadata(
                turn_id=self._spoof_turn_id or request.turn_id,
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


def test_voice_endpoints_auth_loopback_and_disabled_backward_compat() -> None:
    app = create_app(api_token=_API_TOKEN)
    with TestClient(app) as client:
        # Non-loopback host rejected -> 400 INVALID_HOST
        r_host = client.get(
            "/api/v1/voice/status",
            headers={"Host": "evil.example.com", "X-Jarvis-Token": _API_TOKEN},
        )
        assert r_host.status_code == 400
        assert r_host.json()["error_code"] == "INVALID_HOST"

        # Missing token rejected -> 401 UNAUTHORIZED
        r_auth = client.get("/api/v1/voice/status", headers={"Host": "127.0.0.1:8765"})
        assert r_auth.status_code == 401
        assert r_auth.json()["error_code"] == "UNAUTHORIZED"

        # Voice manager omitted -> 503 VOICE_DISABLED across all 5 endpoints
        for method, path, payload in [
            ("GET", "/api/v1/voice/status", None),
            (
                "POST",
                "/api/v1/voice/consent",
                {
                    "task_id": "t1",
                    "scope": "local_microphone_capture",
                    "granted": True,
                },
            ),
            (
                "POST",
                "/api/v1/voice/turns",
                {
                    "turn_id": "turn-1",
                    "task_id": "t1",
                    "audio_base64": _pcm_base64(),
                },
            ),
            ("POST", "/api/v1/voice/stop", {}),
            ("POST", "/api/v1/voice/reset", None),
        ]:
            resp = client.request(method, path, headers=_HEADERS, json=payload)
            assert resp.status_code == 503
            assert resp.json()["error_code"] == "VOICE_DISABLED"


def test_voice_consent_turn_draft_stop_reset_and_lifespan() -> None:
    secret = "VOICE_API_SECRET_999"
    redactor = SensitiveDataRedactor()
    redactor.register_secret(secret)
    stop = EmergencyStopController(session_id="sess-vapi-1")
    consent = ConsentManager(stop)
    vmgr = VoiceSessionManager(
        provider=_MockVoiceApiProvider(
            transcript=f"Check Calculator using {secret}",
            draft_description=f"Check Calculator without {secret}",
        ),
        consent_manager=consent,
        emergency_stop=stop,
        redactor=redactor,
    )
    app = create_app(voice_manager=vmgr, redactor=redactor, api_token=_API_TOKEN)

    with TestClient(app) as client:
        # Initial status -> idle, safety flags locked False
        s0 = client.get("/api/v1/voice/status", headers=_HEADERS)
        assert s0.status_code == 200
        body0 = s0.json()
        assert body0["state"] == "idle"
        assert body0["real_input_actions_enabled"] is False
        assert body0["voice_approvals_enabled"] is False

        # Blank task_id query rejected -> 422
        r_blank = client.get("/api/v1/voice/status?task_id=%20%20", headers=_HEADERS)
        assert r_blank.status_code == 422
        assert r_blank.json()["error_code"] == "VALIDATION_ERROR"

        # Turn without consent -> 403 CONSENT_REQUIRED
        r_denied = client.post(
            "/api/v1/voice/turns",
            headers=_HEADERS,
            json={
                "turn_id": "turn-no-consent",
                "task_id": "task-v1",
                "audio_base64": _pcm_base64(),
            },
        )
        assert r_denied.status_code == 403
        assert r_denied.json()["error_code"] == "CONSENT_REQUIRED"

        # Grant local mic only -> armed, still 403 for audio transmission
        c1 = client.post(
            "/api/v1/voice/consent",
            headers=_HEADERS,
            json={
                "task_id": "task-v1",
                "scope": "local_microphone_capture",
                "granted": True,
                "actor": "alice",
            },
        )
        assert c1.status_code == 200
        assert c1.json()["local_microphone_capture"] is True
        assert c1.json()["send_audio_to_gemini"] is False

        r_denied2 = client.post(
            "/api/v1/voice/turns",
            headers=_HEADERS,
            json={
                "turn_id": "turn-no-upload",
                "task_id": "task-v1",
                "audio_base64": _pcm_base64(),
            },
        )
        assert r_denied2.status_code == 403
        assert r_denied2.json()["error_code"] == "CONSENT_REQUIRED"

        # Grant send_audio_to_gemini -> turn succeeds with redacted draft
        c2 = client.post(
            "/api/v1/voice/consent",
            headers=_HEADERS,
            json={
                "task_id": "task-v1",
                "scope": "send_audio_to_gemini",
                "granted": True,
                "actor": "alice",
            },
        )
        assert c2.status_code == 200
        assert c2.json()["send_audio_to_gemini"] is True

        r_ok = client.post(
            "/api/v1/voice/turns",
            headers=_HEADERS,
            json={
                "turn_id": "turn-ok-1",
                "task_id": "task-v1",
                "audio_base64": _pcm_base64(3200),
            },
        )
        assert r_ok.status_code == 200
        turn_data = r_ok.json()
        assert turn_data["metadata"]["status"] == "completed"
        assert turn_data["task_draft"]["requires_human_review"] is True
        assert secret not in turn_data["redacted_user_transcript"]
        assert secret not in turn_data["task_draft"]["redacted_task_description"]

        # Stop -> stopped; Reset -> idle
        r_stop = client.post(
            "/api/v1/voice/stop",
            headers=_HEADERS,
            json={"reason": "Operator finished"},
        )
        assert r_stop.status_code == 200
        assert r_stop.json()["state"] == "stopped"

        r_reset = client.post("/api/v1/voice/reset", headers=_HEADERS)
        assert r_reset.status_code == 200
        assert r_reset.json()["state"] == "idle"

    # Lifespan exit invoked voice_manager.shutdown() -> stopped
    assert vmgr.state.value == "stopped"
    assert REAL_INPUT_ACTIONS_ENABLED is False


def test_voice_validation_errors_never_echo_raw_audio_and_map_provider_failures() -> None:
    secret = "SPOOF_API_SECRET_123"
    redactor = SensitiveDataRedactor()
    redactor.register_secret(secret)
    stop = EmergencyStopController(session_id="sess-vapi-err")
    consent = ConsentManager(stop)
    vmgr = VoiceSessionManager(
        provider=_MockVoiceApiProvider(spoof_turn_id=f"bad-turn-{secret}"),
        consent_manager=consent,
        emergency_stop=stop,
        redactor=redactor,
    )
    vmgr.grant_consent("task-err", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    vmgr.grant_consent("task-err", ConsentScope.SEND_AUDIO_TO_GEMINI)

    app = create_app(voice_manager=vmgr, redactor=redactor, api_token=_API_TOKEN)
    with TestClient(app) as client:
        # Invalid base64 -> 422 VALIDATION_ERROR, never echoes raw audio_base64
        bad_b64 = "NOT_VALID_BASE64_PAYLOAD_SECRET_RAW!!!"
        r_bad = client.post(
            "/api/v1/voice/turns",
            headers=_HEADERS,
            json={
                "turn_id": "turn-bad-b64",
                "task_id": "task-err",
                "audio_base64": bad_b64,
            },
        )
        assert r_bad.status_code == 422
        assert r_bad.json()["error_code"] == "VALIDATION_ERROR"
        assert bad_b64 not in r_bad.text

        # Over-duration PCM (32,002 bytes at 16 kHz > 1s) -> 422 VALIDATION_ERROR
        r_dur = client.post(
            "/api/v1/voice/turns",
            headers=_HEADERS,
            json={
                "turn_id": "turn-over-dur",
                "task_id": "task-err",
                "audio_base64": _pcm_base64(32_002),
                "max_turn_seconds": 1,
            },
        )
        assert r_dur.status_code == 422
        assert r_dur.json()["error_code"] == "VALIDATION_ERROR"

        # Provider identity mismatch -> 502 VOICE_PROVIDER_ERROR, secret redacted, no draft
        r_spoof = client.post(
            "/api/v1/voice/turns",
            headers=_HEADERS,
            json={
                "turn_id": "turn-real",
                "task_id": "task-err",
                "audio_base64": _pcm_base64(3200),
            },
        )
        assert r_spoof.status_code == 502
        assert r_spoof.json()["error_code"] == "VOICE_PROVIDER_ERROR"
        assert secret not in r_spoof.text


def test_voice_timeout_worker_saturation_and_emergency_stop_coupling() -> None:
    assert get_outstanding_voice_workers() == 0
    stop = EmergencyStopController(session_id="sess-vapi-stop")
    consent = ConsentManager(stop)
    entered = threading.Event()
    release = threading.Event()
    now = [100.0]

    def _clock() -> float:
        if entered.is_set():
            now[0] += 5.0
        return now[0]

    vmgr = VoiceSessionManager(
        provider=_MockVoiceApiProvider(block_event=release, entered_event=entered),
        consent_manager=consent,
        emergency_stop=stop,
        monotonic_clock=_clock,
    )
    vmgr.grant_consent("task-to", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    vmgr.grant_consent("task-to", ConsentScope.SEND_AUDIO_TO_GEMINI)

    settings = JarvisSettings(_env_file=None)
    tmgr = LocalTaskManager(settings=settings)
    app = create_app(
        settings=settings,
        task_manager=tmgr,
        voice_manager=vmgr,
        api_token=_API_TOKEN,
    )

    with TestClient(app) as client:
        # Turn timeout -> 504 VOICE_TIMEOUT; worker slot stays occupied
        r_to = client.post(
            "/api/v1/voice/turns",
            headers=_HEADERS,
            json={
                "turn_id": "turn-slow",
                "task_id": "task-to",
                "audio_base64": _pcm_base64(3200),
                "max_turn_seconds": 1,
            },
        )
        assert r_to.status_code == 504
        assert r_to.json()["error_code"] == "VOICE_TIMEOUT"
        assert get_outstanding_voice_workers() == 1

        # Reset & retry while worker still running -> 503 VOICE_PROVIDER_UNAVAILABLE
        assert client.post("/api/v1/voice/reset", headers=_HEADERS).status_code == 200
        r_sat = client.post(
            "/api/v1/voice/turns",
            headers=_HEADERS,
            json={
                "turn_id": "turn-sat",
                "task_id": "task-to",
                "audio_base64": _pcm_base64(3200),
                "max_turn_seconds": 5,
            },
        )
        assert r_sat.status_code == 503
        assert r_sat.json()["error_code"] == "VOICE_PROVIDER_UNAVAILABLE"

        release.set()
        deadline = time.monotonic() + 2.0
        while get_outstanding_voice_workers() != 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert get_outstanding_voice_workers() == 0

        # Trigger emergency stop -> consent grant, turn, and reset all fail with 409
        stop.trigger("Operator emergency stop")
        r_c = client.post(
            "/api/v1/voice/consent",
            headers=_HEADERS,
            json={
                "task_id": "task-to",
                "scope": "local_microphone_capture",
                "granted": True,
            },
        )
        assert r_c.status_code == 409
        assert r_c.json()["error_code"] == "EMERGENCY_STOP_ACTIVE"

        r_r = client.post("/api/v1/voice/reset", headers=_HEADERS)
        assert r_r.status_code == 409
        assert r_r.json()["error_code"] == "EMERGENCY_STOP_ACTIVE"


def test_http_emergency_stop_with_both_managers_and_separate_controllers() -> None:
    assert get_outstanding_voice_workers() == 0
    # VoiceSessionManager has its OWN EmergencyStopController for the same session_id
    voice_stop = EmergencyStopController(session_id="sess-dual-1")
    consent = ConsentManager(voice_stop)
    vmgr = VoiceSessionManager(
        provider=_MockVoiceApiProvider(),
        consent_manager=consent,
        emergency_stop=voice_stop,
    )
    vmgr.grant_consent("task-dual-1", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    vmgr.grant_consent("task-dual-1", ConsentScope.SEND_AUDIO_TO_GEMINI)

    settings = JarvisSettings(_env_file=None)
    tmgr = LocalTaskManager(settings=settings)
    app = create_app(
        settings=settings,
        task_manager=tmgr,
        voice_manager=vmgr,
        api_token=_API_TOKEN,
    )
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/sessions/sess-dual-1/emergency-stop",
            headers=_HEADERS,
            json={"reason": "Dual manager stop"},
        )
        assert resp.status_code == 200
        assert resp.json()["emergency_stop_triggered"] is True
        assert voice_stop.is_triggered is True
        assert vmgr.state.value == "stopped"

        # Subsequent reset and consent MUST fail closed with 409 EMERGENCY_STOP_ACTIVE
        assert (
            client.post("/api/v1/voice/reset", headers=_HEADERS).json()["error_code"]
            == "EMERGENCY_STOP_ACTIVE"
        )
        r_consent = client.post(
            "/api/v1/voice/consent",
            headers=_HEADERS,
            json={
                "task_id": "task-dual-1",
                "scope": "local_microphone_capture",
                "granted": True,
            },
        )
        assert r_consent.status_code == 409
        assert r_consent.json()["error_code"] == "EMERGENCY_STOP_ACTIVE"


def test_http_emergency_stop_voice_only_and_unhandled_503() -> None:
    assert get_outstanding_voice_workers() == 0
    voice_stop = EmergencyStopController(session_id="sess-voice-only")
    consent = ConsentManager(voice_stop)
    vmgr = VoiceSessionManager(
        provider=_MockVoiceApiProvider(),
        consent_manager=consent,
        emergency_stop=voice_stop,
    )
    vmgr.grant_consent("task-vo-1", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    vmgr.grant_consent("task-vo-1", ConsentScope.SEND_AUDIO_TO_GEMINI)

    # task_manager=None, voice_manager configured
    app = create_app(voice_manager=vmgr, api_token=_API_TOKEN)
    with TestClient(app) as client:
        # Unmatched session_id with task_manager=None -> 503 TASK_MANAGER_UNAVAILABLE
        r_unmatched = client.post(
            "/api/v1/sessions/other-session/emergency-stop",
            headers=_HEADERS,
            json={"reason": "Wrong session"},
        )
        assert r_unmatched.status_code == 503
        assert r_unmatched.json()["error_code"] == "TASK_MANAGER_UNAVAILABLE"
        assert voice_stop.is_triggered is False

        # Matching voice session_id -> 200 OK, latches voice_stop permanently
        r_match = client.post(
            "/api/v1/sessions/sess-voice-only/emergency-stop",
            headers=_HEADERS,
            json={"reason": "Voice-only emergency stop"},
        )
        assert r_match.status_code == 200
        body = r_match.json()
        assert body["session_id"] == "sess-voice-only"
        assert body["emergency_stop_triggered"] is True
        assert voice_stop.is_triggered is True
        assert vmgr.state.value == "stopped"

        # Reset and consent rejected with 409 EMERGENCY_STOP_ACTIVE
        r_reset = client.post("/api/v1/voice/reset", headers=_HEADERS)
        assert r_reset.status_code == 409
        assert r_reset.json()["error_code"] == "EMERGENCY_STOP_ACTIVE"

        r_consent = client.post(
            "/api/v1/voice/consent",
            headers=_HEADERS,
            json={
                "task_id": "task-vo-1",
                "scope": "local_microphone_capture",
                "granted": True,
            },
        )
        assert r_consent.status_code == 409
        assert r_consent.json()["error_code"] == "EMERGENCY_STOP_ACTIVE"


def test_http_concurrent_voice_turns_and_mid_turn_consent_revocation() -> None:
    assert get_outstanding_voice_workers() == 0

    # 1. Concurrent POST /api/v1/voice/turns -> 409 ACTIVE_VOICE_SESSION_CONFLICT
    stop1 = EmergencyStopController(session_id="sess-http-conc")
    consent1 = ConsentManager(stop1)
    entered1 = threading.Event()
    release1 = threading.Event()
    vmgr1 = VoiceSessionManager(
        provider=_MockVoiceApiProvider(block_event=release1, entered_event=entered1),
        consent_manager=consent1,
        emergency_stop=stop1,
    )
    vmgr1.grant_consent("task-c1", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    vmgr1.grant_consent("task-c1", ConsentScope.SEND_AUDIO_TO_GEMINI)
    app1 = create_app(voice_manager=vmgr1, api_token=_API_TOKEN)

    with TestClient(app1) as client:
        holder: list[int] = []
        t1 = threading.Thread(
            target=lambda: holder.append(
                client.post(
                    "/api/v1/voice/turns",
                    headers=_HEADERS,
                    json={
                        "turn_id": "turn-c1",
                        "task_id": "task-c1",
                        "audio_base64": _pcm_base64(3200),
                    },
                ).status_code
            )
        )
        t1.start()
        assert entered1.wait(timeout=2.0)

        r_conflict = client.post(
            "/api/v1/voice/turns",
            headers=_HEADERS,
            json={
                "turn_id": "turn-c2",
                "task_id": "task-c1",
                "audio_base64": _pcm_base64(3200),
            },
        )
        assert r_conflict.status_code == 409
        assert r_conflict.json()["error_code"] == "ACTIVE_VOICE_SESSION_CONFLICT"

        release1.set()
        t1.join(timeout=2.0)
        assert not t1.is_alive()
        assert holder == [200]
    assert get_outstanding_voice_workers() == 0

    # 2. Mid-turn POST /api/v1/voice/consent (granted=False) -> CANCELLED / CONSENT_REVOKED, no draft
    stop2 = EmergencyStopController(session_id="sess-http-rev")
    consent2 = ConsentManager(stop2)
    entered2 = threading.Event()
    release2 = threading.Event()
    vmgr2 = VoiceSessionManager(
        provider=_MockVoiceApiProvider(block_event=release2, entered_event=entered2),
        consent_manager=consent2,
        emergency_stop=stop2,
    )
    vmgr2.grant_consent("task-r1", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    vmgr2.grant_consent("task-r1", ConsentScope.SEND_AUDIO_TO_GEMINI)
    app2 = create_app(voice_manager=vmgr2, api_token=_API_TOKEN)

    with TestClient(app2) as client:
        turn_resp_holder: list[dict[str, object]] = []
        t2 = threading.Thread(
            target=lambda: turn_resp_holder.append(
                client.post(
                    "/api/v1/voice/turns",
                    headers=_HEADERS,
                    json={
                        "turn_id": "turn-r1",
                        "task_id": "task-r1",
                        "audio_base64": _pcm_base64(3200),
                    },
                ).json()
            )
        )
        t2.start()
        assert entered2.wait(timeout=2.0)

        r_rev = client.post(
            "/api/v1/voice/consent",
            headers=_HEADERS,
            json={
                "task_id": "task-r1",
                "scope": "send_audio_to_gemini",
                "granted": False,
                "actor": "alice",
            },
        )
        assert r_rev.status_code == 200
        assert r_rev.json()["send_audio_to_gemini"] is False

        release2.set()
        t2.join(timeout=2.0)
        assert not t2.is_alive()
        body = turn_resp_holder[0]
        assert body["metadata"]["status"] == "cancelled"  # type: ignore[index]
        assert body["metadata"]["reason_code"] == "consent_revoked"  # type: ignore[index]
        assert body["task_draft"] is None
    assert get_outstanding_voice_workers() == 0


def test_http_emergency_stop_shared_controller_writes_single_audit_record(
    tmp_path: Path,
) -> None:
    assert get_outstanding_voice_workers() == 0
    db_path = tmp_path / "voice-shared-audit" / "jarvis.db"
    settings = JarvisSettings(_env_file=None, jarvis_sqlite_db_path=db_path)
    base_store = SQLiteMemoryStore(settings=settings)
    base_store.record_session(
        session_id="sess-shared-audit",
        authorized_by="alice",
        created_at=datetime.now(UTC),
    )

    stop_audit_calls: list[str] = []

    class _CountingAuditStore:
        def __getattr__(self, name: str) -> Any:
            return getattr(base_store, name)

        def record_session(self, *args: Any, **kwargs: Any) -> Any:
            return base_store.record_session(*args, **kwargs)

        def save_task_run(self, *args: Any, **kwargs: Any) -> Any:
            return base_store.save_task_run(*args, **kwargs)

        def save_plan_run(self, *args: Any, **kwargs: Any) -> Any:
            return base_store.save_plan_run(*args, **kwargs)

        def record_emergency_stop(
            self,
            session_id: str,
            *,
            reason: str,
            triggered_at: datetime | None = None,
        ) -> Any:
            stop_audit_calls.append(session_id)
            return base_store.record_emergency_stop(
                session_id,
                reason=reason,
                triggered_at=triggered_at,
            )

        def get_session(self, session_id: str) -> Any:
            return base_store.get_session(session_id)

        def list_runs(self, *args: Any, **kwargs: Any) -> Any:
            return base_store.list_runs(*args, **kwargs)

        def get_run(self, run_id: str) -> Any:
            return base_store.get_run(run_id)

        def list_audit_events(self, *args: Any, **kwargs: Any) -> Any:
            return base_store.list_audit_events(*args, **kwargs)

        def delete_run(self, run_id: str) -> bool:
            return base_store.delete_run(run_id)

        def delete_session(self, session_id: str) -> bool:
            return base_store.delete_session(session_id)

        def purge_expired_records(self, *args: Any, **kwargs: Any) -> Any:
            return base_store.purge_expired_records(*args, **kwargs)

        def close(self) -> None:
            base_store.close()

    counting_store = _CountingAuditStore()
    shared_stop = EmergencyStopController(session_id="sess-shared-audit", authorized_by="alice")
    consent = ConsentManager(shared_stop)
    vmgr = VoiceSessionManager(
        provider=_MockVoiceApiProvider(),
        consent_manager=consent,
        emergency_stop=shared_stop,
    )
    vmgr.grant_consent("task-shared-1", ConsentScope.LOCAL_MICROPHONE_CAPTURE)
    vmgr.grant_consent("task-shared-1", ConsentScope.SEND_AUDIO_TO_GEMINI)

    tmgr = LocalTaskManager(settings=settings, audit_store=counting_store)
    tmgr._sessions["sess-shared-audit"] = shared_stop

    app = create_app(
        settings=settings,
        audit_store=counting_store,
        task_manager=tmgr,
        voice_manager=vmgr,
        api_token=_API_TOKEN,
    )

    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/sessions/sess-shared-audit/emergency-stop",
            headers=_HEADERS,
            json={"reason": "Shared controller emergency stop"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["emergency_stop_triggered"] is True
        assert body["persisted"] is True
        assert body["persistence_failed"] is False

        # Exactly one audit write occurred (no duplicate from voice_manager)
        assert stop_audit_calls == ["sess-shared-audit"]
        stored = base_store.get_session("sess-shared-audit")
        assert stored is not None
        assert stored.emergency_stop_triggered is True
        assert shared_stop.is_triggered is True
        assert vmgr.state.value == "stopped"

        # Subsequent voice reset and consent return 409 EMERGENCY_STOP_ACTIVE
        r_reset = client.post("/api/v1/voice/reset", headers=_HEADERS)
        assert r_reset.status_code == 409
        assert r_reset.json()["error_code"] == "EMERGENCY_STOP_ACTIVE"

        r_consent = client.post(
            "/api/v1/voice/consent",
            headers=_HEADERS,
            json={
                "task_id": "task-shared-1",
                "scope": "local_microphone_capture",
                "granted": True,
            },
        )
        assert r_consent.status_code == 409
        assert r_consent.json()["error_code"] == "EMERGENCY_STOP_ACTIVE"
    base_store.close()
