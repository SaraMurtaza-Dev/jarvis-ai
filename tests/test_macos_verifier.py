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
from jarvis.executor.macos_verifier import _MACOS_WINDOW_PROBE_JXA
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
    dock_state: dict[str, Any] | None = None,
    include_dock_state: bool = True,
    windows: list[dict[str, Any]] | None = None,
    displays: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    resolved_dock = (
        dock_state
        if dock_state is not None
        else {
            "autohide": False,
            "autohide_source": "explicit",
            "magnification": False,
            "magnification_source": "explicit",
            "orientation": "bottom",
            "orientation_source": "explicit",
        }
    )
    payload: dict[str, Any] = {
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
                "visible_frame": {"left": 0, "top": 33, "width": 1440, "height": 797},
            }
        ],
    }
    if include_dock_state:
        payload["dock_state"] = resolved_dock
    return payload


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
        screen_capture_preflight=lambda: True,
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
        {
            "monitor_index": 1,
            "left": 0,
            "top": 0,
            "width": 1440,
            "height": 900,
            "scale_factor": 2.0,
            "visible_frame": {"left": 0, "top": 33, "width": 1440, "height": 797},
        },
        {
            "monitor_index": 2,
            "left": 1440,
            "top": 0,
            "width": 1920,
            "height": 1080,
            "scale_factor": 1.0,
            "visible_frame": {"left": 1440, "top": 25, "width": 1920, "height": 1055},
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
        screen_capture_preflight=lambda: True,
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
        screen_capture_preflight=lambda: True,
    )
    with pytest.raises(TargetVerificationError, match="spans 2 displays"):
        v_span.observe_target_state()

    # 3. Valid 1.0x logical capture on a 2.0x Retina display succeeds and records 1.0x capture scale
    logical_1x_cap, _, _ = _make_consented_capturer(
        tmp_path,
        stop=stop,
        monitors=monitors,
        scales={1: 1, 2: 1},
    )
    v_logical_1x = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=logical_1x_cap,
        probe_runner=lambda _t: json.dumps(_default_probe_dict(displays=displays)),
        screen_capture_preflight=lambda: True,
    )
    snap_1x = v_logical_1x.observe_target_state()
    assert snap_1x.window_id == "win-4200"
    assert v_logical_1x.last_observed_capture_scale == 1.0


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
        screen_capture_preflight=lambda: True,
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
        screen_capture_preflight=lambda: True,
    )
    with pytest.raises(LocalScreenConsentError):
        v_no_consent.observe_target_state()

    # 4. Misbehaving capturer returning saved_path != None is rejected
    class _PersistingCapturer:
        def require_local_consent(self, task_id: str) -> None:
            return None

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
        screen_capture_preflight=lambda: True,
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


def test_jxa_probe_avoids_invalid_isnil_and_empty_window_list_fails_closed(
    tmp_path: Path,
) -> None:
    # Regression test: bridged JXA objects on macOS do not expose .isNil(),
    # and CFArrayRef must be cast via ObjC.castRefToObject before deepUnwrap.
    assert ".isNil()" not in _MACOS_WINDOW_PROBE_JXA
    assert "ObjC.castRefToObject(cfList)" in _MACOS_WINDOW_PROBE_JXA
    assert "Array.isArray(arr)" in _MACOS_WINDOW_PROBE_JXA

    stop = EmergencyStopController(session_id="sess-5b-empty-wins")
    consented_cap, _, _ = _make_consented_capturer(tmp_path, stop=stop)
    empty_json = json.dumps(_default_probe_dict(windows=[]))
    verifier = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: empty_json,
    )
    with pytest.raises(TargetVerificationError, match="No visible standard window found"):
        verifier.observe_frontmost_app()


def _authentic_dock_window(
    *,
    left: int = 0,
    top: int = 0,
    width: int = 1440,
    height: int = 900,
) -> dict[str, Any]:
    return {
        "window_id": "win-dock-20",
        "owner_pid": 644,
        "owner_name": "Dock",
        "owner_bundle_id": "com.apple.dock",
        "owner_executable_path": "/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock",
        "window_title": "Dock",
        "layer": 20,
        "alpha": 1.0,
        "bounds": {"left": left, "top": top, "width": width, "height": height},
    }


def test_visible_frame_allows_verified_dock_backing_canvas_when_target_inside_visible_frame(
    tmp_path: Path,
) -> None:
    stop = EmergencyStopController(session_id="sess-5b-dock-ok")
    consented_cap, _, _ = _make_consented_capturer(tmp_path, stop=stop)

    windows = [
        _authentic_dock_window(left=0, top=0, width=1440, height=900),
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
    verifier = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: json.dumps(_default_probe_dict(windows=windows)),
        screen_capture_preflight=lambda: True,
    )
    snap = verifier.observe_target_state()
    assert snap.app_name == "Calculator"
    assert snap.window_id == "win-4200"


