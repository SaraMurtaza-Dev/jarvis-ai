"""Concrete read-only native macOS target-state verifier (Milestone 5 Phase 5B).

Apple Silicon (ARM64) native implementation with zero additional Python dependencies:
- Queries macOS frontmost application and on-screen CoreGraphics window list via
  `/usr/bin/osascript -l JavaScript` (`AppKit.NSWorkspace` + `CoreGraphics`) with
  `shell=False` and strict subprocess timeouts.
- Never assumes the topmost CoreGraphics window is the focused window: rejects
  ambiguous multi-window configurations (multiple visible standard windows for the
  frontmost app without explicit single focused-window confirmation) and rejects
  occluding overlays, modal sheets, or foreign-PID dialogs.
- Uses bracketed metadata capture (Pre-Capture Query #1 -> In-Memory Scoped Capture
  -> Post-Capture Query #2) as a **consistency check, not an atomic guarantee**.
  Residual TOCTOU/ABA race conditions remain possible if transient state flickers
  between queries; therefore real `click`/`type_text` stay hard-disabled in M5 and
  any discrepancy fails closed.
- Validates multi-display and Retina scaling coordinates strictly: rejects windows
  spanning multiple displays, extending off-screen, or producing mismatched pixel
  dimensions relative to display scale factor.
- Never treats missing `kCGWindowName` as definitive proof of permission denial;
  reports the factual verification failure accurately and fails closed.
- Keeps captured screenshots strictly in memory (`persist=False`); never writes
  images to disk and never uploads them to Gemini or any external service.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from jarvis.executor.base import AppIdentity, TargetVerificationError
from jarvis.perception.capture import CaptureRegion
from jarvis.safety.consent import ConsentedScreenCapturer, ConsentError
from jarvis.schemas import TargetStateSnapshot

DEFAULT_PROBE_TIMEOUT_SECONDS = 2.0

# Native ARM64 JXA script bridging built-in AppKit + CoreGraphics frameworks.
_MACOS_WINDOW_PROBE_JXA = r"""
ObjC.import('AppKit');
ObjC.import('CoreGraphics');

function run() {
  var ws = $.NSWorkspace.sharedWorkspace;
  var app = ws.frontmostApplication;
  if (!app || app.isNil()) {
    return JSON.stringify({ error: "No frontmost application reported by NSWorkspace." });
  }
  var appName = ObjC.unwrap(app.localizedName) || "";
  var bundleId = ObjC.unwrap(app.bundleIdentifier) || "";
  var pid = Number(app.processIdentifier);

  var opts = $.kCGWindowListOptionOnScreenOnly | $.kCGWindowListExcludeDesktopElements;
  var cfList = $.CGWindowListCopyWindowInfo(opts, $.kCGNullWindowID);
  if (!cfList || cfList.isNil()) {
    return JSON.stringify({ error: "CGWindowListCopyWindowInfo returned null." });
  }
  var arr = ObjC.deepUnwrap(cfList);
  var windows = [];
  for (var i = 0; i < arr.length; i++) {
    var w = arr[i] || {};
    var b = w.kCGWindowBounds || {};
    windows.push({
      window_id: w.kCGWindowNumber != null ? String(w.kCGWindowNumber) : "",
      owner_pid: w.kCGWindowOwnerPID != null ? Number(w.kCGWindowOwnerPID) : -1,
      owner_name: w.kCGWindowOwnerName != null ? String(w.kCGWindowOwnerName) : "",
      window_title: w.kCGWindowName != null ? String(w.kCGWindowName) : "",
      layer: w.kCGWindowLayer != null ? Number(w.kCGWindowLayer) : 0,
      alpha: w.kCGWindowAlpha != null ? Number(w.kCGWindowAlpha) : 1.0,
      bounds: {
        left: b.X != null ? Math.round(Number(b.X)) : 0,
        top: b.Y != null ? Math.round(Number(b.Y)) : 0,
        width: b.Width != null ? Math.round(Number(b.Width)) : 0,
        height: b.Height != null ? Math.round(Number(b.Height)) : 0
      }
    });
  }

  var screens = [];
  var nsScreens = $.NSScreen.screens;
  var count = nsScreens.count;
  var primaryHeight = count > 0 ? Number(nsScreens.objectAtIndex(0).frame.size.height) : 0;
  for (var s = 0; s < count; s++) {
    var sc = nsScreens.objectAtIndex(s);
    var frame = sc.frame;
    var scale = Number(sc.backingScaleFactor || 1.0);
    // Convert AppKit bottom-left origin to CoreGraphics top-left origin.
    var cgTop = primaryHeight - (Number(frame.origin.y) + Number(frame.size.height));
    screens.push({
      monitor_index: s + 1,
      left: Math.round(Number(frame.origin.x)),
      top: Math.round(cgTop),
      width: Math.round(Number(frame.size.width)),
      height: Math.round(Number(frame.size.height)),
      scale_factor: scale
    });
  }

  return JSON.stringify({
    frontmost_app: {
      app_name: appName,
      bundle_id: bundleId,
      pid: pid
    },
    focused_window_id: null,
    windows: windows,
    displays: screens
  });
}
"""


def _utc_now() -> datetime:
    return datetime.now(UTC)


class DisplayBounds(BaseModel):
    """Logical display geometry and native Retina scale factor for a macOS monitor."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    monitor_index: int = Field(ge=1)
    left: int
    top: int
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    scale_factor: float = Field(ge=1.0)


