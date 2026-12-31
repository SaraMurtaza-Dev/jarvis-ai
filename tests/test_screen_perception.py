"""Unit and integration tests for Milestone 3 screen perception (`jarvis.perception`)."""

from __future__ import annotations

import io
import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from pydantic import ValidationError

from jarvis.config import load_settings
from jarvis.mocks import MockApprovalGate, MockDesktopExecutor, MockOrchestratorLoop
from jarvis.model import GeminiModelProvider, ProposalRequest
from jarvis.perception import (
    CaptureRegion,
    InvalidCaptureRegionError,
    MssScreenCapturer,
    ScreenCapturer,
    ScreenPerceptionError,
    ScreenPermissionError,
    cleanup_expired_screenshots_on_startup,
)
from jarvis.schemas import ActionType, StepOutcomeStatus


@dataclass
class _FakeGrab:
    size: tuple[int, int]
    bgra: bytes


class _FakeMssSession:
    def __init__(
        self,
        monitors: list[dict[str, int]],
        *,
        scale: int = 2,
        error: Exception | None = None,
    ) -> None:
        self.monitors = monitors
        self.scale = scale
        self.error = error
        self.grab_targets: list[dict[str, int]] = []

    def __enter__(self) -> _FakeMssSession:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        return None

    def grab(self, target: dict[str, int]) -> _FakeGrab:
        self.grab_targets.append(dict(target))
        if self.error is not None:
            raise self.error
        pixel_w = int(target["width"]) * self.scale
        pixel_h = int(target["height"]) * self.scale
        # Solid blue-ish BGRA pixels (4 bytes per pixel)
        bgra = bytes([200, 120, 40, 255]) * (pixel_w * pixel_h)
        return _FakeGrab(size=(pixel_w, pixel_h), bgra=bgra)


def _default_monitors() -> list[dict[str, int]]:
    return [
        {"left": 0, "top": 0, "width": 1440, "height": 900},  # virtual desktop (index 0)
        {"left": 0, "top": 0, "width": 1440, "height": 900},  # primary display (index 1)
    ]


def test_capture_region_validation_and_protocol_conformance() -> None:
    region = CaptureRegion(left=100, top=50, width=400, height=300)
    assert region.to_mss_dict() == {"left": 100, "top": 50, "width": 400, "height": 300}

    with pytest.raises(ValidationError):
        CaptureRegion(left=0, top=0, width=0, height=100)
    with pytest.raises(ValidationError):
        CaptureRegion(left=0, top=0, width=100, height=-10)

    settings = load_settings(env_file=None)
    capturer = MssScreenCapturer(settings=settings)
    assert isinstance(capturer, ScreenCapturer)


def test_full_monitor_capture_tracks_retina_scale_and_stays_in_memory_by_default(
    tmp_path: Path,
) -> None:
    screenshot_dir = tmp_path / "screenshots"
    settings = load_settings(env_file=None, jarvis_screenshot_dir=screenshot_dir)
    fake_session = _FakeMssSession(_default_monitors(), scale=2)
    capturer = MssScreenCapturer(
        settings=settings,
        mss_factory=lambda: fake_session,
        id_factory=lambda: "cap-retina-01",
    )

    frame = capturer.capture("Notes primary display", monitor_index=1)

    assert frame.capture_id == "cap-retina-01"
    assert frame.scope_label == "Notes primary display"
    assert frame.mime_type == "image/png"
    assert frame.saved_path is None
    assert not screenshot_dir.exists()  # Default persist=False writes zero files

    assert frame.display.monitor_index == 1
    assert frame.display.logical_width == 1440
    assert frame.display.logical_height == 900
    assert frame.display.original_pixel_width == 2880
    assert frame.display.original_pixel_height == 1800
    assert frame.display.encoded_pixel_width == 2880
    assert frame.display.encoded_pixel_height == 1800
    assert frame.display.scale_factor == 2.0
    assert frame.display.was_resized is False

    with Image.open(io.BytesIO(frame.image_bytes)) as img:
        assert img.format == "PNG"
        assert img.size == (2880, 1800)

    vc = frame.to_visual_context()
    assert vc.mime_type == "image/png"
    assert vc.scope_label == "Notes primary display"
    assert vc.image_bytes == frame.image_bytes