def test_target_extending_outside_visible_frame_into_dock_or_menubar_fails_closed(
    tmp_path: Path,
) -> None:
    stop = EmergencyStopController(session_id="sess-5b-outside-vf")
    consented_cap, _, _ = _make_consented_capturer(tmp_path, stop=stop)

    # Bottom of window reaches y=860 > visible_frame bottom (33 + 797 = 830) -> overlaps Dock bar
    dock_overlapping_target = [
        _authentic_dock_window(),
        {
            "window_id": "win-4200",
            "owner_pid": 4200,
            "owner_name": "Calculator",
            "window_title": "Calculator",
            "layer": 0,
            "alpha": 1.0,
            "bounds": {"left": 100, "top": 540, "width": 240, "height": 320},
        },
    ]
    v_dock_overlap = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: json.dumps(_default_probe_dict(windows=dock_overlapping_target)),
    )
    with pytest.raises(TargetVerificationError, match="outside display visible_frame"):
        v_dock_overlap.observe_frontmost_app()

    # Top of window at y=10 < visible_frame top (33) -> overlaps Menu Bar
    menubar_overlapping_target = [
        _authentic_dock_window(),
        {
            "window_id": "win-4200",
            "owner_pid": 4200,
            "owner_name": "Calculator",
            "window_title": "Calculator",
            "layer": 0,
            "alpha": 1.0,
            "bounds": {"left": 100, "top": 10, "width": 240, "height": 320},
        },
    ]
    v_menu_overlap = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: json.dumps(
            _default_probe_dict(windows=menubar_overlapping_target)
        ),
    )
    with pytest.raises(TargetVerificationError, match="outside display visible_frame"):
        v_menu_overlap.observe_frontmost_app()


@pytest.mark.parametrize(
    "spoof_overrides",
    [
        {"owner_bundle_id": "com.untrusted.fake-dock"},
        {"owner_executable_path": "/Applications/FakeDock.app/Contents/MacOS/Dock"},
        {"owner_bundle_id": ""},
        {"owner_executable_path": ""},
    ],
)
def test_spoofed_dock_identity_fails_closed(
    tmp_path: Path,
    spoof_overrides: dict[str, str],
) -> None:
    stop = EmergencyStopController(session_id="sess-5b-spoof-dock")
    consented_cap, _, _ = _make_consented_capturer(tmp_path, stop=stop)

    spoofed = {**_authentic_dock_window(), **spoof_overrides}
    windows = [
        spoofed,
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
    verifier = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: json.dumps(_default_probe_dict(windows=windows)),
    )
    with pytest.raises(TargetVerificationError, match="Occluding foreign-PID"):
        verifier.observe_frontmost_app()


def test_secondary_dock_overlay_fails_closed(tmp_path: Path) -> None:
    stop = EmergencyStopController(session_id="sess-5b-dock-overlay")
    consented_cap, _, _ = _make_consented_capturer(tmp_path, stop=stop)

    # A second com.apple.dock window (e.g. Launchpad / Mission Control / Dock stack popover)
    dock_popover = {
        "window_id": "win-dock-stack",
        "owner_pid": 644,
        "owner_name": "Dock",
        "owner_bundle_id": "com.apple.dock",
        "owner_executable_path": "/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock",
        "window_title": "Launchpad",
        "layer": 25,
        "alpha": 1.0,
        "bounds": {"left": 0, "top": 0, "width": 1440, "height": 900},
    }
    windows = [
        dock_popover,
        _authentic_dock_window(),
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
    verifier = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: json.dumps(_default_probe_dict(windows=windows)),
    )
    with pytest.raises(TargetVerificationError, match="Occluding foreign-PID"):
        verifier.observe_frontmost_app()


def test_missing_or_invalid_visible_frame_metadata_fails_closed(tmp_path: Path) -> None:
    stop = EmergencyStopController(session_id="sess-5b-missing-vf")
    consented_cap, _, _ = _make_consented_capturer(tmp_path, stop=stop)

    # 1. Missing visible_frame
    no_vf_displays = [
        {"monitor_index": 1, "left": 0, "top": 0, "width": 1440, "height": 900, "scale_factor": 2.0}
    ]
    v_missing = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: json.dumps(_default_probe_dict(displays=no_vf_displays)),
    )
    with pytest.raises(TargetVerificationError, match="missing visible_frame"):
        v_missing.observe_frontmost_app()

    # 2. Invalid visible_frame extending outside parent display bounds
    bad_vf_displays = [
        {
            "monitor_index": 1,
            "left": 0,
            "top": 0,
            "width": 1440,
            "height": 900,
            "scale_factor": 2.0,
            "visible_frame": {"left": 0, "top": 0, "width": 1600, "height": 900},
        }
    ]
    v_invalid = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: json.dumps(_default_probe_dict(displays=bad_vf_displays)),
    )
    with pytest.raises(TargetVerificationError, match="exceeds display frame bounds"):
        v_invalid.observe_frontmost_app()


