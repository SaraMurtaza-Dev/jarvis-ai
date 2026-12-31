"""Read-only macOS screen perception package for JARVIS AI (Milestone 3).

Implements task-scoped screenshot capture via `mss` (`ADR-003`) with Retina/HiDPI
metadata tracking, minimal local retention controls (`ADR-007`), and clean
conversion into provider-neutral `VisualContext` payloads. Contains zero desktop
control or execution capabilities.
"""

from jarvis.perception.capture import (
    CapturedFrame,
    CaptureRegion,
    DisplayMetadata,
    InvalidCaptureRegionError,
    MssScreenCapturer,
    ScreenCapturer,
    ScreenPerceptionError,
    ScreenPermissionError,
    cleanup_expired_screenshots_on_startup,
)

__all__ = [
    "CaptureRegion",
    "CapturedFrame",
    "DisplayMetadata",
    "InvalidCaptureRegionError",
    "MssScreenCapturer",
    "ScreenCapturer",
    "ScreenPerceptionError",
    "ScreenPermissionError",
    "cleanup_expired_screenshots_on_startup",
]
