"""Persistent, non-sensitive web-UI state (<support dir>/ui_state.json), separate from cameras.json.

Why on the server: the desktop apps bind a random localhost port on every launch, so browser localStorage (scoped to
host:port) resets each time. Only whitelisted, validated keys are stored; nothing typed into forms, no tokens or
passwords. Structure drafted on aiserver (qwen2.5-coder:14b), then reviewed and hardened.
"""
import json
import os
import re
import tempfile
import threading

FILE_NAME = "ui_state.json"
MAX_BYTES = 8192

_ID_RE = re.compile(r"[A-Za-z0-9_.-]{0,64}")


def _one_of(*choices):
    return lambda v: isinstance(v, str) and v in choices


def _is_bool(v):
    return isinstance(v, bool)


SCHEMA = {
    "view": _one_of("cameras", "nvrs", "logs", "settings"),
    "nvr_tab": _one_of("unifi", "blueiris", "generic"),
    "nvr_camera": lambda v: isinstance(v, str) and _ID_RE.fullmatch(v) is not None,
    "theme": _one_of("system", "dark", "light"),
    "log_filter": _one_of("all", "errors", "camera"),
    "auto_scroll": _is_bool,
    "update_feed_open": _is_bool,
}

_lock = threading.Lock()


def sanitize(obj, allow_none=False):
    """Known keys with valid values only. allow_none keeps {key: None} (a patch's 'forget this setting')."""
    if not isinstance(obj, dict):
        return {}
    clean = {}
    for key, value in obj.items():
        check = SCHEMA.get(key) if isinstance(key, str) else None
        if check is None:
            continue
        if value is None and allow_none:
            clean[key] = None
        elif check(value):
            clean[key] = value
    return clean


def load(directory):
    """Saved state, or {} when the file is missing, unreadable, corrupt, oversized or not an object. Never raises."""
    path = os.path.join(directory, FILE_NAME)
    try:
        if os.path.getsize(path) > MAX_BYTES:
            return {}
        with open(path, "r", encoding="utf-8") as handle:
            return sanitize(json.load(handle))
    except (OSError, ValueError, RecursionError):
        return {}


def save(directory, patch):
    """Partial merge (a None value removes a key); atomic private write. Returns the merged state."""
    if not isinstance(patch, dict):
        raise ValueError("UI state must be a JSON object.")
    clean = sanitize(patch, allow_none=True)
    with _lock:
        state = load(directory)
        for key, value in clean.items():
            if value is None:
                state.pop(key, None)
            else:
                state[key] = value
        text = json.dumps(state, sort_keys=True)
        if len(text.encode("utf-8")) > MAX_BYTES:
            raise ValueError("UI state too large.")
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".ui_state-", suffix=".tmp")   # created 0600
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, os.path.join(directory, FILE_NAME))
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    return state