def test_real_foreign_menubar_agent_overlay_continues_to_fail_closed(tmp_path: Path) -> None:
    stop = EmergencyStopController(session_id="sess-5b-menubar-overlay")
    consented_cap, _, _ = _make_consented_capturer(tmp_path, stop=stop)

    windows = [
        {
            "window_id": "win-menubar-agent",
            "owner_pid": 646,
            "owner_name": "MenuBarAgent",
            "owner_bundle_id": "com.apple.MenuBarAgent",
            "owner_executable_path": "/System/Library/CoreServices/MenuBarAgent.app/Contents/MacOS/MenuBarAgent",
            "window_title": "Control Center",
            "layer": 2005,
            "alpha": 1.0,
            "bounds": {"left": 150, "top": 120, "width": 300, "height": 180},
        },
        _authentic_dock_window(),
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
    verifier = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: json.dumps(_default_probe_dict(windows=windows)),
    )
    with pytest.raises(TargetVerificationError, match="Occluding foreign-PID"):
        verifier.observe_frontmost_app()


def test_jxa_dock_pref_reader_never_defaults_missing_preferences_to_false() -> None:
    assert "function readBoolPref(defaults, key)" in _MACOS_WINDOW_PROBE_JXA
    assert "var val = raw ? ObjC.unwrap(raw) : undefined;" in _MACOS_WINDOW_PROBE_JXA
    assert 'if (val === undefined || val === null) {\n      return { value: null, source: "unset" };' in _MACOS_WINDOW_PROBE_JXA


@pytest.mark.parametrize(
    "bad_dock_state",
    [
        {
            "autohide": True,
            "autohide_source": "explicit",
            "magnification": False,
            "magnification_source": "explicit",
            "orientation": "bottom",
            "orientation_source": "explicit",
        },
        {
            "autohide": None,
            "autohide_source": "invalid",
            "magnification": False,
            "magnification_source": "explicit",
            "orientation": "bottom",
            "orientation_source": "explicit",
        },
        {
            "autohide": None,
            "autohide_source": "unreadable",
            "magnification": False,
            "magnification_source": "explicit",
            "orientation": "bottom",
            "orientation_source": "explicit",
        },
        {
            "autohide": False,
            "autohide_source": "explicit",
            "magnification": True,
            "magnification_source": "explicit",
            "orientation": "bottom",
            "orientation_source": "explicit",
        },
        {
            "autohide": False,
            "autohide_source": "explicit",
            "magnification": None,
            "magnification_source": None,
            "orientation": "bottom",
            "orientation_source": "explicit",
        },
    ],
)
def test_dock_autohide_magnification_or_missing_preferences_fail_closed(
    tmp_path: Path,
    bad_dock_state: dict[str, Any],
) -> None:
    stop = EmergencyStopController(session_id="sess-5b-dock-pref")
    consented_cap, _, _ = _make_consented_capturer(tmp_path, stop=stop)

    windows = [
        _authentic_dock_window(),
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
    verifier = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: json.dumps(
            _default_probe_dict(dock_state=bad_dock_state, windows=windows)
        ),
    )
    with pytest.raises(TargetVerificationError, match="Occluding foreign-PID"):
        verifier.observe_frontmost_app()


def test_missing_dock_state_section_fails_closed(tmp_path: Path) -> None:
    stop = EmergencyStopController(session_id="sess-5b-no-dock-state")
    consented_cap, _, _ = _make_consented_capturer(tmp_path, stop=stop)

    windows = [
        _authentic_dock_window(),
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
    verifier = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: json.dumps(
            _default_probe_dict(include_dock_state=False, windows=windows)
        ),
    )
    with pytest.raises(TargetVerificationError, match="Occluding foreign-PID"):
        verifier.observe_frontmost_app()