class WindowEntry(BaseModel):
    """One on-screen CoreGraphics window entry in front-to-back z-order."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    window_id: str = ""
    owner_pid: int
    owner_name: str = ""
    window_title: str = ""
    layer: int = 0
    alpha: float = 1.0
    bounds: dict[str, int]


class _FrontmostAppRaw(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    app_name: str
    bundle_id: str
    pid: int


class WindowProbePayload(BaseModel):
    """Structured JSON payload returned by the read-only macOS JXA window probe."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    frontmost_app: _FrontmostAppRaw
    focused_window_id: str | None = None
    windows: tuple[WindowEntry, ...] = ()
    displays: tuple[DisplayBounds, ...] = ()


def _default_jxa_probe_runner(timeout_seconds: float) -> str:
    """Execute the read-only JXA probe with `shell=False` and strict timeout."""
    completed = subprocess.run(
        ["/usr/bin/osascript", "-l", "JavaScript", "-e", _MACOS_WINDOW_PROBE_JXA],
        check=True,
        shell=False,
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
    )
    return completed.stdout


def _rects_overlap(a: dict[str, int], b: dict[str, int]) -> bool:
    a_left, a_top = a["left"], a["top"]
    a_right, a_bottom = a_left + a["width"], a_top + a["height"]
    b_left, b_top = b["left"], b["top"]
    b_right, b_bottom = b_left + b["width"], b_top + b["height"]
    return a_left < b_right and a_right > b_left and a_top < b_bottom and a_bottom > b_top


def _rect_within_display(rect: dict[str, int], display: DisplayBounds) -> bool:
    r_left, r_top = rect["left"], rect["top"]
    r_right, r_bottom = r_left + rect["width"], r_top + rect["height"]
    d_left, d_top = display.left, display.top
    d_right, d_bottom = d_left + display.width, d_top + display.height
    return r_left >= d_left and r_top >= d_top and r_right <= d_right and r_bottom <= d_bottom


def _rect_intersects_display(rect: dict[str, int], display: DisplayBounds) -> bool:
    return _rects_overlap(
        rect,
        {
            "left": display.left,
            "top": display.top,
            "width": display.width,
            "height": display.height,
        },
    )


class _ResolvedWindow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    identity: AppIdentity
    region: CaptureRegion
    display: DisplayBounds


