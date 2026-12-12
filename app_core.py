"""Shared, UI-free helpers for Browser2ONVIF (config, log file, login item).

Copied from browser2onvif.py so the new web UI does not have to import tkinter.
The cameras.json location and format are unchanged.
"""

import json
import os
import plistlib
import subprocess
import time
import uuid

import platform_compat

CONFIG_NAME = "cameras.json"
LABEL = "com.browser2onvif.app"

# Set when cameras.json could not be read and was set aside; the UI logs it once.
LOAD_WARNING = ""


def _private_dir(path):
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def support_dir():
    return _private_dir(platform_compat.support_dir_path())


def config_path():
    return os.path.join(support_dir(), CONFIG_NAME)


def log_path():
    folder = _private_dir(platform_compat.logs_dir_path())
    return os.path.join(folder, "browser2onvif.log")


def _default_config():
    return {"cameras": [], "start_on_open": True, "open_at_login": False}


def load_config():
    """Read cameras.json. A damaged file is moved aside (never silently replaced)."""
    global LOAD_WARNING
    path = config_path()
    if not os.path.exists(path):
        return _default_config()
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise ValueError("cameras.json is not a JSON object")
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        backup = f"{path}.corrupt.{time.strftime('%Y%m%d-%H%M%S')}"
        try:
            os.replace(path, backup)
            LOAD_WARNING = f"cameras.json could not be read. It was kept as {os.path.basename(backup)}; starting with no cameras."
        except OSError:
            LOAD_WARNING = "cameras.json could not be read and could not be backed up; it will not be overwritten until you fix it."
        return _default_config()
    except OSError:
        return _default_config()
    if not isinstance(data.get("cameras"), list):
        data["cameras"] = []
    return data


def save_config(config):
    """Atomic, private write: a temp file created 0600, flushed, then renamed over cameras.json."""
    path = config_path()
    temp = f"{path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(config, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    os.chmod(path, 0o600)


def mode_text(spec):
    parts = ["Headless" if spec.get("headless") else "Chrome window"]
    parts.append("view only" if spec.get("view_only") else "interactive")
    return ", ".join(parts)


def _plist(program, label=None):
    return plistlib.dumps(
        {
            "Label": label or LABEL,
            "ProgramArguments": [str(item) for item in program],
            "RunAtLoad": True,
            "LimitLoadToSessionType": "Aqua",
        }
    )


def _launchctl(*args):
    try:
        return subprocess.run(
            ["/bin/launchctl", *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        ).returncode
    except OSError:
        return 1


def _agent_path(label):
    return os.path.expanduser(f"~/Library/LaunchAgents/{label}.plist")


def set_login_item(enabled, log):
    """Write or remove the LaunchAgent.

    Windows: the HKCU Run registry value instead (platform_win.set_login_item).
    """
    if platform_compat.is_windows():
        import platform_win
        platform_win.set_login_item(enabled, log)
        return
    path = _agent_path(LABEL)
    domain = f"gui/{os.getuid()}"
    if not enabled:
        _launchctl("bootout", domain, path)
        if os.path.exists(path):
            os.remove(path)
        log("Removed the login item.")
        return
    program = None
    for app_path in ("/Applications/Browser2ONVIF.app", os.path.expanduser("~/Applications/Browser2ONVIF.app")):
        if os.path.isdir(app_path):
            program = ["/usr/bin/open", "-a", app_path]
            break
    if program is None:
        log("Open at login needs Browser2ONVIF.app in /Applications or ~/Applications. Install the app, then turn it on again.")
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(_plist(program))
    _launchctl("bootout", domain, path)
    if _launchctl("bootstrap", domain, path) == 0:
        log("This app will open at login.")
    else:
        log(f"Saved the login item at {path}. Load it from System Settings if it does not start.")