def test_menu_bar_only_inset_fails_closed_while_bottom_left_right_dock_insets_work(
    tmp_path: Path,
) -> None:
    stop = EmergencyStopController(session_id="sess-5b-insets")
    consented_cap, _, _ = _make_consented_capturer(tmp_path, stop=stop)

    base_windows = [
        _authentic_dock_window(),
        {
            "window_id": "win-4200",
            "owner_pid": 4200,
            "owner_name": "Calculator",
            "window_title": "Calculator",
            "layer": 0,
            "alpha": 1.0,
            "bounds": {"left": 200, "top": 100, "width": 240, "height": 320},
        },
    ]

    # 1. Menu-bar-only inset (top=33, bottom=0, left=0, right=0) MUST fail closed
    menubar_only_displays = [
        {
            "monitor_index": 1,
            "left": 0,
            "top": 0,
            "width": 1440,
            "height": 900,
            "scale_factor": 2.0,
            "visible_frame": {"left": 0, "top": 33, "width": 1440, "height": 867},
        }
    ]
    v_menubar_only = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: json.dumps(
            _default_probe_dict(
                dock_state={"autohide": False, "magnification": False, "orientation": None},
                windows=base_windows,
                displays=menubar_only_displays,
            )
        ),
    )
    with pytest.raises(TargetVerificationError, match="Occluding foreign-PID"):
        v_menubar_only.observe_frontmost_app()

    # 2. Left Dock inset with orientation='left' passes; orientation='right' fails closed
    left_dock_displays = [
        {
            "monitor_index": 1,
            "left": 0,
            "top": 0,
            "width": 1440,
            "height": 900,
            "scale_factor": 2.0,
            "visible_frame": {"left": 70, "top": 33, "width": 1370, "height": 867},
        }
    ]
    v_left_ok = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: json.dumps(
            _default_probe_dict(
                dock_state={
                    "autohide": False,
                    "autohide_source": "explicit",
                    "magnification": False,
                    "magnification_source": "explicit",
                    "orientation": "left",
                    "orientation_source": "explicit",
                },
                windows=base_windows,
                displays=left_dock_displays,
            )
        ),
    )
    assert v_left_ok.observe_frontmost_app().app_name == "Calculator"

    v_left_mismatch = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: json.dumps(
            _default_probe_dict(
                dock_state={
                    "autohide": False,
                    "autohide_source": "explicit",
                    "magnification": False,
                    "magnification_source": "explicit",
                    "orientation": "right",
                    "orientation_source": "explicit",
                },
                windows=base_windows,
                displays=left_dock_displays,
            )
        ),
    )
    with pytest.raises(TargetVerificationError, match="Occluding foreign-PID"):
        v_left_mismatch.observe_frontmost_app()

    # 3. Right Dock inset with orientation='right' passes
    right_dock_displays = [
        {
            "monitor_index": 1,
            "left": 0,
            "top": 0,
            "width": 1440,
            "height": 900,
            "scale_factor": 2.0,
            "visible_frame": {"left": 0, "top": 33, "width": 1370, "height": 867},
        }
    ]
    v_right_ok = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: json.dumps(
            _default_probe_dict(
                dock_state={
                    "autohide": False,
                    "autohide_source": "explicit",
                    "magnification": False,
                    "magnification_source": "explicit",
                    "orientation": "right",
                    "orientation_source": "explicit",
                },
                windows=base_windows,
                displays=right_dock_displays,
            )
        ),
    )
    assert v_right_ok.observe_frontmost_app().app_name == "Calculator"


@pytest.mark.parametrize(
    "bad_orientation_state",
    [
        {
            "autohide": False,
            "autohide_source": "explicit",
            "magnification": False,
            "magnification_source": "explicit",
            "orientation": None,
            "orientation_source": None,
        },
        {
            "autohide": False,
            "autohide_source": "explicit",
            "magnification": False,
            "magnification_source": "explicit",
            "orientation": None,
            "orientation_source": "invalid",
        },
        {
            "autohide": False,
            "autohide_source": "explicit",
            "magnification": False,
            "magnification_source": "explicit",
            "orientation": None,
            "orientation_source": "unreadable",
        },
        {
            "autohide": False,
            "autohide_source": "explicit",
            "magnification": False,
            "magnification_source": "explicit",
            "orientation": None,
            "orientation_source": "explicit",
        },
    ],
)
def test_missing_invalid_or_unreadable_dock_orientation_fails_closed_even_with_bottom_inset(
    tmp_path: Path,
    bad_orientation_state: dict[str, Any],
) -> None:
    stop = EmergencyStopController(session_id="sess-5b-bad-orient")
    consented_cap, _, _ = _make_consented_capturer(tmp_path, stop=stop)

    windows = [
        _authentic_dock_window(),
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
    verifier = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: json.dumps(
            _default_probe_dict(dock_state=bad_orientation_state, windows=windows)
        ),
    )
    with pytest.raises(TargetVerificationError, match="Occluding foreign-PID"):
        verifier.observe_frontmost_app()