@pytest.mark.parametrize(
    ("mime_type", "expected_format"),
    [
        ("image/png", "PNG"),
        ("image/jpeg", "JPEG"),
        ("image/webp", "WEBP"),
    ],
)
def test_task_scoped_region_capture_formats_and_distinguishes_original_vs_resized_dimensions(
    mime_type: str,
    expected_format: str,
) -> None:
    settings = load_settings(env_file=None)
    fake_session = _FakeMssSession(_default_monitors(), scale=2)
    capturer = MssScreenCapturer(settings=settings, mss_factory=lambda: fake_session)

    region = CaptureRegion(left=100, top=100, width=200, height=100)
    frame = capturer.capture(
        "Notes toolbar region",
        region=region,
        mime_type=mime_type,  # type: ignore[arg-type]
        max_dimension=160,
    )

    assert fake_session.grab_targets == [{"left": 100, "top": 100, "width": 200, "height": 100}]
    assert frame.region == region
    assert frame.display.logical_width == 200
    assert frame.display.logical_height == 100
    assert frame.display.original_pixel_width == 400
    assert frame.display.original_pixel_height == 200
    assert frame.display.encoded_pixel_width == 160
    assert frame.display.encoded_pixel_height == 80
    assert frame.display.scale_factor == 2.0
    assert frame.display.was_resized is True

    # Downscaled image matches encoded_pixel_* and preserves 2:1 aspect ratio
    with Image.open(io.BytesIO(frame.image_bytes)) as img:
        assert img.format == expected_format
        assert img.size == (160, 80)


def test_out_of_bounds_region_and_invalid_monitor_raise_clean_errors() -> None:
    settings = load_settings(env_file=None)
    fake_session = _FakeMssSession(_default_monitors(), scale=1)
    capturer = MssScreenCapturer(settings=settings, mss_factory=lambda: fake_session)

    # Region extends beyond 1440 width
    oob_region = CaptureRegion(left=1300, top=100, width=200, height=100)
    with pytest.raises(InvalidCaptureRegionError):
        capturer.capture("Out of bounds window", region=oob_region)

    # Monitor index 2 does not exist
    with pytest.raises(ScreenPerceptionError, match="monitor_index=2"):
        capturer.capture("Second display", monitor_index=2)

    # Monitor index 0 (virtual desktop) rejected to encourage explicit display scoping
    with pytest.raises(ValueError, match="monitor_index"):
        capturer.capture("Combined desktop", monitor_index=0)


def test_macos_permission_denial_maps_to_screen_permission_error() -> None:
    settings = load_settings(env_file=None)
    denied_session = _FakeMssSession(
        _default_monitors(),
        error=RuntimeError("CGDisplayCreateImage failed: Screen Recording permission denied"),
    )
    capturer = MssScreenCapturer(settings=settings, mss_factory=lambda: denied_session)

    with pytest.raises(ScreenPermissionError, match="permissions"):
        capturer.capture("Notes window")


def test_expired_screenshots_cleaned_up_on_application_startup(tmp_path: Path) -> None:
    screenshot_dir = tmp_path / "screenshots"
    screenshot_dir.mkdir(parents=True)

    t0 = datetime(2026, 12, 31, 14, 0, 0, tzinfo=UTC)
    expired_file = screenshot_dir / "cap-stale.screenshot.png"
    fresh_file = screenshot_dir / "cap-recent.screenshot.png"
    unrelated_file = screenshot_dir / "notes.txt"

    expired_file.write_bytes(b"stale")
    fresh_file.write_bytes(b"fresh")
    unrelated_file.write_text("keep", encoding="utf-8")

    os.utime(expired_file, ((t0 - timedelta(seconds=600)).timestamp(),) * 2)
    os.utime(fresh_file, ((t0 - timedelta(seconds=30)).timestamp(),) * 2)

    settings = load_settings(
        env_file=None,
        jarvis_screenshot_dir=screenshot_dir,
        jarvis_screenshot_retention_seconds=300,
    )

    # Direct startup helper purges only expired screenshots
    deleted = cleanup_expired_screenshots_on_startup(settings, now=t0)
    assert deleted == 1
    assert not expired_file.exists()
    assert fresh_file.exists()
    assert unrelated_file.exists()

    # Instantiating MssScreenCapturer also purges expired screenshots automatically on startup
    second_expired = screenshot_dir / "cap-stale-2.screenshot.jpg"
    second_expired.write_bytes(b"stale-2")
    os.utime(second_expired, ((t0 - timedelta(seconds=900)).timestamp(),) * 2)

    capturer = MssScreenCapturer(settings=settings, clock=lambda: t0)
    assert capturer.startup_cleaned_count == 1
    assert not second_expired.exists()
    assert fresh_file.exists()
    assert unrelated_file.exists()


