"""Remembered placement of each camera's visible Chrome window (per camera ID), saved to camera_windows.json.

The main app window is remembered separately (window_state.json); these are the per-camera web-page windows that
Chrome shows and that CameraRuntime drives over CDP. Bounds are Chrome's own (top-left origin, points / DIPs).
Structure and first draft by aiserver (qwen2.5-coder:14b); reviewed and corrected (negative multi-monitor coordinates,
malformed entries, missing keys). Never raises into the capture loop.
"""
import json
import math
import re
import subprocess
import sys

import window_state

FILE_NAME = "camera_windows.json"
_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

MAC_SCREENS_JXA = """
ObjC.import('AppKit');
var screens = $.NSScreen.screens;
var count = screens.count;
var primaryHeight = screens.objectAtIndex(0).frame.size.height;
var out = [];
for (var i = 0; i < count; i++) {
  var vf = screens.objectAtIndex(i).visibleFrame;
  out.push({x: vf.origin.x, y: primaryHeight - (vf.origin.y + vf.size.height), w: vf.size.width, h: vf.size.height});
}
JSON.stringify(out);
"""


def camera_key(camera_id):
    """"camera:<id>" for a safe camera ID, else None."""
    if isinstance(camera_id, str) and _ID_RE.match(camera_id):
        return "camera:" + camera_id
    return None


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def parse_screens_json(text):
    """[(left, top, right, bottom)] from JSON [{"x","y","w","h"}] (top-left work areas, primary first); [] on bad input."""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    areas = []
    for item in data:
        if not isinstance(item, dict):
            continue
        values = [item.get(k) for k in ("x", "y", "w", "h")]
        if not all(_finite(v) and abs(v) <= 100000 for v in values) or values[2] <= 0 or values[3] <= 0:
            continue
        x, y, w, h = (int(round(v)) for v in values)
        areas.append((x, y, x + w, y + h))
    return areas


def screen_work_areas(timeout=4):
    """Work areas of the connected screens (primary first), or [] when unknown. Never raises."""
    try:
        if sys.platform == "darwin":
            done = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", MAC_SCREENS_JXA],
                                  capture_output=True, text=True, timeout=timeout)
            return parse_screens_json(done.stdout)
        if sys.platform == "win32":
            import window_tracker
            return [tuple(int(v) for v in m) for m in window_tracker.Win32Backend().monitors()]
    except Exception:
        pass
    return []


class CameraWindowMemory:
    """Restore a camera window's frame on open, and save it (debounced by stable_polls) as the user moves / resizes it."""

    def __init__(self, directory, camera_id, monitors=screen_work_areas, log=None, stable_polls=2):
        self.directory = directory
        self.key = camera_key(camera_id)
        self._monitors = monitors
        self._log = log
        self._stable = max(1, int(stable_polls))
        self._saved = None
        self._pending = None
        self._count = 0
        self._warned = False

    def restore_bounds(self, chrome_dx=0, chrome_dy=0, min_viewport=(320, 240)):
        """CDP Browser.setWindowBounds bounds for the saved frame, clamped to the screens connected now; None if nothing saved."""
        if self.key is None:
            return None
        saved = window_state.load(self.directory, self.key, file_name=FILE_NAME)
        if not saved:
            return None
        try:
            monitors = self._monitors() or []
        except Exception:
            monitors = []
        min_size = (min_viewport[0] + max(0, chrome_dx), min_viewport[1] + max(0, chrome_dy))
        rect = window_state.clamp_rect(saved, monitors, min_size=min_size, default_size=(saved["width"], saved["height"]))
        self._saved = {k: rect[k] for k in ("x", "y", "width", "height")}
        return {"windowState": "normal", "left": rect["x"], "top": rect["y"], "width": rect["width"], "height": rect["height"]}

    def _write(self, rect):
        try:
            window_state.save(self.directory, rect, False, self.key, file_name=FILE_NAME)
        except (OSError, ValueError) as error:
            if self._log is not None and not self._warned:
                self._warned = True
                self._log("Could not save the camera window position: %s" % error)
            return False
        self._saved = rect
        return True

    def observe(self, bounds):
        """Feed the latest CDP bounds (every poll). Only a normal window that held still for stable_polls is written."""
        if self.key is None or not isinstance(bounds, dict):
            return
        try:
            rect = window_state.coerce_rect({"x": bounds.get("left"), "y": bounds.get("top"),
                                             "width": bounds.get("width"), "height": bounds.get("height")})
            if rect is None or bounds.get("windowState", "normal") != "normal":
                self._pending, self._count = None, 0
                return
            if rect == self._saved:
                self._pending, self._count = None, 0
                return
            if rect == self._pending:
                self._count += 1
            else:
                self._pending, self._count = rect, 1
            if self._count >= self._stable and self._write(rect):
                self._pending, self._count = None, 0
        except Exception:
            pass

    def flush(self):
        """Write a not-yet-saved frame now (the camera is stopping, or the app is quitting)."""
        if self.key is None or self._pending is None:
            return
        try:
            if self._write(self._pending):
                self._pending, self._count = None, 0
        except Exception:
            pass