def test_confirmed_unset_dock_orientation_accepts_only_bottom_default_and_rejects_geometry_inference(
    tmp_path: Path,
) -> None:
    stop = EmergencyStopController(session_id="sess-5b-unset-orient")
    consented_cap, _, _ = _make_consented_capturer(tmp_path, stop=stop)

    # All three preferences genuinely unset on a readable com.apple.dock suite (macOS defaults)
    unset_dock_state = {
        "autohide": None,
        "autohide_source": "unset",
        "magnification": None,
        "magnification_source": "unset",
        "orientation": None,
        "orientation_source": "unset",
    }
    windows = [
        _authentic_dock_window(),
        {
            "window_id": "win-4200",
            "owner_pid": 4200,
            "owner_name": "Calculator",
            "window_title": "Calculator",
            "layer": 0,
            "alpha": 1.0,
            "bounds": {"left": 200, "top": 100, "width": 240, "height": 320},
        },
    ]

    # 1. Confirmed unset + matching bottom inset (default display) -> passes
    v_bottom_default = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: json.dumps(
            _default_probe_dict(dock_state=unset_dock_state, windows=windows)
        ),
    )
    assert v_bottom_default.observe_frontmost_app().app_name == "Calculator"

    # 2. Confirmed unset + left inset -> MUST fail closed (never infer 'left' from geometry alone)
    left_displays = [
        {
            "monitor_index": 1,
            "left": 0,
            "top": 0,
            "width": 1440,
            "height": 900,
            "scale_factor": 2.0,
            "visible_frame": {"left": 70, "top": 33, "width": 1370, "height": 867},
        }
    ]
    v_left_unset = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: json.dumps(
            _default_probe_dict(
                dock_state=unset_dock_state,
                windows=windows,
                displays=left_displays,
            )
        ),
    )
    with pytest.raises(TargetVerificationError, match="Occluding foreign-PID"):
        v_left_unset.observe_frontmost_app()


def test_dock_settings_changing_between_bracketed_probes_fails_closed(tmp_path: Path) -> None:
    stop = EmergencyStopController(session_id="sess-5b-dock-drift")
    consented_cap, _, _ = _make_consented_capturer(tmp_path, stop=stop)

    # Probe #1 sees bottom orientation; Probe #2 sees orientation changed to None (or autohide toggled)
    probe_responses = [
        json.dumps(
            _default_probe_dict(
                dock_state={"autohide": False, "magnification": False, "orientation": "bottom"}
            )
        ),
        json.dumps(
            _default_probe_dict(
                dock_state={"autohide": False, "magnification": False, "orientation": None}
            )
        ),
    ]
    verifier = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=consented_cap,
        probe_runner=lambda _t: probe_responses.pop(0),
        screen_capture_preflight=lambda: True,
    )
    with pytest.raises(TargetVerificationError, match="Dock state changed"):
        verifier.observe_target_state()


def _make_static_frame_capturer(
    *,
    monitor_index: int = 1,
    logical_width: int = 240,
    logical_height: int = 320,
    original_pixel_width: int = 240,
    original_pixel_height: int = 320,
    encoded_pixel_width: int | None = None,
    encoded_pixel_height: int | None = None,
    scale_factor: float = 1.0,
    was_resized: bool = False,
) -> Any:
    enc_w = encoded_pixel_width if encoded_pixel_width is not None else original_pixel_width
    enc_h = encoded_pixel_height if encoded_pixel_height is not None else original_pixel_height

    class _StaticCapturer:
        def require_local_consent(self, task_id: str) -> None:
            return None

        def capture(self, *args: Any, **kwargs: Any) -> CapturedFrame:
            return CapturedFrame(
                capture_id="cap-geom-test",
                scope_label="geom-test",
                mime_type="image/png",
                image_bytes=b"\x89PNG\r\n\x1a\nfake-bytes",
                display=DisplayMetadata(
                    monitor_index=monitor_index,
                    logical_width=logical_width,
                    logical_height=logical_height,
                    original_pixel_width=original_pixel_width,
                    original_pixel_height=original_pixel_height,
                    encoded_pixel_width=enc_w,
                    encoded_pixel_height=enc_h,
                    scale_factor=scale_factor,
                    was_resized=was_resized,
                ),
                region=CaptureRegion(left=100, top=100, width=logical_width, height=logical_height),
                saved_path=None,
            )

    return _StaticCapturer()


