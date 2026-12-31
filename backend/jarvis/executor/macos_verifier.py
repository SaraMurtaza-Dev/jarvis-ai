"""Concrete read-only native macOS target-state verifier (Milestone 5 Phase 5B).

Apple Silicon (ARM64) native implementation with zero additional Python dependencies:
- Queries macOS frontmost application, on-screen CoreGraphics window list, and
  `NSScreen` `frame` + `visibleFrame` geometry via `/usr/bin/osascript -l JavaScript`
  (`AppKit.NSWorkspace` + `CoreGraphics`) with `shell=False` and strict timeouts.
- Never assumes the topmost CoreGraphics window is the focused window: rejects
  ambiguous multi-window configurations (multiple visible standard windows for the
  frontmost app without explicit single focused-window confirmation) and rejects
  occluding overlays, modal sheets, or foreign-PID dialogs.
- Uses conservative `NSScreen.visibleFrame` containment and strict `com.apple.dock`
  bundle + system executable path verification rather than a blanket Dock exemption.
- Uses bracketed metadata capture (Pre-Capture Query #1 -> In-Memory Scoped Capture
  -> Post-Capture Query #2) as a **consistency check, not an atomic guarantee**.
  Residual TOCTOU/ABA race conditions remain possible if transient state flickers
  between queries; therefore real `click`/`type_text` stay hard-disabled in M5 and
  any discrepancy fails closed.
- Validates multi-display and Retina scaling coordinates strictly: rejects windows
  spanning multiple displays, extending off-screen or outside `visible_frame`, or
  producing mismatched pixel dimensions relative to display scale factor.
- Never treats missing `kCGWindowName` as definitive proof of permission denial;
  reports the factual verification failure accurately and fails closed.
- Keeps captured screenshots strictly in memory (`persist=False`); never writes
  images to disk and never uploads them to Gemini or any external service.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError

from jarvis.executor.base import AppIdentity, TargetVerificationError
from jarvis.perception.capture import CaptureRegion
from jarvis.safety.consent import ConsentedScreenCapturer, ConsentError
from jarvis.schemas import TargetStateSnapshot

DEFAULT_PROBE_TIMEOUT_SECONDS = 2.0
MACOS_DOCK_BUNDLE_ID = "com.apple.dock"
MACOS_DOCK_EXECUTABLE_PATH = "/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock"
MACOS_DOCK_WINDOW_LAYER = 20

# Native ARM64 JXA script bridging built-in AppKit + CoreGraphics frameworks.
_MACOS_WINDOW_PROBE_JXA = r"""
ObjC.import('AppKit');
ObjC.import('CoreGraphics');