class MacOSTargetStateVerifier:
    """Read-only native macOS `TargetStateVerifier` (Milestone 5 Phase 5B).

    - Enforces unambiguous window identity (rejects multi-window ambiguity without
      explicit focus confirmation, rejects occluding overlays/dialogs/sheets).
    - Enforces single-display bounded capture coordinates and Retina pixel-scale
      consistency on Apple Silicon.
    - Performs bracketed metadata capture as a consistency check (not an atomic
      guarantee) with strictly in-memory screenshots (`persist=False`).
    """

    def __init__(
        self,
        *,
        task_id: str,
        consented_capturer: ConsentedScreenCapturer,
        probe_runner: Callable[[float], str] | None = None,
        probe_timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        cleaned_task = task_id.strip()
        if not cleaned_task:
            raise ValueError("task_id must not be blank.")
        if probe_timeout_seconds <= 0:
            raise ValueError("probe_timeout_seconds must be > 0.")

        self._task_id = cleaned_task
        self._capturer = consented_capturer
        self._probe_runner = probe_runner or _default_jxa_probe_runner
        self._probe_timeout_seconds = float(probe_timeout_seconds)
        self._clock = clock

    def _run_probe(self) -> WindowProbePayload:
        try:
            raw_output = self._probe_runner(self._probe_timeout_seconds)
        except subprocess.TimeoutExpired as exc:
            raise TargetVerificationError(
                f"macOS window probe timed out after {self._probe_timeout_seconds:.1f}s."
            ) from exc
        except subprocess.CalledProcessError as exc:
            stderr = (exc.stderr or "").strip()
            raise TargetVerificationError(
                f"macOS window probe exited with code {exc.returncode}: {stderr or 'no stderr'}."
            ) from exc
        except Exception as exc:  # noqa: BLE001 - fail closed on any OS probe failure
            raise TargetVerificationError(
                f"macOS window probe failed ({type(exc).__name__}: {exc})."
            ) from exc

        if not isinstance(raw_output, str) or not raw_output.strip():
            raise TargetVerificationError("macOS window probe returned empty output.")

        try:
            parsed: Any = json.loads(raw_output)
        except json.JSONDecodeError as exc:
            raise TargetVerificationError(
                f"macOS window probe returned invalid JSON: {exc.msg}."
            ) from exc

        if isinstance(parsed, dict) and parsed.get("error"):
            raise TargetVerificationError(f"macOS window probe error: {parsed['error']}")

        try:
            return WindowProbePayload.model_validate(parsed)
        except ValidationError as exc:
            raise TargetVerificationError(
                f"macOS window probe payload failed schema validation: {exc}."
            ) from exc

    @staticmethod
    def _resolve_unambiguous_window(payload: WindowProbePayload) -> _ResolvedWindow:
        app = payload.frontmost_app
        app_name = app.app_name.strip()
        bundle_id = app.bundle_id.strip()
        pid = app.pid
        if not app_name or not bundle_id or pid <= 0:
            raise TargetVerificationError(
                "Frontmost application identity is incomplete (app_name, bundle_id, or pid missing)."
            )

        if not payload.displays:
            raise TargetVerificationError(
                "No physical display geometry reported; cannot validate capture coordinates."
            )

        # Standard visible windows belonging to the frontmost app (layer == 0, visible bounds).
        app_standard_windows: list[tuple[int, WindowEntry]] = []
        for idx, win in enumerate(payload.windows):
            w_bounds = win.bounds
            if (
                win.owner_pid == pid
                and win.layer == 0
                and win.alpha > 0.0
                and w_bounds.get("width", 0) > 0
                and w_bounds.get("height", 0) > 0
            ):
                app_standard_windows.append((idx, win))

        if not app_standard_windows:
            raise TargetVerificationError(
                f"No visible standard window found for frontmost application '{app_name}' (pid={pid})."
            )

        # Do NOT assume the topmost CoreGraphics window is the focused window when multiple
        # standard windows exist for the same app, unless explicit focused_window_id disambiguates.
        selected_idx: int
        selected_win: WindowEntry
        if len(app_standard_windows) == 1:
            selected_idx, selected_win = app_standard_windows[0]
            if (
                payload.focused_window_id is not None
                and payload.focused_window_id.strip()
                and selected_win.window_id.strip() != payload.focused_window_id.strip()
            ):
                raise TargetVerificationError(
                    "Ambiguous window identity: focused_window_id does not match the visible "
                    f"window for '{app_name}'."
                )
        else:
            focused_id = (payload.focused_window_id or "").strip()
            if not focused_id:
                raise TargetVerificationError(
                    f"Ambiguous window identity: {len(app_standard_windows)} visible standard "
                    f"windows belong to '{app_name}' (pid={pid}) without unambiguous focus "
                    "confirmation."
                )
            matches = [
                (idx, w) for idx, w in app_standard_windows if w.window_id.strip() == focused_id
            ]
            if len(matches) != 1:
                raise TargetVerificationError(
                    f"Ambiguous window identity: focused_window_id '{focused_id}' did not match "
                    f"a single visible window for '{app_name}'."
                )
            selected_idx, selected_win = matches[0]

        win_id = selected_win.window_id.strip()
        win_title = selected_win.window_title.strip()
        if not win_id:
            raise TargetVerificationError(
                f"Target window for '{app_name}' has no stable CoreGraphics window_id."
            )
        if not win_title:
            # Do NOT claim permission denial definitively: report the factual verification failure.
            raise TargetVerificationError(
                f"Window title (kCGWindowName) for '{app_name}' (window_id={win_id}) is missing "
                "or empty; target identity cannot be reliably established (this may reflect an "
                "untitled window or restricted macOS Screen Recording visibility)."
            )

        # Reject occluding overlays, modal sheets, or foreign-PID dialogs above the target window.
        target_bounds = selected_win.bounds
        for higher_idx in range(selected_idx):
            above = payload.windows[higher_idx]
            a_bounds = above.bounds
            if (
                above.alpha <= 0.0
                or a_bounds.get("width", 0) <= 0
                or a_bounds.get("height", 0) <= 0
                or above.layer < 0
            ):
                continue
            if not _rects_overlap(a_bounds, target_bounds):
                continue
            if above.owner_pid != pid:
                raise TargetVerificationError(
                    f"Occluding foreign-PID window or system dialog detected above '{app_name}' "
                    f"(overlay_pid={above.owner_pid}, owner='{above.owner_name}', "
                    f"layer={above.layer})."
                )
            if above.layer > 0:
                raise TargetVerificationError(
                    f"Occluding modal sheet or floating overlay detected above '{app_name}' "
                    f"(window_id={above.window_id}, layer={above.layer})."
                )
            raise TargetVerificationError(
                f"Target window '{win_id}' of '{app_name}' is partially occluded by another "
                f"window (window_id={above.window_id}) above it in z-order."
            )

        # Validate single-display bounded coordinates (reject spanning or off-screen windows).
        intersecting = [d for d in payload.displays if _rect_intersects_display(target_bounds, d)]
        containing = [d for d in payload.displays if _rect_within_display(target_bounds, d)]
        if len(intersecting) > 1:
            raise TargetVerificationError(
                f"Target window '{win_id}' spans {len(intersecting)} displays; "
                "multi-display spanning windows are unsupported."
            )
        if len(containing) != 1:
            raise TargetVerificationError(
                f"Target window '{win_id}' bounds ({target_bounds}) do not lie cleanly within a "
                "single physical display."
            )

        matched_display = containing[0]
        try:
            region = CaptureRegion(
                left=target_bounds["left"],
                top=target_bounds["top"],
                width=target_bounds["width"],
                height=target_bounds["height"],
            )
            identity = AppIdentity(
                app_name=app_name,
                bundle_id=bundle_id,
                pid=pid,
                window_id=win_id,
                window_title=win_title,
            )
        except ValidationError as exc:
            raise TargetVerificationError(
                f"Resolved window identity/region failed validation: {exc}."
            ) from exc

        return _ResolvedWindow(identity=identity, region=region, display=matched_display)

    def observe_frontmost_app(self) -> AppIdentity:
        """Observe unambiguous live frontmost application and window identity (read-only)."""
        payload = self._run_probe()
        resolved = self._resolve_unambiguous_window(payload)
        return resolved.identity

    def observe_target_state(self) -> TargetStateSnapshot:
        """Perform bracketed metadata-capture consistency check and return `TargetStateSnapshot`.

        NOTE: Bracketed metadata capture (Query #1 -> In-Memory Capture -> Query #2)
        is a consistency check, NOT an atomic OS guarantee. Screenshots remain
        strictly in memory (`persist=False`) and are never persisted or uploaded.
        """
        # Query #1 (pre-capture metadata & ambiguity/overlay check)
        pre = self._resolve_unambiguous_window(self._run_probe())

        # Scoped in-memory capture strictly within the matched physical display
        try:
            frame = self._capturer.capture(
                self._task_id,
                f"target-verify:{pre.identity.app_name}:{pre.identity.window_id}",
                monitor_index=pre.display.monitor_index,
                region=pre.region,
                mime_type="image/png",
                max_dimension=None,
                persist=False,
            )
        except ConsentError:
            raise
        except Exception as exc:  # noqa: BLE001 - fail closed on capture failure
            raise TargetVerificationError(
                f"In-memory screen capture failed during target verification "
                f"({type(exc).__name__}: {exc})."
            ) from exc

        # Enforce strict in-memory invariant: never persisted to disk
        if frame.saved_path is not None:
            raise TargetVerificationError(
                "Safety invariant violated: target verification screenshot was persisted to disk."
            )

        # Verify Retina / display scaling consistency on Apple Silicon
        expected_px_w = round(pre.region.width * pre.display.scale_factor)
        expected_px_h = round(pre.region.height * pre.display.scale_factor)
        if (
            frame.display.monitor_index != pre.display.monitor_index
            or frame.display.logical_width != pre.region.width
            or frame.display.logical_height != pre.region.height
            or frame.display.was_resized
            or abs(frame.display.original_pixel_width - expected_px_w) > 1
            or abs(frame.display.original_pixel_height - expected_px_h) > 1
        ):
            raise TargetVerificationError(
                "Captured pixel geometry does not match expected macOS display scaling "
                f"(expected {expected_px_w}x{expected_px_h} at {pre.display.scale_factor}x, "
                f"got {frame.display.original_pixel_width}x{frame.display.original_pixel_height})."
            )

        # Query #2 (post-capture consistency check)
        post = self._resolve_unambiguous_window(self._run_probe())
        if post.identity != pre.identity or post.region != pre.region or post.display != pre.display:
            raise TargetVerificationError(
                "Window metadata or bounds changed during bracketed screen capture consistency "
                "check; discarding capture and failing closed."
            )

        screen_hash = hashlib.sha256(frame.image_bytes).hexdigest()
        return TargetStateSnapshot(
            app_name=post.identity.app_name,
            bundle_id=post.identity.bundle_id,
            pid=post.identity.pid,
            window_id=post.identity.window_id,
            window_title=post.identity.window_title,
            screen_state_hash=screen_hash,
            captured_at=self._clock(),
        )