def test_pixel_geometry_supports_valid_1x_and_2x_captures_and_records_observed_scale() -> None:
    probe_json = json.dumps(_default_probe_dict())  # 2.0x Retina display in probe metadata

    # 1. Realistic 2.0x Retina display producing a 1.0x logical capture (240x320 pixels for 240x320
    #    logical), even if DisplayMetadata.scale_factor reports the display's 2.0x backing scale:
    #    last_observed_capture_scale MUST be derived from pixels/logical (1.0), not display 2.0.
    v_1x = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=_make_static_frame_capturer(
            logical_width=240,
            logical_height=320,
            original_pixel_width=240,
            original_pixel_height=320,
            scale_factor=2.0,
        ),
        probe_runner=lambda _t: probe_json,
        screen_capture_preflight=lambda: True,
    )
    snap_1x = v_1x.observe_target_state()
    assert snap_1x.window_id == "win-4200"
    assert v_1x.last_observed_capture_scale == 1.0

    # 2. Valid 2.0x native Retina capture on a 2.0x Retina display -> derived scale is 2.0
    v_2x = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=_make_static_frame_capturer(
            logical_width=240,
            logical_height=320,
            original_pixel_width=480,
            original_pixel_height=640,
            scale_factor=2.0,
        ),
        probe_runner=lambda _t: probe_json,
        screen_capture_preflight=lambda: True,
    )
    snap_2x = v_2x.observe_target_state()
    assert snap_2x.window_id == "win-4200"
    assert v_2x.last_observed_capture_scale == 2.0


@pytest.mark.parametrize(
    ("capturer_kwargs", "error_pattern"),
    [
        # 3. Invalid intermediate scaling (1.5x on a 2.0x display)
        (
            {"original_pixel_width": 360, "original_pixel_height": 480, "scale_factor": 1.5},
            "1.0x logical or native macOS display scaling",
        ),
        # 4. Incorrect pixel dimensions
        (
            {"original_pixel_width": 300, "original_pixel_height": 320, "scale_factor": 1.25},
            "1.0x logical or native macOS display scaling",
        ),
        # 5. Unexpected resizing (was_resized=True or encoded != original)
        (
            {
                "original_pixel_width": 480,
                "original_pixel_height": 640,
                "encoded_pixel_width": 240,
                "encoded_pixel_height": 320,
                "scale_factor": 2.0,
                "was_resized": True,
            },
            "unexpected resizing",
        ),
        # 6. Monitor index mismatch
        (
            {
                "monitor_index": 2,
                "original_pixel_width": 240,
                "original_pixel_height": 320,
                "scale_factor": 1.0,
            },
            "metadata mismatch",
        ),
    ],
)
def test_pixel_geometry_rejects_invalid_scaling_dimensions_resizing_and_monitor_mismatch(
    capturer_kwargs: dict[str, Any],
    error_pattern: str,
) -> None:
    probe_json = json.dumps(_default_probe_dict())
    verifier = MacOSTargetStateVerifier(
        task_id="task-5b",
        consented_capturer=_make_static_frame_capturer(**capturer_kwargs),
        probe_runner=lambda _t: probe_json,
        screen_capture_preflight=lambda: True,
    )
    with pytest.raises(TargetVerificationError, match=error_pattern):
        verifier.observe_target_state()


class _CountingBackendCapturer:
    """Mock capture backend that counts every invocation to prove zero-call enforcement."""

    def __init__(self, inner: MssScreenCapturer | None = None) -> None:
        self._inner = inner
        self.calls: int = 0
        self.persist_values: list[bool] = []

    def capture(self, *args: Any, **kwargs: Any) -> CapturedFrame:
        self.calls += 1
        self.persist_values.append(bool(kwargs.get("persist", False)))
        if self._inner is not None:
            return self._inner.capture(*args, **kwargs)
        raise AssertionError("Capture backend must never be called when denied.")


def test_c2a_application_consent_denied_blocks_before_preflight_and_never_calls_backend() -> None:
    """C2-A (mocked): LOCAL_SCREEN_CAPTURE=False raises LocalScreenConsentError before backend."""
    stop = EmergencyStopController(session_id="sess-c2a-mock")
    consent = ConsentManager(emergency_stop=stop)
    assert consent.has_consent("task-c2a", ConsentScope.LOCAL_SCREEN_CAPTURE) is False
    assert consent.has_consent("task-c2a", ConsentScope.SEND_VISUAL_TO_GEMINI) is False

    backend = _CountingBackendCapturer()
    consented = ConsentedScreenCapturer(backend, consent)  # type: ignore[arg-type]
    preflight_calls = 0
    probe_calls = 0

    def _preflight() -> bool:
        nonlocal preflight_calls
        preflight_calls += 1
        return True

    def _probe(_t: float) -> str:
        nonlocal probe_calls
        probe_calls += 1
        return json.dumps(_default_probe_dict())

    verifier = MacOSTargetStateVerifier(
        task_id="task-c2a",
        consented_capturer=consented,
        probe_runner=_probe,
        screen_capture_preflight=_preflight,
    )
    with pytest.raises(LocalScreenConsentError):
        verifier.observe_target_state()

    assert backend.calls == 0
    assert preflight_calls == 0
    assert probe_calls == 0


