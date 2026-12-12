"""Cross-platform adapter for Browser2ONVIF (macOS behaviour unchanged, Windows 10/11 added).

Every function here returns exactly what the macOS build always used unless the app runs on Windows,
in which case it delegates to platform_win.py. Linux (CI, development) follows the macOS code paths, so
the existing test suites keep exercising the shipped macOS behaviour.

Tests can force the Windows code paths on any OS with: platform_compat.OVERRIDE = "windows"

Linux runtime (Docker image, or ui_server.py --headless on a Linux host): only when is_docker() or HEADLESS
is set does Linux leave the macOS code paths. Then data lives in B2O_DATA_DIR (/data in Docker), secrets in a
0600 file, Chromium runs headless, no host IP aliases are made and window / display capture is off.
"""
import os
import sys
import webbrowser

APP_NAME = "Browser2ONVIF"
OVERRIDE = None   # tests only: "windows" | "macos" | "linux" | None (auto)
DOCKER_OVERRIDE = None   # tests only: True | False | None (auto-detect)
HEADLESS = False         # set by docker/entrypoint.py and "ui_server.py --headless" (Linux host without a desktop)
DEFAULT_UI_PORT = 8090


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


def is_linux():
    return system() == "linux"


def _truthy(value):
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def is_docker():
    """True inside the Browser2ONVIF container: B2O_DOCKER=1 (set by the Dockerfile), else /.dockerenv or Podman's
    /run/.containerenv. B2O_DOCKER=0 turns detection off. Never true on macOS or Windows."""
    if DOCKER_OVERRIDE is not None:
        return bool(DOCKER_OVERRIDE) and is_linux()
    if not is_linux():
        return False
    flag = os.environ.get("B2O_DOCKER")
    if flag is not None and flag.strip():
        return _truthy(flag)
    return os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")


def linux_runtime():
    """Linux without the macOS code paths: the Docker image, or a headless Linux host (--headless / B2O_HEADLESS=1)."""
    return is_linux() and (is_docker() or HEADLESS or _truthy(os.environ.get("B2O_HEADLESS")))


def supports_screen_capture():
    """Mac / Windows window and display capture. Docker and headless Linux are webpage-only."""
    return system() in ("macos", "windows") and not linux_runtime()


def data_dir_path():
    """Linux runtime data folder: B2O_DATA_DIR, else /data in Docker, else $XDG_DATA_HOME/browser2onvif."""
    env = (os.environ.get("B2O_DATA_DIR") or "").strip()
    if env:
        return os.path.abspath(os.path.expanduser(env))
    if is_docker():
        return "/data"
    xdg = (os.environ.get("XDG_DATA_HOME") or "").strip() or os.path.expanduser("~/.local/share")
    return os.path.join(xdg, "browser2onvif")


def port_base(kind, default):
    """First ONVIF / RTSP port. Linux runtime only: B2O_ONVIF_PORT_BASE / B2O_RTSP_PORT_BASE (several containers
    on one host network). macOS / Windows always use the historic 8100 / 8600."""
    if linux_runtime():
        raw = (os.environ.get(f"B2O_{kind.upper()}_PORT_BASE") or "").strip()
        if raw.isdigit() and 1024 <= int(raw) <= 65000:
            return int(raw)
    return default


def server_bind_ip(advertised_ip):
    """Address the ONVIF / RTSP sockets bind. Desktop: the camera's own (alias) address, as always.
    Linux runtime: B2O_BIND_IP or 0.0.0.0, because B2O_ADVERTISE_IP may be the Docker host's address."""
    if linux_runtime():
        return (os.environ.get("B2O_BIND_IP") or "").strip() or "0.0.0.0"
    return advertised_ip or "0.0.0.0"


def build_info_path():
    """Linux runtime: build_info.json stamped into the image (B2O_BUILD_INFO overrides), or None."""
    candidate = (os.environ.get("B2O_BUILD_INFO") or "").strip() or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "build_info.json")
    return candidate if os.path.isfile(candidate) else None


def host_label():
    """'Mac' or 'PC', for log lines such as 'The rest share this Mac's address.'"""
    if linux_runtime():
        return "container" if is_docker() else "host"
    return "PC" if is_windows() else "Mac"


def _win():
    import platform_win
    return platform_win


# ---------------------------------------------------------------- paths
def support_dir_path():
    """The data folder (not created). macOS: ~/Library/Application Support/Browser2ONVIF."""
    if is_windows():
        return _win().support_dir_path()
    if linux_runtime():
        return data_dir_path()
    return os.path.expanduser("~/Library/Application Support/Browser2ONVIF")


def logs_dir_path():
    if is_windows():
        return _win().logs_dir_path()
    if linux_runtime():
        return os.path.join(data_dir_path(), "logs")
    return os.path.expanduser("~/Library/Logs/Browser2ONVIF")


def secret_store_name():
    if is_windows():
        return "Windows Credential Manager"
    if linux_runtime():
        return "Browser2ONVIF secrets file"
    return "macOS Keychain"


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
    if linux_runtime():   # no desktop to open anything on
        return False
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
    info["docker"] = is_docker()
    info["headless"] = linux_runtime()
    info["screen_capture"] = supports_screen_capture()
    if linux_runtime():
        info["dedicated_ip_hint"] = DOCKER_IP_HINT if is_docker() else HEADLESS_IP_HINT
    return info


DOCKER_IP_HINT = ("Docker mode: every camera shares the container's address on its own ONVIF / RTSP ports. "
                  "For UniFi Protect (one IP per camera) run one container per camera on a macvlan network.")
HEADLESS_IP_HINT = "Headless Linux: cameras share this host's address on their own ONVIF / RTSP ports."


def openh264_args(fps, bitrate="2500k"):
    """Cisco OpenH264 (BSD) as the software H.264 encoder of the LGPL ffmpeg builds (they have no libx264).

    Constrained Baseline / CAVLC, one IDR per second, bitrate-controlled; SPS/PPS precede every IDR frame.
    """
    gop = str(fps)
    return ["-c:v", "libopenh264", "-pix_fmt", "yuv420p", "-coder", "cavlc", "-rc_mode", "bitrate",
            "-allow_skip_frames", "1", "-g", gop, "-b:v", bitrate, "-maxrate", bitrate]
