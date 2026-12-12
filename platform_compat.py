"""Cross-platform adapter for Browser2ONVIF (macOS behaviour unchanged, Windows 10/11 added).

Every function here returns exactly what the macOS build always used unless the app runs on Windows,
in which case it delegates to platform_win.py. Linux (CI, development) follows the macOS code paths, so
the existing test suites keep exercising the shipped macOS behaviour.

Tests can force the Windows code paths on any OS with: platform_compat.OVERRIDE = "windows"
"""
import os
import sys
import webbrowser

APP_NAME = "Browser2ONVIF"
OVERRIDE = None   # tests only: "windows" | "macos" | "linux" | None (auto)


def system():
    """'windows', 'macos' or 'linux'."""
    if OVERRIDE in ("windows", "macos", "linux"):
        return OVERRIDE
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def is_windows():
    return system() == "windows"


def host_label():
    """'Mac' or 'PC', for log lines such as 'The rest share this Mac's address.'"""
    return "PC" if is_windows() else "Mac"


def _win():
    import platform_win
    return platform_win


# ---------------------------------------------------------------- paths
def support_dir_path():
    """The data folder (not created). macOS: ~/Library/Application Support/Browser2ONVIF."""
    if is_windows():
        return _win().support_dir_path()
    return os.path.expanduser("~/Library/Application Support/Browser2ONVIF")


def logs_dir_path():
    if is_windows():
        return _win().logs_dir_path()
    return os.path.expanduser("~/Library/Logs/Browser2ONVIF")


def secret_store_name():
    return "Windows Credential Manager" if is_windows() else "macOS Keychain"


# ---------------------------------------------------------------- processes
def popen_kwargs():
    """Extra subprocess arguments: on Windows, never flash a console window for ffmpeg and friends."""
    if is_windows() and sys.platform == "win32":
        return {"creationflags": 0x08000000}   # CREATE_NO_WINDOW
    return {}


def open_target(target):
    """Open a file or URL with the OS. macOS: /usr/bin/open (unchanged)."""
    if is_windows():
        return _win().open_target(target)
    import subprocess
    subprocess.run(["/usr/bin/open", target], timeout=10, check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True


def installer_extension():
    """The update/installer file type for this OS: '.exe' on Windows, '.dmg' everywhere else."""
    return ".exe" if is_windows() else ".dmg"


def platform_info():
    """Small, non-secret description for /api/state (the UI adapts its wording to it)."""
    info = {"os": system(), "host_label": host_label(), "secret_store": secret_store_name(),
            "is_admin": True, "dedicated_ip_hint": ""}
    if is_windows():
        admin = _win().is_admin()
        info["is_admin"] = admin
        if not admin:
            info["dedicated_ip_hint"] = _win().NOT_ADMIN_HINT
    return info


def openh264_args(fps, bitrate="2500k"):
    """Cisco OpenH264 (BSD) as the software H.264 encoder of the LGPL ffmpeg builds (they have no libx264).

    Constrained Baseline / CAVLC, one IDR per second, bitrate-controlled; SPS/PPS precede every IDR frame.
    """
    gop = str(fps)
    return ["-c:v", "libopenh264", "-pix_fmt", "yuv420p", "-coder", "cavlc", "-rc_mode", "bitrate",
            "-allow_skip_frames", "1", "-g", gop, "-b:v", bitrate, "-maxrate", bitrate]