def test_c2b_macos_screen_recording_denied_raises_target_verification_error_and_never_calls_backend() -> (
    None
):
    """C2-B: LOCAL_SCREEN_CAPTURE=True + mocked CGPreflightScreenCaptureAccess()=False fails closed."""
    stop = EmergencyStopController(session_id="sess-c2b-mock")
    consent = ConsentManager(emergency_stop=stop)
    consent.grant("task-c2b", ConsentScope.LOCAL_SCREEN_CAPTURE, granted_by="user")
    assert consent.has_consent("task-c2b", ConsentScope.LOCAL_SCREEN_CAPTURE) is True
    assert consent.has_consent("task-c2b", ConsentScope.SEND_VISUAL_TO_GEMINI) is False

    backend = _CountingBackendCapturer()
    consented = ConsentedScreenCapturer(backend, consent)  # type: ignore[arg-type]
    probe_calls = 0

    def _probe(_t: float) -> str:
        nonlocal probe_calls
        probe_calls += 1
        return json.dumps(_default_probe_dict())

    verifier = MacOSTargetStateVerifier(
        task_id="task-c2b",
        consented_capturer=consented,
        probe_runner=_probe,
        screen_capture_preflight=lambda: False,
    )
    with pytest.raises(TargetVerificationError, match="CGPreflightScreenCaptureAccess"):
        verifier.observe_target_state()

    assert backend.calls == 0
    assert probe_calls == 0

    # Also verify preflight raising an OS exception fails closed without calling backend.
    def _boom() -> bool:
        raise OSError("CoreGraphics unavailable")

    verifier_err = MacOSTargetStateVerifier(
        task_id="task-c2b",
        consented_capturer=consented,
        probe_runner=_probe,
        screen_capture_preflight=_boom,
    )
    with pytest.raises(TargetVerificationError, match="preflight check.*failed"):
        verifier_err.observe_target_state()

    assert backend.calls == 0
    assert probe_calls == 0


def test_c2c_capture_permitted_only_when_both_app_consent_and_macos_preflight_granted(
    tmp_path: Path,
) -> None:
    """C2-C: Mocked capture succeeds only when both LOCAL_SCREEN_CAPTURE and preflight are True."""
    stop = EmergencyStopController(session_id="sess-c2c-mock")
    shot_dir = tmp_path / "shots-c2c"
    settings = load_settings(env_file=None, jarvis_screenshot_dir=shot_dir)
    raw_cap = MssScreenCapturer(
        settings=settings,
        mss_factory=lambda: _FakeMssMultiDisplay(
            monitors=[
                {"left": 0, "top": 0, "width": 1440, "height": 900},
                {"left": 0, "top": 0, "width": 1440, "height": 900},
            ],
            scales={1: 2},
        ),
    )
    backend = _CountingBackendCapturer(inner=raw_cap)
    consent = ConsentManager(emergency_stop=stop)
    consent.grant("task-c2c", ConsentScope.LOCAL_SCREEN_CAPTURE, granted_by="user")
    assert consent.has_consent("task-c2c", ConsentScope.LOCAL_SCREEN_CAPTURE) is True
    assert consent.has_consent("task-c2c", ConsentScope.SEND_VISUAL_TO_GEMINI) is False

    consented = ConsentedScreenCapturer(backend, consent)  # type: ignore[arg-type]
    verifier = MacOSTargetStateVerifier(
        task_id="task-c2c",
        consented_capturer=consented,
        probe_runner=lambda _t: json.dumps(_default_probe_dict()),
        screen_capture_preflight=lambda: True,
        clock=lambda: FIXED_NOW,
    )
    snap = verifier.observe_target_state()
    assert snap.app_name == "Calculator"
    assert snap.window_id == "win-4200"
    assert backend.calls == 1
    assert backend.persist_values == [False]
    assert not shot_dir.exists()


