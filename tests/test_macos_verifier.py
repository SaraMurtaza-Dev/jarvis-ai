"""Milestone 5 Phase 5B tests for MacOSTargetStateVerifier and hardened approval ledger.

100% mocked macOS probes and screen captures — zero real OS calls, zero disk
persistence, zero external uploads, and zero real desktop interaction.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from jarvis.config import load_settings
from jarvis.executor import (
    AppIdentity,
    DesktopExecutionStatus,
    MacOSDesktopExecutor,
    MacOSTargetStateVerifier,
    RealDesktopAuthorization,
    SessionApprovalLedger,
    TargetStateVerifier,
    TargetVerificationError,
)
from jarvis.perception import CapturedFrame, CaptureRegion, DisplayMetadata, MssScreenCapturer
from jarvis.safety import (
    ConsentedScreenCapturer,
    ConsentManager,
    ConsentScope,
    EmergencyStopController,
    LocalScreenConsentError,
)
from jarvis.schemas import (
    ActionProposal,
    ActionType,
    ApprovalDecision,
    ApprovalStatus,
    TargetStateSnapshot,
)

FIXED_NOW = datetime(2026, 12, 31, 17, 0, 0, tzinfo=UTC)


@dataclass
class _FakeGrab:
    size: tuple[int, int]
    bgra: bytes


class _FakeMssMultiDisplay:
    def __init__(self, monitors: list[dict[str, int]], scales: dict[int, int]) -> None:
        self.monitors = monitors
        self._scales = scales

    def __enter__(self) -> _FakeMssMultiDisplay:
        return self

    def __exit__(self, *args: Any) -> None:
        return None

    def grab(self, target: dict[str, int]) -> _FakeGrab:
        # Match monitor scale by target left coordinate
        scale = 2
        for idx in range(1, len(self.monitors)):
            m = self.monitors[idx]
            if (
                target["left"] >= m["left"]
                and target["left"] + target["width"] <= m["left"] + m["width"]
            ):
                scale = self._scales.get(idx, 1)
                break
        pw = int(target["width"]) * scale
        ph = int(target["height"]) * scale
        return _FakeGrab(size=(pw, ph), bgra=bytes([60, 120, 180, 255]) * (pw * ph))


def _default_probe_dict(
    *,
    app_name: str = "Calculator",
    bundle_id: str = "com.apple.calculator",
    pid: int = 4200,
    focused_window_id: str | None = None,
    windows: list[dict[str, Any]] | None = None,
    displays: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "frontmost_app": {"app_name": app_name, "bundle_id": bundle_id, "pid": pid},
        "focused_window_id": focused_window_id,
        "windows": windows
        if windows is not None
        else [
            {
                "window_id": "win-4200",
                "owner_pid": pid,
                "owner_name": app_name,
                "window_title": "Calculator",
                "layer": 0,
                "alpha": 1.0,
                "bounds": {"left": 100, "top": 100, "width": 240, "height": 320},
            }
        ],
        "displays": displays
        if displays is not None
        else [
            {
                "monitor_index": 1,
                "left": 0,
                "top": 0,
                "width": 1440,
                "height": 900,
                "scale_factor": 2.0,
            }
        ],
    }


def _make_consented_capturer(
    tmp_path: Path,
    *,
    stop: EmergencyStopController,
    task_id: str = "task-5b",
    grant_local: bool = True,
    monitors: list[dict[str, int]] | None = None,
    scales: dict[int, int] | None = None,
) -> tuple[ConsentedScreenCapturer, ConsentManager, Path]:
    shot_dir = tmp_path / "screenshots"
    settings = load_settings(env_file=None, jarvis_screenshot_dir=shot_dir)
    consent = ConsentManager(emergency_stop=stop)
    if grant_local:
        consent.grant(task_id, ConsentScope.LOCAL_SCREEN_CAPTURE)
    mon_list = monitors or [
        {"left": 0, "top": 0, "width": 1440, "height": 900},
        {"left": 0, "top": 0, "width": 1440, "height": 900},
    ]
    scale_map = scales or {1: 2}
    raw_cap = MssScreenCapturer(
        settings=settings,
        mss_factory=lambda: _FakeMssMultiDisplay(mon_list, scale_map),
    )
    return ConsentedScreenCapturer(raw_cap, consent), consent, shot_dir


def test_unambiguous_retina_capture_stays_in_memory_and_produces_snapshot(
    tmp_path: Path,
) -> None:
    stop = EmergencyStopController(session_id="sess-5b-ok")
    consented_cap, _consent, shot_dir = _make_consented_capturer(tmp_path, stop=stop)
    payload_json = json.dumps(_default_probe_dict())

    verifier = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _timeout: payload_json,
        clock=lambda: FIXED_NOW,
    )
    assert isinstance(verifier, TargetStateVerifier)

    front = verifier.observe_frontmost_app()
    assert front == AppIdentity(
        app_name="Calculator",
        bundle_id="com.apple.calculator",
        pid=4200,
        window_id="win-4200",
        window_title="Calculator",
    )

    snap = verifier.observe_target_state()
    assert snap.app_name == "Calculator"
    assert snap.bundle_id == "com.apple.calculator"
    assert snap.pid == 4200
    assert snap.window_id == "win-4200"
    assert snap.window_title == "Calculator"
    assert len(snap.screen_state_hash) == 64
    assert not shot_dir.exists()  # Strictly in-memory; zero persisted files


def test_ambiguous_multi_window_rejected_without_explicit_focus_confirmation(
    tmp_path: Path,
) -> None:
    stop = EmergencyStopController(session_id="sess-5b-multiwin")
    consented_cap, _, _ = _make_consented_capturer(tmp_path, stop=stop)

    two_windows = [
        {
            "window_id": "win-1",
            "owner_pid": 4200,
            "owner_name": "Notes",
            "window_title": "Note A",
            "layer": 0,
            "alpha": 1.0,
            "bounds": {"left": 50, "top": 50, "width": 300, "height": 300},
        },
        {
            "window_id": "win-2",
            "owner_pid": 4200,
            "owner_name": "Notes",
            "window_title": "Note B",
            "layer": 0,
            "alpha": 1.0,
            "bounds": {"left": 400, "top": 50, "width": 300, "height": 300},
        },
    ]

    # Without focused_window_id -> MUST reject (never assume topmost CGWindow is focused)
    ambiguous_json = json.dumps(
        _default_probe_dict(
            app_name="Notes",
            bundle_id="com.apple.Notes",
            focused_window_id=None,
            windows=two_windows,
        )
    )
    verifier_ambig = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: ambiguous_json,
    )
    with pytest.raises(TargetVerificationError, match="Ambiguous window identity"):
        verifier_ambig.observe_frontmost_app()

    # With explicit focused_window_id matching the unoccluded top window -> succeeds
    focused_json = json.dumps(
        _default_probe_dict(
            app_name="Notes",
            bundle_id="com.apple.Notes",
            focused_window_id="win-1",
            windows=two_windows,
        )
    )
    verifier_focused = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: focused_json,
    )
    assert verifier_focused.observe_frontmost_app().window_id == "win-1"


def test_occluding_foreign_dialog_and_same_pid_modal_sheet_fail_closed(
    tmp_path: Path,
) -> None:
    stop = EmergencyStopController(session_id="sess-5b-overlay")
    consented_cap, _, _ = _make_consented_capturer(tmp_path, stop=stop)

    # 1. Foreign-PID system dialog overlapping target window
    foreign_overlay = [
        {
            "window_id": "win-sys-dialog",
            "owner_pid": 999,
            "owner_name": "CoreServicesUIAgent",
            "window_title": "Security Alert",
            "layer": 3,
            "alpha": 1.0,
            "bounds": {"left": 120, "top": 120, "width": 200, "height": 150},
        },
        {
            "window_id": "win-4200",
            "owner_pid": 4200,
            "owner_name": "Calculator",
            "window_title": "Calculator",
            "layer": 0,
            "alpha": 1.0,
            "bounds": {"left": 100, "top": 100, "width": 240, "height": 320},
        },
    ]
    v_foreign = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: json.dumps(_default_probe_dict(windows=foreign_overlay)),
    )
    with pytest.raises(TargetVerificationError, match="Occluding foreign-PID"):
        v_foreign.observe_frontmost_app()

    # 2. Same-PID modal sheet (layer > 0) overlapping target window
    same_pid_sheet = [
        {
            "window_id": "win-sheet",
            "owner_pid": 4200,
            "owner_name": "Calculator",
            "window_title": "Preferences",
            "layer": 8,
            "alpha": 1.0,
            "bounds": {"left": 110, "top": 110, "width": 180, "height": 120},
        },
        {
            "window_id": "win-4200",
            "owner_pid": 4200,
            "owner_name": "Calculator",
            "window_title": "Calculator",
            "layer": 0,
            "alpha": 1.0,
            "bounds": {"left": 100, "top": 100, "width": 240, "height": 320},
        },
    ]
    v_sheet = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: json.dumps(_default_probe_dict(windows=same_pid_sheet)),
    )
    with pytest.raises(TargetVerificationError, match="Occluding modal sheet"):
        v_sheet.observe_frontmost_app()


def test_multi_display_and_retina_coordinate_validation(tmp_path: Path) -> None:
    stop = EmergencyStopController(session_id="sess-5b-multidisplay")
    monitors = [
        {"left": 0, "top": 0, "width": 3360, "height": 1080},  # virtual combined
        {"left": 0, "top": 0, "width": 1440, "height": 900},  # Retina primary (2x)
        {"left": 1440, "top": 0, "width": 1920, "height": 1080},  # External secondary (1x)
    ]
    displays = [
        {"monitor_index": 1, "left": 0, "top": 0, "width": 1440, "height": 900, "scale_factor": 2.0},
        {
            "monitor_index": 2,
            "left": 1440,
            "top": 0,
            "width": 1920,
            "height": 1080,
            "scale_factor": 1.0,
        },
    ]
    consented_cap, _, _ = _make_consented_capturer(
        tmp_path,
        stop=stop,
        monitors=monitors,
        scales={1: 2, 2: 1},
    )

    # 1. Window cleanly on secondary external display (1x) succeeds
    win_on_m2 = [
        {
            "window_id": "win-ext",
            "owner_pid": 4200,
            "owner_name": "Calculator",
            "window_title": "Calculator",
            "layer": 0,
            "alpha": 1.0,
            "bounds": {"left": 1500, "top": 100, "width": 240, "height": 300},
        }
    ]
    v_m2 = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: json.dumps(
            _default_probe_dict(windows=win_on_m2, displays=displays)
        ),
    )
    snap = v_m2.observe_target_state()
    assert snap.window_id == "win-ext"

    # 2. Window spanning monitor 1 and monitor 2 MUST fail closed
    spanning_win = [
        {
            "window_id": "win-span",
            "owner_pid": 4200,
            "owner_name": "Calculator",
            "window_title": "Calculator",
            "layer": 0,
            "alpha": 1.0,
            "bounds": {"left": 1350, "top": 100, "width": 240, "height": 300},
        }
    ]
    v_span = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: json.dumps(
            _default_probe_dict(windows=spanning_win, displays=displays)
        ),
    )
    with pytest.raises(TargetVerificationError, match="spans 2 displays"):
        v_span.observe_target_state()

    # 3. Retina scale mismatch between probe metadata (2.0x) and captured pixels (1.0x) fails closed
    bad_scale_cap, _, _ = _make_consented_capturer(
        tmp_path,
        stop=stop,
        monitors=monitors,
        scales={1: 1, 2: 1},  # Returns 1x pixels even though display claims 2.0x
    )
    v_bad_scale = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=bad_scale_cap,
        probe_runner=lambda _t: json.dumps(_default_probe_dict(displays=displays)),
    )
    with pytest.raises(TargetVerificationError, match="display scaling"):
        v_bad_scale.observe_target_state()


def test_bracketed_consistency_check_fails_closed_on_mid_capture_change(tmp_path: Path) -> None:
    stop = EmergencyStopController(session_id="sess-5b-bracket")
    consented_cap, _, _ = _make_consented_capturer(tmp_path, stop=stop)

    responses = [
        json.dumps(_default_probe_dict()),
        json.dumps(
            _default_probe_dict(
                windows=[
                    {
                        "window_id": "win-4200",
                        "owner_pid": 4200,
                        "owner_name": "Calculator",
                        "window_title": "Calculator",
                        "layer": 0,
                        "alpha": 1.0,
                        # Window moved slightly during capture
                        "bounds": {"left": 140, "top": 100, "width": 240, "height": 320},
                    }
                ]
            )
        ),
    ]

    verifier = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: responses.pop(0),
    )
    with pytest.raises(TargetVerificationError, match="changed during bracketed screen capture"):
        verifier.observe_target_state()


def test_missing_window_title_probe_timeout_consent_and_no_disk_persistence(
    tmp_path: Path,
) -> None:
    stop = EmergencyStopController(session_id="sess-5b-errors")
    consented_cap, _, _ = _make_consented_capturer(tmp_path, stop=stop)

    # 1. Missing window_title fails closed with factual message (not definitive permission claim)
    untitled_json = json.dumps(
        _default_probe_dict(
            windows=[
                {
                    "window_id": "win-4200",
                    "owner_pid": 4200,
                    "owner_name": "Calculator",
                    "window_title": "",
                    "layer": 0,
                    "alpha": 1.0,
                    "bounds": {"left": 100, "top": 100, "width": 240, "height": 320},
                }
            ]
        )
    )
    v_untitled = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: untitled_json,
    )
    with pytest.raises(TargetVerificationError, match="missing or empty") as exc_info:
        v_untitled.observe_frontmost_app()
    assert "may reflect" in str(exc_info.value)

    # 2. Subprocess timeout fails closed
    v_timeout = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: (_ for _ in ()).throw(
            subprocess.TimeoutExpired(cmd="osascript", timeout=2.0)
        ),
    )
    with pytest.raises(TargetVerificationError, match="timed out"):
        v_timeout.observe_frontmost_app()

    # 3. Missing LOCAL_SCREEN_CAPTURE consent blocks observe_target_state
    no_consent_cap, _, _ = _make_consented_capturer(tmp_path, stop=stop, grant_local=False)
    v_no_consent = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=no_consent_cap,
        probe_runner=lambda _t: json.dumps(_default_probe_dict()),
    )
    with pytest.raises(LocalScreenConsentError):
        v_no_consent.observe_target_state()

    # 4. Misbehaving capturer returning saved_path != None is rejected
    class _PersistingCapturer:
        def capture(self, *args: Any, **kwargs: Any) -> CapturedFrame:
            return CapturedFrame(
                capture_id="bad-persist",
                scope_label="test",
                mime_type="image/png",
                image_bytes=b"\x89PNG\r\n\x1a\nfake",
                display=DisplayMetadata(
                    monitor_index=1,
                    logical_width=240,
                    logical_height=320,
                    original_pixel_width=480,
                    original_pixel_height=640,
                    encoded_pixel_width=480,
                    encoded_pixel_height=640,
                    scale_factor=2.0,
                    was_resized=False,
                ),
                region=CaptureRegion(left=100, top=100, width=240, height=320),
                saved_path=tmp_path / "illegal.screenshot.png",
            )

    v_persist_guard = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=_PersistingCapturer(),  # type: ignore[arg-type]
        probe_runner=lambda _t: json.dumps(_default_probe_dict()),
    )
    with pytest.raises(TargetVerificationError, match="persisted to disk"):
        v_persist_guard.observe_target_state()


def test_hardened_ledger_blocks_session_id_reuse_and_concurrent_executor_creation() -> None:
    # 1. SessionApprovalLedger is append-only (no reset/clear methods)
    assert not hasattr(SessionApprovalLedger, "clear")
    assert not hasattr(SessionApprovalLedger, "reset")

    # 2. EmergencyStopController.start_new_session refuses session_id reuse
    stop1 = EmergencyStopController(session_id="sess-unique-5b-01", authorized_by="user")
    stop1.trigger("stop")
    with pytest.raises(ValueError, match="session-ID reuse is prohibited"):
        EmergencyStopController.start_new_session(
            authorized_by="user",
            explicit_authorization=True,
            session_id="sess-unique-5b-01",
        )

    # 3. 8 concurrently created MacOSDesktopExecutor instances racing on the same approval -> 1 wins
    settings = load_settings(env_file=None)
    stop_race = EmergencyStopController(session_id="sess-concurrent-exec-5b")
    auth = RealDesktopAuthorization(
        session_id="sess-concurrent-exec-5b",
        task_id="task-race-5b",
        authorized_app="Calculator",
        authorized_bundle_id="com.apple.calculator",
        allowed_actions=(ActionType.NOOP,),
        authorized_by="user",
        explicit_human_authorization=True,
        granted_at=FIXED_NOW,
    )
    snap = TargetStateSnapshot(
        app_name="Calculator",
        bundle_id="com.apple.calculator",
        pid=4200,
        window_id="win-4200",
        window_title="Calculator",
        screen_state_hash=hashlib.sha256(b"frame").hexdigest(),
        captured_at=FIXED_NOW,
    )
    prop = ActionProposal(
        proposal_id="prop-concurrent-ledger-5b",
        task_id="task-race-5b",
        step_number=1,
        action_type=ActionType.NOOP,
        target_app="Calculator",
        rationale="Concurrent ledger race test.",
    )
    decision = ApprovalDecision(
        proposal_id=prop.proposal_id,
        proposal_fingerprint=prop.payload_fingerprint(),
        status=ApprovalStatus.APPROVED,
        decided_at=FIXED_NOW,
        task_id=prop.task_id,
        session_id="sess-concurrent-exec-5b",
        step_number=1,
        expires_at=FIXED_NOW + timedelta(seconds=60),
        target_snapshot=snap,
    )

    class _StaticVerifier:
        def observe_target_state(self) -> TargetStateSnapshot:
            return snap

        def observe_frontmost_app(self) -> AppIdentity:
            return AppIdentity(
                app_name="Calculator",
                bundle_id="com.apple.calculator",
                pid=4200,
                window_id="win-4200",
                window_title="Calculator",
            )

    def _spawn_and_execute(_idx: int) -> bool:
        ex = MacOSDesktopExecutor(
            settings,
            emergency_stop=stop_race,
            target_verifier=_StaticVerifier(),
            clock=lambda: FIXED_NOW,
        )
        try:
            res = ex.execute_approved(prop, decision, authorization=auth, now=FIXED_NOW)
            return res.status == DesktopExecutionStatus.EXECUTED
        except PermissionError:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_spawn_and_execute, range(8)))

    assert results.count(True) == 1
    assert results.count(False) == 7