function run() {
  var ws = $.NSWorkspace.sharedWorkspace;
  var app = ws.frontmostApplication;
  if (!app) {
    return JSON.stringify({ error: "No frontmost application reported by NSWorkspace." });
  }
  var appName = ObjC.unwrap(app.localizedName) || "";
  var bundleId = ObjC.unwrap(app.bundleIdentifier) || "";
  var pid = Number(app.processIdentifier);

  var opts = $.kCGWindowListOptionOnScreenOnly | $.kCGWindowListExcludeDesktopElements;
  var cfList = $.CGWindowListCopyWindowInfo(opts, $.kCGNullWindowID);
  if (!cfList) {
    return JSON.stringify({ error: "CGWindowListCopyWindowInfo returned null." });
  }
  var arr = ObjC.deepUnwrap(ObjC.castRefToObject(cfList));
  if (!Array.isArray(arr)) {
    return JSON.stringify({ error: "CGWindowListCopyWindowInfo did not return an array." });
  }

  var pidMetaCache = {};
  function getPidMeta(ownerPid) {
    var key = String(ownerPid);
    if (pidMetaCache[key] !== undefined) {
      return pidMetaCache[key];
    }
    var meta = { bundle_id: "", executable_path: "" };
    if (ownerPid > 0) {
      var running = $.NSRunningApplication.runningApplicationWithProcessIdentifier(ownerPid);
      if (running) {
        meta.bundle_id = ObjC.unwrap(running.bundleIdentifier) || "";
        var execUrl = running.executableURL;
        if (execUrl) {
          meta.executable_path = ObjC.unwrap(execUrl.path) || "";
        }
      }
    }
    pidMetaCache[key] = meta;
    return meta;
  }

  var windows = [];
  for (var i = 0; i < arr.length; i++) {
    var w = arr[i] || {};
    var b = w.kCGWindowBounds || {};
    var ownerPid = w.kCGWindowOwnerPID != null ? Number(w.kCGWindowOwnerPID) : -1;
    var layer = w.kCGWindowLayer != null ? Number(w.kCGWindowLayer) : 0;
    var ownerMeta = layer > 0 ? getPidMeta(ownerPid) : { bundle_id: "", executable_path: "" };
    windows.push({
      window_id: w.kCGWindowNumber != null ? String(w.kCGWindowNumber) : "",
      owner_pid: ownerPid,
      owner_name: w.kCGWindowOwnerName != null ? String(w.kCGWindowOwnerName) : "",
      owner_bundle_id: ownerMeta.bundle_id,
      owner_executable_path: ownerMeta.executable_path,
      window_title: w.kCGWindowName != null ? String(w.kCGWindowName) : "",
      layer: layer,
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
    var vFrame = sc.visibleFrame;
    var scale = Number(sc.backingScaleFactor || 1.0);
    // Convert AppKit bottom-left origin to CoreGraphics top-left origin consistently
    // for both full frame and visibleFrame across single and multiple displays.
    var cgTop = primaryHeight - (Number(frame.origin.y) + Number(frame.size.height));
    var vCgTop = primaryHeight - (Number(vFrame.origin.y) + Number(vFrame.size.height));
    screens.push({
      monitor_index: s + 1,
      left: Math.round(Number(frame.origin.x)),
      top: Math.round(cgTop),
      width: Math.round(Number(frame.size.width)),
      height: Math.round(Number(frame.size.height)),
      scale_factor: scale,
      visible_frame: {
        left: Math.round(Number(vFrame.origin.x)),
        top: Math.round(vCgTop),
        width: Math.round(Number(vFrame.size.width)),
        height: Math.round(Number(vFrame.size.height))
      }
    });
  }

  function readBoolPref(defaults, key) {
    if (!defaults) {
      return { value: null, source: "unreadable" };
    }
    var raw = defaults.objectForKey(key);
    var val = raw ? ObjC.unwrap(raw) : undefined;
    if (val === undefined || val === null) {
      return { value: null, source: "unset" };
    }
    if (typeof val === "boolean") {
      return { value: val, source: "explicit" };
    }
    if (val === 0 || val === 1) {
      return { value: Boolean(val), source: "explicit" };
    }
    return { value: null, source: "invalid" };
  }

  function readOrientationPref(defaults) {
    if (!defaults) {
      return { value: null, source: "unreadable" };
    }
    var raw = defaults.objectForKey("orientation");
    var val = raw ? ObjC.unwrap(raw) : undefined;
    if (val === undefined || val === null) {
      return { value: null, source: "unset" };
    }
    if (typeof val !== "string") {
      return { value: null, source: "invalid" };
    }
    var norm = val.toLowerCase();
    if (norm === "bottom" || norm === "left" || norm === "right") {
      return { value: norm, source: "explicit" };
    }
    return { value: null, source: "invalid" };
  }

  var dockDefaults = $.NSUserDefaults.alloc.initWithSuiteName("com.apple.dock");
  var autohideInfo = readBoolPref(dockDefaults, "autohide");
  var magInfo = readBoolPref(dockDefaults, "magnification");
  var orientInfo = readOrientationPref(dockDefaults);
  var dockState = {
    autohide: autohideInfo.value,
    autohide_source: autohideInfo.source,
    magnification: magInfo.value,
    magnification_source: magInfo.source,
    orientation: orientInfo.value,
    orientation_source: orientInfo.source
  };

  return JSON.stringify({
    frontmost_app: {
      app_name: appName,
      bundle_id: bundleId,
      pid: pid
    },
    focused_window_id: null,
    dock_state: dockState,
    windows: windows,
    displays: screens
  });
}
"""


def _utc_now() -> datetime:
    return datetime.now(UTC)


class VisibleFrame(BaseModel):
    """Non-Dock, non-Menu-Bar visible area of a macOS display in CoreGraphics coordinates."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    left: int
    top: int
    width: int = Field(gt=0)
    height: int = Field(gt=0)


class DisplayBounds(BaseModel):
    """Logical display geometry, visible frame, and Retina scale factor for a macOS monitor."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    monitor_index: int = Field(ge=1)
    left: int
    top: int
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    scale_factor: float = Field(ge=1.0)
    visible_frame: VisibleFrame | None = None


class WindowEntry(BaseModel):
    """One on-screen CoreGraphics window entry in front-to-back z-order."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    window_id: str = ""
    owner_pid: int
    owner_name: str = ""
    owner_bundle_id: str = ""
    owner_executable_path: str = ""
    window_title: str = ""
    layer: int = 0
    alpha: float = 1.0
    bounds: dict[str, int]


class _FrontmostAppRaw(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    app_name: str
    bundle_id: str
    pid: int


DockOrientation = Literal["bottom", "left", "right"]
DockOrientationSource = Literal["explicit", "unset", "invalid", "unreadable"]


class DockState(BaseModel):
    """macOS Dock preference state distinguishing confirmed False/unset from invalid/unreadable."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    autohide: StrictBool | None = None
    autohide_source: DockOrientationSource | None = None
    magnification: StrictBool | None = None
    magnification_source: DockOrientationSource | None = None
    orientation: DockOrientation | None = None
    orientation_source: DockOrientationSource | None = None


class WindowProbePayload(BaseModel):
    """Structured JSON payload returned by the read-only macOS JXA window probe."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    frontmost_app: _FrontmostAppRaw
    focused_window_id: str | None = None
    dock_state: DockState | None = None
    windows: tuple[WindowEntry, ...] = ()
    displays: tuple[DisplayBounds, ...] = ()


def _default_macos_screen_capture_preflight() -> bool:
    """Read-only macOS CoreGraphics Screen Recording preflight check (never prompts)."""
    cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    preflight = cg.CGPreflightScreenCaptureAccess
    preflight.argtypes = []
    preflight.restype = ctypes.c_bool
    return bool(preflight())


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


def _rect_within_box(
    rect: dict[str, int],
    *,
    left: int,
    top: int,
    width: int,
    height: int,
) -> bool:
    r_left, r_top = rect["left"], rect["top"]
    r_right, r_bottom = r_left + rect["width"], r_top + rect["height"]
    return (
        r_left >= left
        and r_top >= top
        and r_right <= left + width
        and r_bottom <= top + height
    )


def _rect_within_display(rect: dict[str, int], display: DisplayBounds) -> bool:
    return _rect_within_box(
        rect,
        left=display.left,
        top=display.top,
        width=display.width,
        height=display.height,
    )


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


def _has_reserved_dock_inset(
    display: DisplayBounds,
    dock_state: DockState,
) -> bool:
    """Verify a non-menu-bar Dock inset matches the confirmed Dock orientation.

    - Never infers orientation from display geometry alone.
    - A top inset alone (Menu Bar) NEVER satisfies this check.
    - `orientation_source == "explicit"` requires `orientation` in ('bottom', 'left', 'right')
      and a strictly positive inset on that exact edge (with zero inset on the other two).
    - `orientation_source == "unset"` (confirmed absent from readable `com.apple.dock`
      defaults) resolves ONLY to macOS's documented default of `'bottom'` and requires
      `bottom_inset > 0` with `left_inset == 0` and `right_inset == 0`.
    - Any missing (`None`), `"invalid"`, or `"unreadable"` orientation source fails closed.
    """
    vf = display.visible_frame
    if vf is None:
        return False

    bottom_inset = (display.top + display.height) - (vf.top + vf.height)
    left_inset = vf.left - display.left
    right_inset = (display.left + display.width) - (vf.left + vf.width)

    if dock_state.orientation_source == "explicit":
        effective_orientation = dock_state.orientation
    elif dock_state.orientation_source == "unset" and dock_state.orientation is None:
        effective_orientation = "bottom"
    else:
        return False

    if effective_orientation == "bottom":
        return bottom_inset > 0 and left_inset == 0 and right_inset == 0
    if effective_orientation == "left":
        return left_inset > 0 and bottom_inset == 0 and right_inset == 0
    if effective_orientation == "right":
        return right_inset > 0 and bottom_inset == 0 and left_inset == 0
    return False


def _is_confirmed_false_or_unset_default(
    value: bool | None,
    source: DockOrientationSource | None,
) -> bool:
    """Return True only when a Dock boolean pref is explicitly False or confirmed unset default."""
    if source == "explicit":
        return value is False
    if source == "unset":
        return value is None
    return False


def _is_verified_dock_backing_canvas(
    window: WindowEntry,
    display: DisplayBounds,
    dock_layer_above_zero_count: int,
    dock_state: DockState | None,
) -> bool:
    """Return True strictly for the authentic, sole, statically pinned macOS Dock layer=20 canvas.

    This is NOT a blanket Dock exemption:
    - Requires `autohide` and `magnification` to be explicitly `False` or confirmed `"unset"`
      (macOS documented default `false`) on a readable `com.apple.dock` suite; any `True`,
      `"invalid"`, `"unreadable"`, or missing provenance fails closed.
    - Requires a non-menu-bar Dock inset on the bottom, left, or right edge matching
      confirmed `orientation` (or `"bottom"` ONLY when `orientation_source == "unset"`).
    - Requires exact `com.apple.dock` bundle ID AND `/System/Library/CoreServices/Dock.app/...`
      executable path (prevents process-name spoofing).
    - Requires `window_title == "Dock"` and `layer == 20`.
    - Requires bounds to match the display's full `frame` exactly.
    - Requires NO additional `com.apple.dock` windows above layer 0 (rejecting Mission Control,
      Launchpad, or Dock popovers/stacks).
    - Must ONLY be relied upon after the target window is verified strictly inside
      `display.visible_frame`.
    """
    if dock_state is None:
        return False
    if not _is_confirmed_false_or_unset_default(dock_state.autohide, dock_state.autohide_source):
        return False
    if not _is_confirmed_false_or_unset_default(
        dock_state.magnification, dock_state.magnification_source
    ):
        return False
    if not _has_reserved_dock_inset(display, dock_state):
        return False

    return (
        dock_layer_above_zero_count == 1
        and window.owner_bundle_id.strip().lower() == MACOS_DOCK_BUNDLE_ID
        and window.owner_executable_path.strip() == MACOS_DOCK_EXECUTABLE_PATH
        and window.window_title.strip() == "Dock"
        and window.layer == MACOS_DOCK_WINDOW_LAYER
        and window.bounds.get("left") == display.left
        and window.bounds.get("top") == display.top
        and window.bounds.get("width") == display.width
        and window.bounds.get("height") == display.height
    )


class _ResolvedWindow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    identity: AppIdentity
    region: CaptureRegion
    display: DisplayBounds
    dock_state: DockState | None = None


class MacOSTargetStateVerifier:
    """Read-only native macOS `TargetStateVerifier` (Milestone 5 Phase 5B).

    - Enforces unambiguous window identity (rejects multi-window ambiguity without
      explicit focus confirmation, rejects occluding overlays/dialogs/sheets).
    - Enforces single-display bounded capture coordinates, `NSScreen.visibleFrame`
      containment (no Dock bar or Menu Bar overlap), and Retina pixel-scale consistency.
    - Performs bracketed metadata capture as a consistency check (not an atomic
      guarantee) with strictly in-memory screenshots (`persist=False`).
    """

    def __init__(
        self,
        *,
        task_id: str,
        consented_capturer: ConsentedScreenCapturer,
        probe_runner: Callable[[float], str] | None = None,
        screen_capture_preflight: Callable[[], bool] | None = None,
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
        self._screen_capture_preflight = (
            screen_capture_preflight or _default_macos_screen_capture_preflight
        )
        self._probe_timeout_seconds = float(probe_timeout_seconds)
        self._clock = clock
        self.last_observed_capture_scale: float | None = None

    def _assert_screen_capture_access(self) -> None:
        """Fail closed if macOS Screen Recording access is unavailable for this process."""
        try:
            granted: Any = self._screen_capture_preflight()
        except Exception as exc:  # noqa: BLE001 - fail closed on preflight failure
            raise TargetVerificationError(
                "macOS Screen Recording preflight check (CGPreflightScreenCaptureAccess) failed "
                f"({type(exc).__name__}: {exc}); refusing to capture."
            ) from exc
        if type(granted) is not bool:
            raise TargetVerificationError(
                "macOS Screen Recording preflight check (CGPreflightScreenCaptureAccess) returned "
                f"invalid non-boolean result ({type(granted).__name__}); refusing to capture."
            )
        if not granted:
            raise TargetVerificationError(
                "macOS Screen Recording permission (CGPreflightScreenCaptureAccess) is not "
                "granted for this process; refusing to capture potentially redacted or "
                "wallpaper-only pixels."
            )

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

        # Validate single-display bounded coordinates BEFORE overlay checks so we know
        # the target display's exact frame and visible_frame.
        target_bounds = selected_win.bounds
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

        # Require valid visible_frame metadata and strict target containment inside visible_frame
        # (ensures zero overlap with the visible macOS Dock bar or Menu Bar).
        vf = matched_display.visible_frame
        if vf is None:
            raise TargetVerificationError(
                f"Display {matched_display.monitor_index} is missing visible_frame metadata; "
                "failing closed because Dock/Menu Bar overlap cannot be verified."
            )
        if not _rect_within_display(
            {"left": vf.left, "top": vf.top, "width": vf.width, "height": vf.height},
            matched_display,
        ):
            raise TargetVerificationError(
                f"Display {matched_display.monitor_index} visible_frame ({vf}) exceeds display "
                "frame bounds; failing closed."
            )
        if not _rect_within_box(
            target_bounds,
            left=vf.left,
            top=vf.top,
            width=vf.width,
            height=vf.height,
        ):
            raise TargetVerificationError(
                f"Target window '{win_id}' ({target_bounds}) extends outside display "
                f"visible_frame ({vf}) and may overlap the macOS Dock bar or Menu Bar."
            )

        # Count all visible layer > 0 windows associated with com.apple.dock on this display.
        dock_above_zero_count = sum(
            1
            for w in payload.windows
            if w.layer > 0
            and w.alpha > 0.0
            and w.bounds.get("width", 0) > 0
            and w.bounds.get("height", 0) > 0
            and _rect_intersects_display(w.bounds, matched_display)
            and (
                w.owner_bundle_id.strip().lower() == MACOS_DOCK_BUNDLE_ID
                or w.owner_executable_path.strip() == MACOS_DOCK_EXECUTABLE_PATH
            )
        )

        # Reject occluding overlays, modal sheets, or foreign-PID dialogs above the target window.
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
                if _is_verified_dock_backing_canvas(
                    above,
                    matched_display,
                    dock_above_zero_count,
                    payload.dock_state,
                ):
                    continue
                raise TargetVerificationError(
                    f"Occluding foreign-PID window or system dialog detected above '{app_name}' "
                    f"(overlay_pid={above.owner_pid}, owner='{above.owner_name}', "
                    f"bundle='{above.owner_bundle_id or 'unknown'}', layer={above.layer})."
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

        return _ResolvedWindow(
            identity=identity,
            region=region,
            display=matched_display,
            dock_state=payload.dock_state,
        )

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
        # Enforce application-level local screen capture consent BEFORE OS preflight or capture.
        require_local_consent = getattr(self._capturer, "require_local_consent", None)
        if not callable(require_local_consent):
            raise TargetVerificationError(
                "Target verifier capturer does not implement a callable require_local_consent "
                "gate; refusing to probe or capture."
            )
        require_local_consent(self._task_id)

        # Fail closed if macOS Screen Recording access is not granted for this process.
        self._assert_screen_capture_access()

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

        # Verify pixel geometry on Apple Silicon:
        # - Never allow unexpected resizing or monitor/logical mismatches.
        # - Accept exact 1.0x logical resolution (mss macOS default) OR exact native
        #   Retina resolution (display.scale_factor within ±1px rounding).
        # - Reject invalid intermediate scaling (e.g. 1.5x on a 2.0x display) or wrong dims.
        if (
            frame.display.monitor_index != pre.display.monitor_index
            or frame.display.logical_width != pre.region.width
            or frame.display.logical_height != pre.region.height
            or frame.display.was_resized
            or frame.display.encoded_pixel_width != frame.display.original_pixel_width
            or frame.display.encoded_pixel_height != frame.display.original_pixel_height
        ):
            raise TargetVerificationError(
                "Captured frame metadata mismatch or unexpected resizing detected "
                f"(monitor={frame.display.monitor_index} vs {pre.display.monitor_index}, "
                f"logical={frame.display.logical_width}x{frame.display.logical_height} vs "
                f"{pre.region.width}x{pre.region.height}, was_resized={frame.display.was_resized})."
            )

        expected_retina_w = round(pre.region.width * pre.display.scale_factor)
        expected_retina_h = round(pre.region.height * pre.display.scale_factor)
        matches_logical_1x = (
            frame.display.original_pixel_width == pre.region.width
            and frame.display.original_pixel_height == pre.region.height
        )
        matches_native_retina = (
            abs(frame.display.original_pixel_width - expected_retina_w) <= 1
            and abs(frame.display.original_pixel_height - expected_retina_h) <= 1
        )
        if not (matches_logical_1x or matches_native_retina):
            raise TargetVerificationError(
                "Captured pixel geometry does not match 1.0x logical or native macOS display "
                f"scaling (expected {pre.region.width}x{pre.region.height} at 1.0x or "
                f"{expected_retina_w}x{expected_retina_h} at {pre.display.scale_factor}x, "
                f"got {frame.display.original_pixel_width}x{frame.display.original_pixel_height})."
            )

        observed_scale_x = round(frame.display.original_pixel_width / pre.region.width, 2)
        observed_scale_y = round(frame.display.original_pixel_height / pre.region.height, 2)
        if abs(observed_scale_x - observed_scale_y) > 0.05:
            raise TargetVerificationError(
                f"Non-uniform capture scale detected (x={observed_scale_x}x, y={observed_scale_y}x)."
            )
        self.last_observed_capture_scale = observed_scale_x

        # Query #2 (post-capture consistency check including Dock preference state)
        post = self._resolve_unambiguous_window(self._run_probe())
        if (
            post.identity != pre.identity
            or post.region != pre.region
            or post.display != pre.display
            or post.dock_state != pre.dock_state
        ):
            raise TargetVerificationError(
                "Window metadata, bounds, or Dock state changed during bracketed screen capture "
                "consistency check; discarding capture and failing closed."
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