def test_c2_default_preflight_fails_closed_when_coregraphics_or_symbol_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default preflight fails closed on CoreGraphics OSError or missing symbol without probing."""
    import ctypes

    stop = EmergencyStopController(session_id="sess-c2-cg-missing")
    consent = ConsentManager(emergency_stop=stop)
    consent.grant("task-c2-cg", ConsentScope.LOCAL_SCREEN_CAPTURE, granted_by="user")
    backend = _CountingBackendCapturer()
    consented = ConsentedScreenCapturer(backend, consent)  # type: ignore[arg-type]
    probe_calls = 0

    def _probe(_t: float) -> str:
        nonlocal probe_calls
        probe_calls += 1
        return json.dumps(_default_probe_dict())

    # 1. CoreGraphics CDLL raises OSError
    def _raise_oserror(_path: str) -> Any:
        raise OSError("CoreGraphics framework unavailable")

    monkeypatch.setattr(ctypes, "CDLL", _raise_oserror)
    verifier_oserr = MacOSTargetStateVerifier(
        task_id="task-c2-cg",
        consented_capturer=consented,
        probe_runner=_probe,
    )
    with pytest.raises(TargetVerificationError, match="preflight check.*OSError"):
        verifier_oserr.observe_target_state()
    assert backend.calls == 0
    assert probe_calls == 0

    # 2. CoreGraphics loads but lacks CGPreflightScreenCaptureAccess symbol
    class _MissingSymbolLib:
        pass

    monkeypatch.setattr(ctypes, "CDLL", lambda _path: _MissingSymbolLib())
    verifier_nosym = MacOSTargetStateVerifier(
        task_id="task-c2-cg",
        consented_capturer=consented,
        probe_runner=_probe,
    )
    with pytest.raises(TargetVerificationError, match="preflight check.*AttributeError"):
        verifier_nosym.observe_target_state()
    assert backend.calls == 0
    assert probe_calls == 0


@pytest.mark.parametrize("bad_result", ["false", 1, None, [True], {"granted": True}])
def test_c2_preflight_rejects_non_boolean_results(bad_result: Any) -> None:
    """Strict boolean enforcement rejects truthy/falsy non-boolean preflight results."""
    stop = EmergencyStopController(session_id=f"sess-c2-nonbool-{type(bad_result).__name__}")
    consent = ConsentManager(emergency_stop=stop)
    consent.grant("task-c2-nonbool", ConsentScope.LOCAL_SCREEN_CAPTURE, granted_by="user")
    backend = _CountingBackendCapturer()
    consented = ConsentedScreenCapturer(backend, consent)  # type: ignore[arg-type]
    probe_calls = 0

    def _probe(_t: float) -> str:
        nonlocal probe_calls
        probe_calls += 1
        return json.dumps(_default_probe_dict())

    verifier = MacOSTargetStateVerifier(
        task_id="task-c2-nonbool",
        consented_capturer=consented,
        probe_runner=_probe,
        screen_capture_preflight=lambda: bad_result,  # type: ignore[return-value]
    )
    with pytest.raises(TargetVerificationError, match="invalid non-boolean result"):
        verifier.observe_target_state()

    assert backend.calls == 0
    assert probe_calls == 0


def test_c2_consent_revoked_during_jxa_probe_blocks_capture_and_never_calls_backend() -> None:
    """Revoking consent during the JXA probe is caught by ConsentedScreenCapturer.capture()."""
    stop = EmergencyStopController(session_id="sess-c2-midprobe-revoke")
    consent = ConsentManager(emergency_stop=stop)
    consent.grant("task-c2-revoke", ConsentScope.LOCAL_SCREEN_CAPTURE, granted_by="user")
    backend = _CountingBackendCapturer()
    consented = ConsentedScreenCapturer(backend, consent)  # type: ignore[arg-type]
    probe_calls = 0

    def _revoking_probe(_t: float) -> str:
        nonlocal probe_calls
        probe_calls += 1
        consent.revoke("task-c2-revoke", ConsentScope.LOCAL_SCREEN_CAPTURE, revoked_by="user")
        return json.dumps(_default_probe_dict())

    verifier = MacOSTargetStateVerifier(
        task_id="task-c2-revoke",
        consented_capturer=consented,
        probe_runner=_revoking_probe,
        screen_capture_preflight=lambda: True,
    )
    with pytest.raises(LocalScreenConsentError):
        verifier.observe_target_state()

    assert probe_calls == 1
    assert backend.calls == 0


def test_c2_custom_capturer_without_consent_gate_rejected_before_probing() -> None:
    """Custom capturers missing a callable require_local_consent gate fail closed before probing."""
    preflight_calls = 0
    probe_calls = 0

    def _preflight() -> bool:
        nonlocal preflight_calls
        preflight_calls += 1
        return True

    def _probe(_t: float) -> str:
        nonlocal probe_calls
        probe_calls += 1
        return json.dumps(_default_probe_dict())

    class _UngatedCapturer:
        def __init__(self) -> None:
            self.calls = 0

        def capture(self, *args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            raise AssertionError("Ungated capturer must never be called.")

    class _NonCallableGateCapturer(_UngatedCapturer):
        require_local_consent = True

    for stub in (_UngatedCapturer(), _NonCallableGateCapturer()):
        verifier = MacOSTargetStateVerifier(
            task_id="task-c2-ungated",
            consented_capturer=stub,  # type: ignore[arg-type]
            probe_runner=_probe,
            screen_capture_preflight=_preflight,
        )
        with pytest.raises(TargetVerificationError, match="callable require_local_consent"):
            verifier.observe_target_state()
        assert stub.calls == 0

    assert preflight_calls == 0
    assert probe_calls == 0
