"""Read-only task-scoped screen perception using `mss` and Pillow (Milestone 3).

Design invariants (Blueprint v2.1 / ADR-003 / ADR-007):
- Explicit user consent is required before any screen capture occurs: both macOS
  Screen Recording OS authorization and explicit user task/session consent.
- Strictly read-only observation: zero mouse, keyboard, or window control.
- Supports task-scoped `CaptureRegion` cropping so screen images sent to Gemini
  are limited to the visual context needed for the active task.
- Captures stay in memory by default (`persist=False`); optional local disk
  writes stay strictly inside the gitignored `jarvis_screenshot_dir` and enforce
  `jarvis_screenshot_retention_seconds` cleanup both on startup and on persist.
- `DisplayMetadata` explicitly separates logical macOS coordinates, native
  captured pixel dimensions (`original_pixel_width`/`original_pixel_height`),
  and final encoded image dimensions (`encoded_pixel_width`/`encoded_pixel_height`)
  after optional `max_dimension` downscaling.
"""

from __future__ import annotations

import io
import os
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import mss
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, field_validator

from jarvis.config import JarvisSettings
from jarvis.model.base import (
    MAX_VISUAL_CONTEXT_BYTES,
    SupportedImageMimeType,
    VisualContext,
)

_MIME_TO_FORMAT: dict[SupportedImageMimeType, tuple[str, str]] = {
    "image/png": ("PNG", "png"),
    "image/jpeg": ("JPEG", "jpg"),
    "image/webp": ("WEBP", "webp"),
}


def _utc_now() -> datetime:
    return datetime.now(UTC)


class ScreenPerceptionError(Exception):
    """Base error for screen perception failures."""


class ScreenPermissionError(ScreenPerceptionError):
    """Raised when macOS Screen Recording permission or display access is denied."""


class InvalidCaptureRegionError(ScreenPerceptionError):
    """Raised when a requested capture region is invalid or outside display bounds."""


class CaptureRegion(BaseModel):
    """Task-scoped bounding box (in logical display coordinates) for screen capture."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    left: int
    top: int
    width: int = Field(gt=0)
    height: int = Field(gt=0)

    def to_mss_dict(self) -> dict[str, int]:
        """Convert to the dictionary format expected by `mss.grab(...)`."""
        return {
            "left": self.left,
            "top": self.top,
            "width": self.width,
            "height": self.height,
        }


class DisplayMetadata(BaseModel):
    """Display geometry separating logical, native captured, and encoded pixel dimensions.

    - `logical_width`, `logical_height`: macOS logical point dimensions of the
      captured monitor or region.
    - `original_pixel_width`, `original_pixel_height`: native pixel dimensions
      returned by `mss` prior to any downscaling.
    - `encoded_pixel_width`, `encoded_pixel_height`: actual pixel dimensions of
      `CapturedFrame.image_bytes` after optional `max_dimension` resizing.
    - `scale_factor`: native Retina/HiDPI scale (`original_pixel_width / logical_width`).
    - `was_resized`: `True` when `encoded_pixel_*` differs from `original_pixel_*`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    monitor_index: int = Field(ge=1)
    logical_width: int = Field(gt=0)
    logical_height: int = Field(gt=0)
    original_pixel_width: int = Field(gt=0)
    original_pixel_height: int = Field(gt=0)
    encoded_pixel_width: int = Field(gt=0)
    encoded_pixel_height: int = Field(gt=0)
    scale_factor: float = Field(gt=0.0)
    was_resized: bool = False


