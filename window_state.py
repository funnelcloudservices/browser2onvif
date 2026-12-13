"""Native window placement: pure multi-monitor geometry + <support dir>/window_state.json (separate from cameras.json).

Shared by the Windows launcher and the Tk app; macos_shell/main.m implements the same rules and file format.
File shape: {"version": 1, "main": {x, y, width, height, maximized}, "tk": {...}}. Monitors are (left, top, right, bottom)
work areas in screen pixels and may have NEGATIVE coordinates; monitors[0] is the primary.
Structure drafted on aiserver (qwen2.5-coder:14b), then reviewed and rewritten where the draft was wrong.
"""
import json
import math
import os
import tempfile
import threading

FILE_NAME = "window_state.json"
MIN_SIZE = (860, 580)
DEFAULT_SIZE = (1120, 740)
MIN_VISIBLE = (100, 80)
MAX_BYTES = 8192

CAMERA_FILE_MAX_BYTES = 262144   # camera_windows.json holds one small section per camera

_lock = threading.Lock()


def _limit(file_name):
    return MAX_BYTES if file_name == FILE_NAME else CAMERA_FILE_MAX_BYTES


def _num(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and abs(value) <= 100000


def coerce_rect(obj):
    """{"x","y","width","height"} with finite numbers and a positive size -> ints, else None (extra keys ignored)."""
    if not isinstance(obj, dict):
        return None
    try:
        values = [obj[key] for key in ("x", "y", "width", "height")]
    except KeyError:
        return None
    if not all(_num(v) for v in values) or values[2] <= 0 or values[3] <= 0:
        return None
    x, y, width, height = (int(round(v)) for v in values)
    if width <= 0 or height <= 0:
        return None
    return {"x": x, "y": y, "width": width, "height": height}


def intersection_size(rect, monitor):
    """(width, height) of the overlap between rect and monitor, (0, 0) when they do not touch."""
    left, top = max(rect["x"], monitor[0]), max(rect["y"], monitor[1])
    right, bottom = min(rect["x"] + rect["width"], monitor[2]), min(rect["y"] + rect["height"], monitor[3])
    return (right - left, bottom - top) if left < right and top < bottom else (0, 0)


def _centered(monitor, width, height):
    return {"x": monitor[0] + (monitor[2] - monitor[0] - width) // 2,
            "y": monitor[1] + (monitor[3] - monitor[1] - height) // 2, "width": width, "height": height}


def _fit_size(width, height, monitor, min_size):
    """Fit inside the monitor, but never below min_size (min_size wins on a tiny monitor)."""
    return (max(min(width, monitor[2] - monitor[0]), min_size[0]),
            max(min(height, monitor[3] - monitor[1]), min_size[1]))


def clamp_rect(rect, monitors, min_size=MIN_SIZE, default_size=DEFAULT_SIZE):
    """A saved rect made safe for the monitors connected now. On-screen windows keep their exact position (size is
    limited to min_size..monitor size); a window with less than MIN_VISIBLE showing on every monitor (for example,
    its monitor was unplugged) is centered on the primary monitor. Never raises."""
    monitors = [tuple(int(v) for v in m) for m in (monitors or [])]
    clean = coerce_rect(rect)
    if not monitors:
        return {"x": 0, "y": 0, "width": default_size[0], "height": default_size[1]} if clean is None else clean
    primary = monitors[0]
    if clean is None:
        width, height = _fit_size(default_size[0], default_size[1], primary, min_size)
        return _centered(primary, width, height)
    best, best_area = None, 0
    for monitor in monitors:
        w, h = intersection_size(clean, monitor)
        if w >= MIN_VISIBLE[0] and h >= MIN_VISIBLE[1] and w * h > best_area:
            best, best_area = monitor, w * h
    if best is None:
        width, height = _fit_size(clean["width"], clean["height"], primary, min_size)
        return _centered(primary, width, height)
    width, height = _fit_size(clean["width"], clean["height"], best, min_size)
    # Keep at least MIN_VISIBLE showing, and the title bar reachable (never above the monitor's top edge).
    x = min(max(clean["x"], best[0] - width + MIN_VISIBLE[0]), best[2] - MIN_VISIBLE[0])
    y = min(max(clean["y"], best[1]), best[3] - MIN_VISIBLE[1])
    if (width, height) != (clean["width"], clean["height"]):   # shrunk to fit: pull it fully onto the monitor too
        x = max(min(x, best[2] - width), best[0])
        y = max(min(y, best[3] - height), best[1])
    return {"x": x, "y": y, "width": width, "height": height}


def _read_all(path, max_bytes=MAX_BYTES):
    try:
        if os.path.getsize(path) > max_bytes:
            return {}
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) and data.get("version") == 1 else {}


def load(directory, key="main", file_name=FILE_NAME):
    """{"x","y","width","height","maximized"} or {} when missing, corrupt or invalid. Never raises."""
    section = _read_all(os.path.join(directory, file_name), _limit(file_name)).get(key)
    rect = coerce_rect(section)
    if rect is None:
        return {}
    rect["maximized"] = section.get("maximized") is True
    return rect


def save(directory, rect, maximized=False, key="main", file_name=FILE_NAME):
    """Read-modify-write one section, keeping the others; atomic private write. When maximized, pass the last NORMAL rect."""
    clean = coerce_rect(rect)
    if clean is None:
        raise ValueError("Invalid window rectangle.")
    clean["maximized"] = bool(maximized)
    with _lock:
        path = os.path.join(directory, file_name)
        data = _read_all(path, _limit(file_name)) or {"version": 1}
        data[key] = clean
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".window_state-", suffix=".tmp")   # created 0600
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    return clean