def test_persisted_screenshots_enforce_retention_and_ignore_non_screenshot_files(
    tmp_path: Path,
) -> None:
    screenshot_dir = tmp_path / "screenshots"
    screenshot_dir.mkdir(parents=True)
    unrelated_file = screenshot_dir / "keep_me.txt"
    unrelated_file.write_text("do not delete", encoding="utf-8")

    t0 = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)
    t_old = t0 - timedelta(seconds=600)
    old_screenshot = screenshot_dir / "cap-old.screenshot.png"
    old_screenshot.write_bytes(b"old-bytes")
    os.utime(old_screenshot, (t_old.timestamp(), t_old.timestamp()))

    settings = load_settings(
        env_file=None,
        jarvis_screenshot_dir=screenshot_dir,
        jarvis_screenshot_retention_seconds=300,
    )
    fake_session = _FakeMssSession(_default_monitors(), scale=1)
    capturer = MssScreenCapturer(
        settings=settings,
        mss_factory=lambda: fake_session,
        id_factory=lambda: "cap-fresh-01",
        clock=lambda: t0,
    )

    # Expired screenshot already cleaned up on startup
    assert capturer.startup_cleaned_count == 1
    assert not old_screenshot.exists()

    frame = capturer.capture("Notes active window", persist=True)
    assert frame.saved_path == screenshot_dir / "cap-fresh-01.screenshot.png"
    assert frame.saved_path.is_file()
    assert unrelated_file.exists()

    # Advancing clock past retention purges the fresh screenshot on cleanup
    deleted = capturer.cleanup_expired_screenshots(now=t0 + timedelta(seconds=301))
    assert deleted == 1
    assert not frame.saved_path.exists()
    assert unrelated_file.exists()


def test_integration_m3_capture_to_m2_gemini_to_m1_mock_gate_and_executor() -> None:
    settings = load_settings(env_file=None)
    fake_session = _FakeMssSession(_default_monitors(), scale=2)
    capturer = MssScreenCapturer(settings=settings, mss_factory=lambda: fake_session)

    region = CaptureRegion(left=50, top=50, width=320, height=200)
    frame = capturer.capture("Notes editor pane", region=region, max_dimension=320)

    # Fake Gemini SDK client verifying it receives the M3 captured PNG bytes
    captured_calls: list[Any] = []

    class _FakeModels:
        def generate_content(self, *, model: str, contents: Any, config: Any) -> Any:
            captured_calls.append({"model": model, "contents": contents, "config": config})
            return type(
                "_Resp",
                (),
                {
                    "text": json.dumps(
                        {
                            "action_type": "click",
                            "target_app": "Notes",
                            "parameters": {"x": 120, "y": 90},
                            "rationale": "Click inside the captured Notes editor pane.",
                        }
                    ),
                    "usage_metadata": None,
                    "response_id": "resp-m3-int-01",
                },
            )()

    fake_client = type("_Client", (), {"models": _FakeModels()})()
    provider = GeminiModelProvider(settings=settings, client=fake_client)

    request = ProposalRequest(
        task_id="task-m3-int-01",
        task_description="Click the note body inside Notes.",
        step_number=1,
        allowed_apps=("Notes",),
        visual_context=frame.to_visual_context(),
    )

    # 1. Default-deny gate blocks execution
    gate_deny = MockApprovalGate()
    executor = MockDesktopExecutor()
    loop = MockOrchestratorLoop(settings=settings, approval_gate=gate_deny, executor=executor)

    denied_rec = loop.run_provider_step(provider, request)
    assert denied_rec.executed is False
    assert denied_rec.outcome == StepOutcomeStatus.BLOCKED_UNAPPROVED
    assert executor.executed_proposals == []
    assert len(captured_calls) == 1
    assert captured_calls[0]["contents"][1].inline_data.data == frame.image_bytes
    assert captured_calls[0]["contents"][1].inline_data.mime_type == "image/png"

    # 2. Explicit approval executes ONLY on MockDesktopExecutor
    loop.approval_gate = MockApprovalGate(reviewer=lambda p: p.target_app == "Notes")
    approved_req = ProposalRequest(
        task_id="task-m3-int-01",
        task_description="Click the note body inside Notes.",
        step_number=2,
        allowed_apps=("Notes",),
        visual_context=frame.to_visual_context(),
    )
    approved_rec = loop.run_provider_step(provider, approved_req)
    assert approved_rec.executed is True
    assert approved_rec.outcome == StepOutcomeStatus.EXECUTED_MOCK
    assert len(executor.executed_proposals) == 1
    assert executor.executed_proposals[0].action_type == ActionType.CLICK