class CapturedFrame(BaseModel):
    """Immutable screen capture payload with metadata and optional persisted path."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    capture_id: str = Field(min_length=1)
    scope_label: str = Field(min_length=1)
    mime_type: SupportedImageMimeType = "image/png"
    image_bytes: bytes = Field(min_length=1, max_length=MAX_VISUAL_CONTEXT_BYTES)
    display: DisplayMetadata
    region: CaptureRegion | None = None
    captured_at: datetime = Field(default_factory=_utc_now)
    saved_path: Path | None = None

    @field_validator("capture_id", "scope_label")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be blank or whitespace-only.")
        return cleaned

    def to_visual_context(self) -> VisualContext:
        """Convert this capture into a provider-neutral `VisualContext` for model proposals."""
        return VisualContext(
            image_bytes=self.image_bytes,
            mime_type=self.mime_type,
            scope_label=self.scope_label,
        )


def cleanup_expired_screenshots_on_startup(
    settings: JarvisSettings,
    *,
    now: datetime | None = None,
) -> int:
    """Purge expired `.screenshot.*` files from `jarvis_screenshot_dir` on application startup."""
    screenshot_dir = settings.jarvis_screenshot_dir
    if not screenshot_dir.exists() or not screenshot_dir.is_dir():
        return 0

    reference_ts = (now or _utc_now()).timestamp()
    retention = settings.jarvis_screenshot_retention_seconds
    deleted = 0

    for entry in screenshot_dir.iterdir():
        if not entry.is_file() or ".screenshot." not in entry.name:
            continue
        age_seconds = reference_ts - entry.stat().st_mtime
        if retention == 0 or age_seconds > retention:
            entry.unlink(missing_ok=True)
            deleted += 1

    return deleted


@runtime_checkable
class ScreenCapturer(Protocol):
    """Provider-neutral read-only screen capture contract."""

    def capture(
        self,
        scope_label: str,
        *,
        monitor_index: int = 1,
        region: CaptureRegion | None = None,
        mime_type: SupportedImageMimeType = "image/png",
        max_dimension: int | None = None,
        persist: bool = False,
    ) -> CapturedFrame:
        """Capture a task-scoped frame (after explicit user consent) and return `CapturedFrame`."""
        ...

    def cleanup_expired_screenshots(self, *, now: datetime | None = None) -> int:
        """Delete local screenshots older than the configured retention period."""
        ...


class MssScreenCapturer:
    """macOS screen capturer backed by `mss` and Pillow with startup and persist retention cleanup.

    Callers must obtain explicit user consent before invoking `capture(...)`.
    On initialization, expired `.screenshot.*` files in `settings.jarvis_screenshot_dir`
    are automatically removed so stale captures do not persist across runs.
    """

    def __init__(
        self,
        settings: JarvisSettings,
        *,
        mss_factory: Callable[[], Any] | None = None,
        id_factory: Callable[[], str] | None = None,
        clock: Callable[[], datetime] = _utc_now,
        cleanup_on_startup: bool = True,
    ) -> None:
        self._settings = settings
        self._mss_factory = mss_factory or mss.mss
        self._id_factory = id_factory or (lambda: f"cap-{uuid.uuid4().hex[:12]}")
        self._clock = clock
        self.startup_cleaned_count = (
            self.cleanup_expired_screenshots() if cleanup_on_startup else 0
        )

    @staticmethod
    def _validate_region_within_monitor(
        region: CaptureRegion,
        monitor: dict[str, int],
    ) -> None:
        mon_left = int(monitor["left"])
        mon_top = int(monitor["top"])
        mon_right = mon_left + int(monitor["width"])
        mon_bottom = mon_top + int(monitor["height"])

        reg_right = region.left + region.width
        reg_bottom = region.top + region.height

        if (
            region.left < mon_left
            or region.top < mon_top
            or reg_right > mon_right
            or reg_bottom > mon_bottom
        ):
            raise InvalidCaptureRegionError(
                f"CaptureRegion ({region.left}, {region.top}, {region.width}x{region.height}) "
                f"exceeds monitor bounds ({mon_left}, {mon_top}, "
                f"{monitor['width']}x{monitor['height']})."
            )

    @staticmethod
    def _encode_image(
        raw_grab: Any,
        *,
        mime_type: SupportedImageMimeType,
        max_dimension: int | None,
    ) -> tuple[bytes, int, int, int, int]:
        size = getattr(raw_grab, "size", None)
        bgra = getattr(raw_grab, "bgra", None)
        if not size or bgra is None:
            raise ScreenPerceptionError("Screen grab object is missing 'size' or 'bgra' bytes.")

        original_width, original_height = int(size[0]), int(size[1])
        if original_width <= 0 or original_height <= 0:
            raise ScreenPerceptionError("Captured image has non-positive dimensions.")

        image = Image.frombytes("RGB", (original_width, original_height), bgra, "raw", "BGRX")

        if max_dimension is not None:
            if max_dimension <= 0:
                raise ValueError("max_dimension must be a positive integer.")
            if max(image.width, image.height) > max_dimension:
                image.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)

        encoded_width, encoded_height = image.size
        pil_format, _ = _MIME_TO_FORMAT[mime_type]
        buffer = io.BytesIO()
        save_kwargs: dict[str, Any] = {}
        if pil_format == "JPEG":
            save_kwargs["quality"] = 85
            save_kwargs["optimize"] = True
        elif pil_format == "WEBP":
            save_kwargs["quality"] = 85
        image.save(buffer, format=pil_format, **save_kwargs)
        encoded = buffer.getvalue()

        if len(encoded) > MAX_VISUAL_CONTEXT_BYTES:
            raise ScreenPerceptionError(
                f"Encoded screenshot ({len(encoded)} bytes) exceeds "
                f"{MAX_VISUAL_CONTEXT_BYTES} byte safety limit."
            )
        return encoded, original_width, original_height, encoded_width, encoded_height

    def _persist_screenshot(
        self,
        *,
        capture_id: str,
        mime_type: SupportedImageMimeType,
        image_bytes: bytes,
        captured_at: datetime,
    ) -> Path:
        screenshot_dir = self._settings.jarvis_screenshot_dir
        screenshot_dir.mkdir(parents=True, exist_ok=True)
        _, ext = _MIME_TO_FORMAT[mime_type]
        target_path = screenshot_dir / f"{capture_id}.screenshot.{ext}"
        target_path.write_bytes(image_bytes)
        ts = captured_at.timestamp()
        os.utime(target_path, (ts, ts))
        self.cleanup_expired_screenshots(now=captured_at)
        return target_path

    def cleanup_expired_screenshots(self, *, now: datetime | None = None) -> int:
        """Remove `.screenshot.*` files inside `jarvis_screenshot_dir` older than retention."""
        return cleanup_expired_screenshots_on_startup(
            self._settings,
            now=now or self._clock(),
        )

    def capture(
        self,
        scope_label: str,
        *,
        monitor_index: int = 1,
        region: CaptureRegion | None = None,
        mime_type: SupportedImageMimeType = "image/png",
        max_dimension: int | None = None,
        persist: bool = False,
    ) -> CapturedFrame:
        """Capture a task-scoped macOS display or region via `mss` (requires explicit user consent)."""
        cleaned_scope = scope_label.strip()
        if not cleaned_scope:
            raise ValueError("scope_label must not be blank.")
        if monitor_index < 1:
            raise ValueError("monitor_index must be >= 1 (0 is the combined virtual desktop).")
        if mime_type not in _MIME_TO_FORMAT:
            raise ValueError(f"Unsupported mime_type '{mime_type}'.")

        try:
            with self._mss_factory() as sct:
                monitors = getattr(sct, "monitors", None)
                if not monitors or monitor_index >= len(monitors):
                    raise ScreenPerceptionError(
                        f"Requested monitor_index={monitor_index} is unavailable "
                        f"(found {max(len(monitors) - 1, 0) if monitors else 0} physical monitor(s))."
                    )

                monitor = monitors[monitor_index]
                if region is not None:
                    self._validate_region_within_monitor(region, monitor)
                    grab_target = region.to_mss_dict()
                    logical_width = region.width
                    logical_height = region.height
                else:
                    grab_target = monitor
                    logical_width = int(monitor["width"])
                    logical_height = int(monitor["height"])

                raw_grab = sct.grab(grab_target)
        except (InvalidCaptureRegionError, ScreenPerceptionError, ValueError):
            raise
        except PermissionError as exc:
            raise ScreenPermissionError(
                "macOS Screen Recording permission is required for screen capture."
            ) from exc
        except Exception as exc:
            msg = str(exc)
            if any(
                token in msg.lower()
                for token in ("permission", "cgdisplay", "screen recording", "not permitted")
            ):
                raise ScreenPermissionError(
                    f"Screen capture blocked by macOS permissions: {msg}"
                ) from exc
            raise ScreenPerceptionError(f"Screen capture failed: {msg}") from exc

        (
            encoded_bytes,
            original_pixel_width,
            original_pixel_height,
            encoded_pixel_width,
            encoded_pixel_height,
        ) = self._encode_image(
            raw_grab,
            mime_type=mime_type,
            max_dimension=max_dimension,
        )
        scale_factor = round(original_pixel_width / logical_width, 2)
        was_resized = (
            encoded_pixel_width != original_pixel_width
            or encoded_pixel_height != original_pixel_height
        )
        display = DisplayMetadata(
            monitor_index=monitor_index,
            logical_width=logical_width,
            logical_height=logical_height,
            original_pixel_width=original_pixel_width,
            original_pixel_height=original_pixel_height,
            encoded_pixel_width=encoded_pixel_width,
            encoded_pixel_height=encoded_pixel_height,
            scale_factor=scale_factor,
            was_resized=was_resized,
        )

        capture_id = self._id_factory()
        captured_at = self._clock()
        saved_path: Path | None = None
        if persist:
            saved_path = self._persist_screenshot(
                capture_id=capture_id,
                mime_type=mime_type,
                image_bytes=encoded_bytes,
                captured_at=captured_at,
            )

        return CapturedFrame(
            capture_id=capture_id,
            scope_label=cleaned_scope,
            mime_type=mime_type,
            image_bytes=encoded_bytes,
            display=display,
            region=region,
            captured_at=captured_at,
            saved_path=saved_path,
        )
