#!/usr/bin/env python3
"""Browser2ONVIF local web UI server (stdlib only).

Binds 127.0.0.1 on an ephemeral port, prints {"port": N, "token": "..."} as the first
stdout line for the native macOS shell, and serves ui/ plus a small JSON/SSE API that
drives the unchanged backend (camera, discovery, netutil, unifi).

    python3 ui_server.py            # handshake line on stdout, for the macOS shell
    python3 ui_server.py --browser  # also open the UI in the default browser
    python3 ui_server.py --headless # Docker / headless Linux: foreground server, no handshake (docker/entrypoint.py)

Docker (B2O_DOCKER=1) is the only mode that listens beyond loopback: B2O_UI_HOST (default 0.0.0.0) and B2O_UI_PORT
(default 8090), with a persistent access token (B2O_UI_TOKEN, else /data/ui-token), optional HTTP Basic
(B2O_UI_PASSWORD), LAN-only Host checks and failed-login throttling. macOS / Windows always bind 127.0.0.1.
"""

import argparse
import atexit
import base64
import copy
import ipaddress
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import app_core  # noqa: E402
import build_expiry  # noqa: E402
import camera  # noqa: E402
import process_guard  # noqa: E402
import diagnostics  # noqa: E402
import config_backup  # noqa: E402
import discovery  # noqa: E402
import netutil  # noqa: E402
import nvr_integrations  # noqa: E402
import onvif_credentials  # noqa: E402
import overlays  # noqa: E402
import alias_watchdog  # noqa: E402
import auto_refresh  # noqa: E402
import alerts  # noqa: E402
import audio  # noqa: E402
import crop  # noqa: E402
import page_actions  # noqa: E402
import platform_compat  # noqa: E402
import ui_state  # noqa: E402
import unifi  # noqa: E402
import updater  # noqa: E402

UI_DIR = os.path.join(HERE, "ui")
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/icon.png": ("icon.png", "image/png"),
}
OVERLAY_ASSET_PATH = re.compile(r"^/api/overlays/assets/([^/]{1,120})$")
OVERLAY_UPLOAD_LIMIT = 8 * 1024 * 1024   # JSON body with a base64 image of up to overlays.ASSET_MAX_BYTES
ADOPT_CAMERA_PATH = re.compile(r"^/api/cameras/([0-9a-fA-F-]{8,64})/adopt-unifi$")
CAMERA_PATH = re.compile(r"^/api/cameras/([0-9a-fA-F-]{8,64})(?:/(start|stop|restart|snapshot|login))?$")
ACTIVE = ("starting", "running")
SOURCE_LABEL = {"webpage": "Webpage", "window": "App Window", "display": "Display"}
SCREEN_FPS_CHOICES = (5, 10, 15, 24, 30)
SCREEN_RECORDING_PANE = "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"
LOG_MAX_BYTES = 5 * 1024 * 1024   # rotate browser2onvif.log at 5 MB (one .1 backup is kept)
LOG_LINE_LIMIT = 2000
REQUEST_TIMEOUT = 30              # seconds an idle/stalled UI connection may hold a thread
STATE_HEARTBEAT = 10.0            # re-send an unchanged state this often so the UI sees the link is alive
UI_TOKEN_FILE = "ui-token"        # Docker: the persistent web UI access token in the data folder (0600)
MIN_TOKEN_LENGTH = 16
AUTH_FAIL_LIMIT = 10              # Docker: failed logins per client address ...
AUTH_FAIL_WINDOW = 300.0          # ... within this many seconds before it is told to wait (HTTP 429)
LOCAL_SUFFIXES = (".local", ".lan", ".home", ".home.arpa", ".internal", ".localdomain")
DOCKER_UPDATE_MESSAGE = ("This is the Docker image. Update it by pulling the newest image: "
                         "docker compose pull && docker compose up -d (or Unraid: Check for Updates / Apply Update).")


def _env_secret(name):
    """NAME, or the first line of the file NAME_FILE (Docker / Compose secrets). Stripped; '' when unset."""
    value = os.environ.get(name) or ""
    path = (os.environ.get(name + "_FILE") or "").strip()
    if not value and path:
        try:
            with open(path, encoding="utf-8") as handle:
                value = handle.readline()
        except OSError:
            value = ""
    return value.strip()


def resolve_ui_bind(cli_port=0):
    """(host, port) for the web UI. Only Docker may listen beyond loopback; macOS / Windows / Linux desktop is
    always 127.0.0.1 whatever the environment says."""
    def env_port(default):
        raw = (os.environ.get("B2O_UI_PORT") or "").strip()
        if raw:
            if not raw.isdigit() or not 1 <= int(raw) <= 65535:
                raise ValueError("B2O_UI_PORT must be a TCP port number (1-65535).")
            return int(raw)
        return default
    if platform_compat.is_docker():
        host = (os.environ.get("B2O_UI_HOST") or "").strip() or "0.0.0.0"
        try:
            ipaddress.ip_address(host)
        except ValueError:
            raise ValueError("B2O_UI_HOST must be an IP address such as 0.0.0.0 or 192.168.1.50.") from None
        return host, cli_port or env_port(platform_compat.DEFAULT_UI_PORT)
    if platform_compat.linux_runtime():
        return "127.0.0.1", cli_port or env_port(platform_compat.DEFAULT_UI_PORT)
    return "127.0.0.1", cli_port


def load_ui_token():
    """Docker: B2O_UI_TOKEN (or _FILE), else a random token kept 0600 in the data folder across restarts."""
    supplied = _env_secret("B2O_UI_TOKEN")
    if supplied:
        if len(supplied) < MIN_TOKEN_LENGTH:
            raise ValueError(f"B2O_UI_TOKEN must be at least {MIN_TOKEN_LENGTH} characters.")
        return supplied, "B2O_UI_TOKEN"
    path = os.path.join(app_core.support_dir(), UI_TOKEN_FILE)
    try:
        with open(path, encoding="utf-8") as handle:
            saved = handle.read().strip()
        if len(saved) >= MIN_TOKEN_LENGTH:
            os.chmod(path, 0o600)
            return saved, path
    except OSError:
        pass
    token = secrets.token_urlsafe(32)
    temp = f"{path}.{os.getpid()}.tmp"
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(token + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)
    os.chmod(path, 0o600)
    return token, path


def _text(value, limit=200):
    """Trimmed single-line text with control characters removed."""
    cleaned = "".join(ch for ch in str(value or "") if ch >= " " and ch != "\x7f")
    return cleaned.strip()[:limit]


def _positive_int(value, what):
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"Pick a {what}.")
    if number <= 0 or number > 0xFFFFFFFF:
        raise ValueError(f"Pick a {what}.")
    return number


def source_target(spec):
    """Short subtitle for a camera card: the URL, 'Safari — Radar', or 'Display 1'."""
    kind = camera.source_type(spec)
    if kind == "display":
        name = spec.get("display_name") or f"Display {spec.get('display_id', '')}"
        return name.split(" (")[0] if name.startswith("Display ") else name
    if kind == "window":
        app = spec.get("app_name") or spec.get("bundle_id") or "App"
        title = spec.get("window_title") or ""
        return f"{app} \u2014 {title}" if title else app
    return spec.get("url", "")


def auto_refresh_info(spec, runtime):
    """Auto-refresh settings (defaults for entries saved before it existed) plus what the camera has done so far."""
    getter = getattr(runtime, "auto_refresh_info", None)
    if getter:
        return getter()
    return dict(auto_refresh.settings_from_spec(spec), count=0, last_reason="", last_at=None,
                supported=camera.source_type(spec) == "webpage")


class Controller:
    """Everything the Tk App class did, minus the widgets."""
    echo_stdout = False   # Docker / headless: log lines also go to stdout for "docker logs"

    def __init__(self):
        self.lock = threading.RLock()
        self.config_lock = threading.Lock()
        self.logs = deque(maxlen=500)
        self.subscribers = set()
        self.subscribers_lock = threading.Lock()
        self.runtimes = {}
        self.unifi_result = None
        self._adoption_cache = None  # (key, time, result) behind /api/unifi/adoption-status
        self._adoption_lock = threading.Lock()
        self.update_check_lock = threading.Lock()   # one live update check at a time
        self.update_state_lock = threading.Lock()   # guards update_result / update_download
        self.update_result = None                   # latest check result (cached for the UI)
        self.update_download = {"state": "idle"}
        self.update_scheduler = updater.UpdateScheduler()   # automatic checks: shortly after launch, then every 12 h
        self.last_update_check = 0.0                        # in memory: a check never writes the settings file
        self.start_lock = threading.Lock()   # one start_many at a time; never held with self.lock during slow work
        self._log_handle = None
        self._log_path = ""
        self._log_lock = threading.Lock()
        self.discovery = discovery.Discovery(self.log)
        # Opt-in offline alerts (webhook). Only reads runtimes / config; its failures never reach a camera.
        self.alerts = alerts.AlertManager(lambda: self.runtimes, lambda: alerts.settings_from_config(self.config), self.log,
                                          version=updater.get_current_version(), host=socket.gethostname())
        # Chrome left behind by a crashed run would hold the profiles and break launches.
        camera.kill_orphan_profile_chrome(self.log)
        camera.kill_orphan_capture_helpers(self.log)
        self.config = app_core.load_config()
        if app_core.LOAD_WARNING:
            self.log(app_core.LOAD_WARNING)
        self.closed = False
        self.login_windows = {}                     # camera id -> {"process", "was_running"}: visible sign-in browsers
        self.login_lock = threading.Lock()
        self.apply_onvif_credentials()

    # ---- logging / events -------------------------------------------------
    def _write_log_line(self, text):
        """Append to the log with one long-lived 0600 handle, rotating at LOG_MAX_BYTES."""
        with self._log_lock:
            try:
                if self._log_handle is None:
                    path = app_core.log_path()
                    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                    self._log_handle = os.fdopen(descriptor, "a", encoding="utf-8", buffering=1)
                    self._log_path = path
                if self._log_handle.tell() > LOG_MAX_BYTES:
                    self._log_handle.close()
                    self._log_handle = None
                    os.replace(self._log_path, self._log_path + ".1")
                    descriptor = os.open(self._log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                    self._log_handle = os.fdopen(descriptor, "a", encoding="utf-8", buffering=1)
                self._log_handle.write(text + "\n")
            except (OSError, ValueError):
                self._log_handle = None

    def _close_log(self):
        with self._log_lock:
            if self._log_handle is not None:
                try:
                    self._log_handle.close()
                except OSError:
                    pass
                self._log_handle = None

    def log(self, text):
        # One line per entry: control characters (a camera name with a newline) cannot forge log lines.
        text = "".join(ch if ch >= " " and ch != "\x7f" else " " for ch in str(text))[:LOG_LINE_LIMIT]
        self.logs.append(text)
        self._write_log_line(text)
        if self.echo_stdout:
            try:
                print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}", flush=True)
            except (OSError, ValueError):
                pass
        self.publish("log", {"line": text})

    def publish(self, event, payload):
        message = f"event: {event}\ndata: {json.dumps(payload)}\n\n".encode()
        with self.subscribers_lock:
            targets = list(self.subscribers)
        for target in targets:
            try:
                target.put_nowait(message)
            except queue.Full:
                pass

    def subscribe(self):
        target = queue.Queue(maxsize=1000)
        with self.subscribers_lock:
            self.subscribers.add(target)
        return target

    def unsubscribe(self, target):
        with self.subscribers_lock:
            self.subscribers.discard(target)

    # ---- state ------------------------------------------------------------
    def cameras(self):
        return list(self.config.get("cameras", []))

    def find(self, camera_id):
        for spec in self.cameras():
            if spec.get("id") == camera_id:
                return spec
        return None

    def state(self, include_logs=False):
        items = []
        for index, spec in enumerate(self.cameras()):
            runtime = self.runtimes.get(spec["id"])
            state = runtime.state if runtime else "stopped"
            live = bool(runtime and runtime.device_xaddr and state in ("running", "starting", "error"))
            kind = camera.source_type(spec)
            screen = kind != "webpage"
            items.append({
                "id": spec["id"],
                "index": index,
                "name": spec.get("name", ""),
                "url": spec.get("url", ""),
                "source_type": kind,
                "source_label": SOURCE_LABEL[kind],
                "target": source_target(spec),
                "fps": camera.stream_fps(spec),
                "width": camera.stream_size(spec)[0],
                "height": camera.stream_size(spec)[1],
                "fit": camera.stream_fit(spec),
                "crop": crop.safe_crop(spec.get("crop")) if kind == "webpage" else None,
                "actions": (page_actions.safe_actions(spec.get("actions")) or []) if kind == "webpage" else [],
                "login_window": self.login_window_open(spec["id"]),
                "crop_note": runtime._crop.status() if (runtime and live and getattr(runtime, "_crop", None)) else "",
                "display_id": spec.get("display_id") if kind == "display" else None,
                "display_name": spec.get("display_name", "") if kind == "display" else "",
                "window_id": spec.get("window_id") if kind == "window" else None,
                "app_name": spec.get("app_name", "") if kind == "window" else "",
                "bundle_id": spec.get("bundle_id", "") if kind == "window" else "",
                "window_title": spec.get("window_title", "") if kind == "window" else "",
                "headless": bool(spec.get("headless")),
                "view_only": bool(spec.get("view_only")),
                "dedicated_ip": bool(spec.get("dedicated_ip", True)),
                "overlays": overlays.normalize_overlays(spec.get("overlays")),
                "auto_refresh": auto_refresh_info(spec, runtime),
                "audio": audio.enabled(spec),
                "audio_gain_db": audio.gain_db(spec),
                "audio_state": getattr(runtime, "audio_state", "off") if (runtime and live)
                               else ("idle" if audio.enabled(spec) else "off"),
                "audio_detail": getattr(runtime, "audio_detail", "") if (runtime and live) else "",
                "mode": f"{camera.screen_fps(spec)} fps" if screen else app_core.mode_text(spec),
                "resolution": "{}\u00d7{} @ {} fps".format(*camera.stream_size(spec), camera.stream_fps(spec)),
                "state": state,
                "detail": runtime.detail if runtime else "",
                "ip": runtime.advertised_ip if live else "",
                "shared_ip": bool(live and not runtime.owns_alias),
                "onvif_url": runtime.device_xaddr if live else "",
                "rtsp_url": runtime.rtsp_url if live else "",
                "frames": runtime.frames if runtime else 0,
                "has_frame": bool(runtime and runtime.latest_jpeg and state == "running"),
                "ports": {"onvif": platform_compat.port_base("onvif", 8100) + index,
                          "rtsp": platform_compat.port_base("rtsp", 8600) + index, "cdp": 9300 + index},
            })
        data = {
            "cameras": items,
            "live": sum(1 for item in items if item["state"] == "running"),
            "settings": {
                "open_at_login": bool(self.config.get("open_at_login")),
                "start_on_open": bool(self.config.get("start_on_open", True)),
                "alerts": alerts.settings_from_config(self.config),
            },
            "unifi": {
                "host": self.config.get("unifi_host", ""),
                "username": self.config.get("unifi_username", ""),
                "password_saved": bool(self.config.get("unifi_password_saved")),
                "api_key_saved": bool(self.config.get("unifi_api_key_saved")),
                "last_check": self.unifi_result,
                "cert_pinned": bool(unifi.pinned_fingerprint(self.config.get("unifi_host", ""))),
            },
            "blueiris": nvr_integrations.settings_from_config(self.config),
            "onvif_credentials": onvif_credentials.settings_from_config(self.config),
            "build_expiry": self.build_expiry(),
            "log_path": app_core.log_path(),
            "platform": platform_compat.platform_info(),
            "overlays": dict(zip(("available", "reason"), overlays.available())),
            "audio": dict(zip(("available", "reason"), audio.supported("webpage", camera.screencap_path()))),
            "login_window": dict(zip(("available", "reason"), camera.login_window_supported())),
        }
        if include_logs:
            data["logs"] = list(self.logs)
        return data

    def save(self):
        with self.config_lock:
            app_core.save_config(self.config)

    def save_user(self):
        """A save the user made: first copy cameras.json as it was to a rolling cameras.backup-YYYYMMDD-HHMMSS.json
        (newest 10 kept; an identical copy is not made twice), then save. Automatic saves use save()."""
        try:
            config_backup.write_backup(app_core.config_path())
        except OSError as error:   # a full disk must not block the save itself
            self.log(f"Could not write a configuration backup ({type(error).__name__}).")
        self.save()

    # ---- camera CRUD ------------------------------------------------------
    @staticmethod
    def clean_spec(body, camera_id=None):
        kind = body.get("source_type") or "webpage"
        if kind not in camera.SOURCE_TYPES:
            raise ValueError("Source type must be webpage, window, or display.")
        if kind != "webpage" and platform_compat.linux_runtime():
            raise ValueError(camera.DOCKER_SCREEN_MESSAGE)
        if kind != "webpage":
            return Controller.clean_screen_spec(body, kind, camera_id)
        name = _text(body.get("name"), 100)
        url = str(body.get("url", "")).strip()
        if not name or not url:
            raise ValueError("Name and webpage are both required.")
        url = camera.validate_page_url(url)
        spec = {
            "id": camera_id or str(uuid.uuid4()),
            "name": name,
            "url": url,
            "headless": bool(body.get("headless", False)),
            "view_only": bool(body.get("view_only", False)),
            "dedicated_ip": bool(body.get("dedicated_ip", True)),
        }
        spec.update(auto_refresh.clean_settings(body))   # only keys the form sent; older entries stay as they were
        Controller.add_stream_settings(spec, body, "webpage")
        spec.update(audio.clean_settings(body))   # stored only when audio is on: older entries keep their shape
        return Controller.add_overlays(spec, body)

    @staticmethod
    def add_overlays(spec, body):
        """Overlays are stored only when there are some, so cameras without them keep their old cameras.json shape."""
        cleaned = overlays.clean_overlays(body.get("overlays"))
        if cleaned:
            spec["overlays"] = cleaned
        return spec

    @staticmethod
    def add_stream_settings(spec, body, kind):
        """Validate and store the per-camera resolution / frame rate / fit. Fields the request leaves out are not
        written, so an entry without them keeps the original stream (1280x720; 10 fps webpage, 15 fps screen)."""
        size = camera.clean_resolution(body)
        if size:
            spec["width"], spec["height"] = size
        fps = camera.clean_fps(body, kind)
        if fps is not None:
            spec["fps"] = fps
        fit = camera.clean_fit(body)
        if fit == "fill" and kind != "webpage":
            raise ValueError("Fill (trim the edges) is only available for webpage cameras.")
        if fit:
            spec["fit"] = fit
        if kind == "webpage":
            cropped = crop.clean_crop(body.get("crop"))   # opt-in: stored only when the user saved one
            if cropped:
                spec["crop"] = cropped
            steps = page_actions.clean_actions(body.get("actions"))   # opt-in "after page load" steps
            if steps:
                spec["actions"] = steps

    @staticmethod
    def clean_screen_spec(body, kind, camera_id=None):
        name = _text(body.get("name"), 120)
        if not name:
            raise ValueError("Name is required.")
        spec = {
            "id": camera_id or str(uuid.uuid4()),
            "name": name,
            "source_type": kind,
            "url": "",  # keeps older Browser2ONVIF builds from crashing on this entry
        }
        if kind == "display":
            spec["display_id"] = _positive_int(body.get("display_id"), "display")
            spec["display_name"] = _text(body.get("display_name"), 120) or f"Display {spec['display_id']}"
        else:
            spec["window_id"] = _positive_int(body.get("window_id"), "window")
            spec["app_name"] = _text(body.get("app_name"), 120)
            spec["bundle_id"] = _text(body.get("bundle_id"), 255)
            spec["window_title"] = _text(body.get("window_title"), 300)
            if not spec["app_name"] and not spec["bundle_id"]:
                raise ValueError("Pick an app window.")
        Controller.add_stream_settings(spec, body, kind)
        spec.setdefault("fps", camera.SCREEN_FPS_DEFAULT)
        spec["dedicated_ip"] = bool(body.get("dedicated_ip", True))
        return Controller.add_overlays(spec, body)

    # ---- Mac window / display sources ----
    def _run_helper(self, *args, timeout=15):
        if platform_compat.is_windows():   # Windows: user32 enumeration, no helper binary or permission
            import platform_win
            if args and args[0] == "--request-permission":
                return {"granted": True}, ""
            return platform_win.list_capture_sources(), ""
        helper = camera.screencap_path()
        supported, reason = camera.screencap_supported()
        if not supported:
            return None, reason
        if not helper:
            return None, "The screen capture helper (b2o-screencap) is not installed. Rebuild the app with build_app.sh."
        try:
            result = subprocess.run([helper, *args], capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return None, "The screen capture helper did not answer in time."
        except OSError as error:
            return None, f"Could not run the screen capture helper: {error}"
        lines = [line for line in result.stdout.decode("utf-8", "replace").splitlines() if line.strip()]
        try:
            data = json.loads(lines[-1]) if lines else None
        except json.JSONDecodeError:
            data = None
        if not isinstance(data, dict):
            detail = result.stderr.decode("utf-8", "replace").strip().splitlines()
            return None, (detail[-1] if detail else f"The screen capture helper failed (status {result.returncode}).")
        return data, ""

    def capture_sources(self):
        data, error = self._run_helper("--list")
        if data is None:
            return {"available": False, "permission": False, "displays": [], "windows": [], "error": error}
        displays = []
        for item in (data.get("displays") or [])[:32]:
            if isinstance(item, dict) and isinstance(item.get("id"), int):
                displays.append({
                    "id": item["id"],
                    "name": _text(item.get("name"), 120) or f"Display {item['id']}",
                    "model": _text(item.get("model"), 120),
                    "main": bool(item.get("main")),
                    "width": int(item.get("width") or 0),
                    "height": int(item.get("height") or 0),
                })
        windows = []
        for item in (data.get("windows") or [])[:500]:
            if isinstance(item, dict) and isinstance(item.get("id"), int):
                windows.append({
                    "id": item["id"],
                    "app": _text(item.get("app"), 120),
                    "bundle_id": _text(item.get("bundle_id"), 255),
                    "title": _text(item.get("title"), 300),
                    "width": int(item.get("width") or 0),
                    "height": int(item.get("height") or 0),
                })
        result = {"available": True, "permission": bool(data.get("permission", True)), "displays": displays, "windows": windows}
        if data.get("error"):
            result["error"] = _text(data.get("error"), 300)
        return result

    def request_capture_permission(self):
        data, error = self._run_helper("--request-permission", timeout=30)
        if data is None:
            raise RuntimeError(error)
        granted = bool(data.get("granted"))
        opened = False
        if not granted and sys.platform == "darwin":
            # macOS only shows its prompt once; after that the switch lives in System Settings.
            try:
                subprocess.Popen(["/usr/bin/open", SCREEN_RECORDING_PANE], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                opened = True
            except OSError:
                pass
        self.log("Screen Recording access is on." if granted else
                 "Asked macOS for Screen Recording access. Allow Browser2ONVIF, then quit and reopen the app.")
        return {"granted": granted, "opened_settings": opened}

    def add_camera(self, body):
        spec = self.clean_spec(body)
        with self.lock:
            self.config.setdefault("cameras", []).append(spec)
            self.save_user()
        self.log(f"Added {spec['name']}.")
        return spec

    def update_camera(self, camera_id, body):
        with self.lock:
            spec = self.find(camera_id)
            if not spec:
                raise LookupError("No camera with that id.")
            runtime = self.runtimes.get(camera_id)
            live = bool(runtime and runtime.state in ACTIVE)
            updated = self.clean_spec(body, camera_id)
            if spec.get("assigned_ip"):
                updated["assigned_ip"] = spec["assigned_ip"]   # keep the pinned address across edits
            if live and not self.stream_only_change(spec, updated):
                raise RuntimeError("Stop this camera before changing its source, name or network settings. "
                                   "Resolution, frame rate, fit, crop, overlays, auto-refresh and audio can be changed while it runs.")
            auto_only = live and self.auto_refresh_only_change(spec, updated)
            changed_crop = spec.get("crop") != updated.get("crop")
            changed_actions = spec.get("actions") != updated.get("actions")
            crop_only = bool(live and (changed_crop or changed_actions) and self.crop_only_change(spec, updated)
                             and hasattr(runtime, "apply_actions")
                             and (not changed_crop or getattr(runtime, "can_apply_crop", lambda _spec: False)(updated)))
            cameras = self.config["cameras"]
            for index, item in enumerate(cameras):
                if item["id"] == camera_id:
                    cameras[index] = updated
            self.save_user()
        self.log(f"Saved {updated['name']}.")
        if live and auto_only:
            runtime.apply_auto_refresh(updated)   # auto-refresh settings need no restart: the stream is not touched
        elif crop_only:                           # crop / zoom / page actions: the capture loop picks them up, no restart
            if changed_crop:
                runtime.apply_crop(updated)
            if changed_actions:
                runtime.apply_actions(updated)
        elif live:
            # Resolution / frame rate / fit apply on a clean restart of just this camera (same address and ports).
            self.background(self.restart, updated, name=f"restart-{updated['name']}")
        return updated

    # ---- overlay images ----
    def overlay_assets(self):
        ok, reason = overlays.available()
        return {"assets": overlays.list_assets(), "available": ok, "reason": reason,
                "max_bytes": overlays.ASSET_MAX_BYTES}

    def upload_overlay_asset(self, body):
        data = body.get("data")
        if not isinstance(data, str) or not data:
            raise ValueError("Pick an image to upload.")
        if data.startswith("data:"):
            data = data.partition(",")[2]
        if len(data) > (overlays.ASSET_MAX_BYTES * 4) // 3 + 8:
            raise ValueError(f"Images must be {overlays.ASSET_MAX_BYTES // (1024 * 1024)} MB or smaller.")
        try:
            raw = base64.b64decode(data, validate=True)
        except (ValueError, TypeError):
            raise ValueError("The image data is not valid base64.")
        info = overlays.save_asset(_text(body.get("filename"), 120), raw)
        self.log("Uploaded an overlay image.")
        return info

    def delete_overlay_asset(self, name):
        users = [spec.get("name", "") for spec in self.cameras()
                 if any(o.get("asset") == name for o in overlays.normalize_overlays(spec.get("overlays")))]
        if users:
            raise RuntimeError("This image is used by " + ", ".join(users) + ". Remove it from those overlays first.")
        overlays.delete_asset(name)
        self.log("Deleted an overlay image.")

    STREAM_KEYS = ("width", "height", "fps", "fit", "overlays", "audio", "audio_gain_db", "crop", "actions") + auto_refresh.KEYS

    @staticmethod
    def crop_only_change(old, new):
        """True when the two entries differ only in the crop / zoom / page actions (applied in place on a live camera)."""
        keys = (set(old) | set(new)) - {"crop", "actions"}
        return all(old.get(key) == new.get(key) for key in keys)

    @staticmethod
    def auto_refresh_only_change(old, new):
        """True when the two entries differ only in auto-refresh settings (applied in place on a live camera)."""
        keys = (set(old) | set(new)) - set(auto_refresh.KEYS)
        return all(old.get(key) == new.get(key) for key in keys)

    @staticmethod
    def stream_only_change(old, new):
        """True when the two entries differ only in resolution / frame rate / fit / overlays (safe to apply on a live camera)."""
        keys = (set(old) | set(new)) - set(Controller.STREAM_KEYS)
        return all(old.get(key) == new.get(key) for key in keys)

    def remove_camera(self, camera_id):
        spec = self.find(camera_id)
        if not spec:
            raise LookupError("No camera with that id.")
        self.close_login_window(camera_id)
        self.stop_many([spec])
        with self.lock:
            self.config["cameras"] = [item for item in self.config["cameras"] if item["id"] != camera_id]
            self.runtimes.pop(camera_id, None)
            self.save_user()
        if self.remove_profile(camera_id):
            self.log(f"Deleted the saved browser data for {spec['name']}.")
        self.log(f"Removed {spec['name']}.")

    @staticmethod
    def remove_profile(camera_id):
        """Delete this camera's Chrome profile (cookies, logins). Only ever inside profiles/."""
        if not isinstance(camera_id, str) or not re.fullmatch(r"[0-9a-fA-F-]{8,64}", camera_id):
            return False
        root = os.path.realpath(camera._profiles_root())
        target = os.path.join(root, camera_id)
        if os.path.islink(target):
            try:
                os.unlink(target)  # never follow a link out of profiles/
            except OSError:
                return False
            return True
        real = os.path.realpath(target)
        if real == root or os.path.commonpath([root, real]) != root or not os.path.isdir(real):
            return False
        shutil.rmtree(real, ignore_errors=True)
        return not os.path.exists(real)

    # ---- configuration export / import / backups ----
    def export_config(self, include_secrets=False):
        """(bytes, filename) of the export file. Secrets (the alerts webhook) only when asked for."""
        with self.config_lock:
            document = config_backup.export_config(self.config, include_secrets, updater.get_current_version())
        self.log("Exported the configuration" + (" (with secrets)." if include_secrets else " (secrets left out)."))
        return json.dumps(document, indent=2).encode("utf-8"), config_backup.export_filename()

    def save_export(self, include_secrets=False, folder=None):
        """Desktop web views that cannot download a blob: write the export to ~/Downloads (0600) and return its path."""
        data, filename = self.export_config(include_secrets)
        folder = folder or os.path.expanduser("~/Downloads")
        if not os.path.isdir(folder):
            folder = app_core.support_dir()
        path = os.path.join(folder, filename)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
        return path

    @staticmethod
    def backup_folder():
        return os.path.dirname(app_core.config_path())

    def list_backups(self):
        return {"backups": config_backup.list_backups(self.backup_folder()), "keep": config_backup.MAX_BACKUPS}

    def _import_source(self, body):
        """(data, default mode, label) from an uploaded file ({"data": {...}}) or a backup ({"backup": name})."""
        body = body if isinstance(body, dict) else {}
        if body.get("backup"):
            try:
                return config_backup.read_backup(self.backup_folder(), body["backup"]), "replace", body["backup"]
            except FileNotFoundError as error:
                raise LookupError(str(error)) from None
        data = body.get("data")
        if isinstance(data, str):
            if len(data) > config_backup.MAX_FILE_BYTES:
                raise ValueError("The file is too large.")
            try:
                data = json.loads(data)
            except json.JSONDecodeError:
                raise ValueError("The file is not valid JSON.") from None
        if data is None:
            raise ValueError("Choose a configuration file first.")
        return data, "merge", "the uploaded file"

    def _import_plan(self, body):
        data, default_mode, label = self._import_source(body)
        mode = (body or {}).get("mode") or default_mode
        parsed = config_backup.read_import(data, lambda entry, camera_id: Controller.clean_spec(entry, camera_id))
        ports = None
        if platform_compat.linux_runtime():   # Docker numbers ports by list position
            ports = lambda index: (platform_compat.port_base("onvif", 8100) + index, platform_compat.port_base("rtsp", 8600) + index)
        plan = config_backup.plan_import(self.config, parsed, mode, ports)
        return plan, parsed, label

    def _running_ids(self):
        return {camera_id for camera_id, runtime in self.runtimes.items() if runtime and runtime.state in ACTIVE}

    def import_preview(self, body):
        """What an import / restore would change. Changes nothing."""
        with self.lock:
            plan, parsed, label = self._import_plan(body)
            running = self._running_ids()
        view = config_backup.preview_view(plan)
        view.update({"source": parsed["source"], "label": label, "app_version": parsed["app_version"],
                     "exported_at": parsed["exported_at"], "includes_secrets": parsed["includes_secrets"],
                     "restart": [item["name"] for item in plan["replaced"] if item["id"] in running],
                     "stop": [item["name"] for item in plan["removed"] if item["id"] in running]})
        return view

    def import_apply(self, body):
        """Apply a previewed import after the user confirmed it. The fingerprint from the preview must still match
        (nothing changed meanwhile). The current cameras.json is backed up first."""
        expected = str((body or {}).get("fingerprint") or "")
        with self.lock:
            plan, parsed, label = self._import_plan(body)
            if not expected or expected != plan["fingerprint"]:
                raise RuntimeError("The configuration changed since the preview. Preview the import again.")
            before = {item.get("id"): copy.deepcopy(item) for item in self.cameras()}
            running = self._running_ids()
            with self.config_lock:
                backup, _created = config_backup.write_backup(app_core.config_path())
                feed_before = (self.config.get("update_feed_url"), self.config.get("include_prereleases"))
                self.config.clear()
                self.config.update(plan["config"])
                app_core.save_config(self.config)
        if feed_before != (self.config.get("update_feed_url"), self.config.get("include_prereleases")):
            with self.update_state_lock:
                self.update_result = None
        removed = [before[item["id"]] for item in plan["removed"] if item["id"] in before]
        for spec in removed:
            self.close_login_window(spec["id"])
        changed = [(before[item["id"]], self.find(item["id"])) for item in plan["replaced"] if item["id"] in running]
        stop = [spec for spec in removed if spec["id"] in running]
        self.log(f"Imported the configuration from {label} ({plan['mode']}): {len(plan['added'])} added, "
                 f"{len(plan['replaced'])} replaced, {len(plan['removed'])} removed, {len(plan['skipped'])} skipped. "
                 f"Backup: {backup or 'none (there was no cameras.json yet)'}.")
        self.background(self._after_import, stop, changed, name="import-restart")
        return {"ok": True, "backup": backup, "added": len(plan["added"]), "replaced": len(plan["replaced"]),
                "removed": len(plan["removed"]), "skipped": len(plan["skipped"]),
                "restarting": [new["name"] for _old, new in changed if new], "stopping": [spec["name"] for spec in stop]}

    def _after_import(self, stop, changed):
        """Stop running cameras the import removed; restart running cameras it replaced. A change that only touches
        the stream restarts in place (same address and ports); anything else is a clean stop and start."""
        if stop:
            self.stop_many(stop)
            with self.lock:
                for spec in stop:
                    self.runtimes.pop(spec["id"], None)
        for old, new in changed:
            if not new:
                continue
            if self.stream_only_change(old, new):
                self.restart(new)
            else:
                self.stop_many([old])
                self.start_many([new])

    # ---- start / stop (same logic and port numbering as browser2onvif.py) ----
    def build_expiry(self):
        """Alpha / beta expiry status (release builds never expire). Never raises."""
        try:
            return build_expiry.get_build_expiry_status()
        except Exception:  # a stamp problem must never stop the app: fail open
            return build_expiry.get_build_expiry_status(info_plist=os.devnull)

    def expiry_block(self):
        """The friendly 'build expired' message when cameras may not start, else ''."""
        status = self.build_expiry()
        return status["message"] if status["expired"] else ""

    instance_block = ""   # set by main() when another Browser2ONVIF engine already owns the cameras

    def ensure_can_start(self):
        """Raise RuntimeError (HTTP 409) when this alpha / beta build has expired. Stopping, editing,
        the update routes, /api/state and Settings are never blocked, and cameras.json is never touched."""
        message = self.expiry_block() or self.instance_block
        if message:
            raise RuntimeError(message)

    # ---- sign-in window: this camera's profile in a visible Chrome ----
    def login_window_open(self, camera_id):
        if not hasattr(self, "login_lock"):      # a bare Controller built without __init__ (test harnesses)
            return False
        with self.login_lock:
            entry = self.login_windows.get(camera_id)
            return bool(entry and entry["process"].poll() is None)

    def open_login_window(self, camera_id):
        """Open the camera's own Chrome profile in a normal window so the user can sign in. A running camera is stopped
        first (one Chrome per profile) and started again when the window is closed."""
        spec = self.find(camera_id)
        if not spec:
            raise LookupError("No camera with that id.")
        if camera.source_type(spec) != "webpage":
            raise ValueError("Only webpage cameras have a saved login.")
        supported, reason = camera.login_window_supported()
        if not supported:
            raise RuntimeError(reason)
        if self.login_window_open(camera_id):
            return {"open": True}
        runtime = self.runtimes.get(camera_id)
        was_running = bool(runtime and runtime.state in ("starting", "running", "error"))
        if was_running:
            self.stop_many([spec])
        process = camera.launch_login_window(spec, self.log)
        with self.login_lock:
            self.login_windows[camera_id] = {"process": process, "was_running": was_running}
        self.log(f"Opened the login window for {spec['name']}. Sign in, then close the window"
                 + ("; the camera starts again by itself." if was_running else "."))
        threading.Thread(target=self._watch_login_window, args=(camera_id, process), name="login-window", daemon=True).start()
        return {"open": True, "was_running": was_running}

    def _watch_login_window(self, camera_id, process):
        try:
            process.wait()
        except Exception:  # noqa: BLE001
            pass
        with self.login_lock:
            entry = self.login_windows.get(camera_id)
            if not entry or entry["process"] is not process:
                return
            del self.login_windows[camera_id]
        spec = self.find(camera_id)
        if not spec:
            return
        self.log(f"The login window for {spec['name']} was closed; its sign-in is saved in the camera's profile.")
        if entry["was_running"] and not self.closed:
            try:
                self.start_many([spec])
            except Exception as error:  # noqa: BLE001
                self.log(f"Could not start {spec['name']} again: {error}")

    def close_login_window(self, camera_id):
        with self.login_lock:
            entry = self.login_windows.get(camera_id)
        if entry:
            camera._kill_group(entry["process"])   # SIGTERM first: Chrome exits cleanly and writes the cookies
        return {"open": False}

    def start_many(self, specs):
        message = self.expiry_block() or self.instance_block
        if message:   # also covers start-on-open and any other caller; nothing is started or changed
            self.log(message)
            return
        busy = [spec for spec in specs if self.login_window_open(spec["id"])]
        if busy:   # one Chrome per profile: the camera starts by itself when its login window is closed
            self.log("Close the login window first: " + ", ".join(spec["name"] for spec in busy) + ".")
            specs = [spec for spec in specs if spec not in busy]
            if not specs:
                return
        # start_lock keeps two starts from picking the same free address. The controller lock is
        # only held for quick bookkeeping, so the UI never freezes behind pings or the admin prompt.
        with self.start_lock:
            with self.lock:
                pending = []
                for spec in specs:
                    runtime = self.runtimes.get(spec["id"])
                    if runtime and runtime.state in ACTIVE:
                        continue
                    if runtime and callable(getattr(runtime, "is_alive", None)) and runtime.is_alive():
                        # An "error" camera whose capture keeps retrying still holds its ONVIF / RTSP ports.
                        # Replacing it without stopping it leaked that run and broke the new one with
                        # "[Errno 48] Address already in use". Its IP alias stays for the new run.
                        runtime.stop(self.discovery, release_alias=False)
                    pending.append(spec)
            if not pending:
                return
            iface, primary = netutil.primary_interface()
            assignments = {}
            wanted = [spec for spec in pending if spec.get("dedicated_ip", True)]
            if platform_compat.linux_runtime():
                # Docker / headless Linux: never add host IP aliases. Cameras share one address on their own ports.
                advertised = netutil.advertise_ip()
                primary = advertised or primary
                if wanted and len(self.cameras()) > 1 and platform_compat.is_docker():
                    self.log(platform_compat.DOCKER_IP_HINT)
                wanted = []
            if wanted and primary:
                with self.lock:
                    reserved = self.reserved_addresses({spec["id"] for spec in wanted})
                assignments = netutil.allocate_dedicated(iface, primary, wanted, reserved, self.log)
                if len(assignments) < len(wanted):
                    self.log(f"Not enough reachable addresses. The rest share this {platform_compat.host_label()}'s address.")
                with self.lock:
                    self.pin_addresses(assignments)
            with self.lock:
                order = {item["id"]: index for index, item in enumerate(self.cameras())}
                for spec in pending:
                    ip = assignments.get(spec["id"], primary)
                    owns = spec["id"] in assignments
                    index = order.get(spec["id"], 0)
                    runtime = camera.CameraRuntime(spec, self.log)
                    runtime.onvif_port = platform_compat.port_base("onvif", 8100) + index
                    runtime.rtsp_port = platform_compat.port_base("rtsp", 8600) + index
                    runtime.cdp_port = 9300 + index
                    self.runtimes[spec["id"]] = runtime
                    runtime.start(self.discovery, ip, owns, iface)

    def reserved_addresses(self, starting_ids):
        """Addresses a starting camera must not take: other cameras' pinned IPs and addresses running cameras own."""
        reserved = {spec.get("assigned_ip") for spec in self.cameras()
                    if spec.get("id") not in starting_ids and spec.get("assigned_ip")}
        for camera_id, runtime in self.runtimes.items():
            if camera_id not in starting_ids and runtime.owns_alias and runtime.state in ACTIVE and runtime.advertised_ip:
                reserved.add(runtime.advertised_ip)
        return reserved

    def pin_addresses(self, assignments):
        """Save each dedicated camera's address as assigned_ip in cameras.json so it never drifts across restarts.
        Only a successfully assigned address overwrites a pin; a failed start leaves the old pin alone."""
        changed = False
        for item in self.config.get("cameras", []):
            ip = assignments.get(item.get("id"))
            if ip and item.get("assigned_ip") != ip:
                item["assigned_ip"] = ip
                changed = True
        if changed:
            self.save()   # automatic address pinning: no backup copy
        return changed

    def stop_many(self, specs):
        aliases = {}
        stopped = []
        with self.lock:
            for spec in specs:
                runtime = self.runtimes.get(spec["id"])
                if not runtime:
                    continue
                if runtime.owns_alias and runtime.alias_iface and runtime.advertised_ip:
                    aliases.setdefault(runtime.alias_iface, []).append(runtime.advertised_ip)
                runtime.stop(self.discovery, release_alias=False)
                stopped.append(spec["name"])
        # The administrator prompt can sit open for a long time; do not hold the controller lock for it.
        for iface, addresses in aliases.items():
            ok, message = netutil.remove_aliases(iface, addresses)
            if ok:
                self.log(f"Removed dedicated addresses: {', '.join(addresses)}")
            else:
                self.log(f"Could not remove dedicated addresses {', '.join(addresses)} ({message}). "
                         "They stay pinned in cameras.json and are reused on the next start.")
        for name in stopped:
            self.log(f"{name} stopped.")

    def restart(self, spec):
        """Stop and start one camera, keeping its dedicated IP alias and ports.

        The alias stays on the interface (no admin prompt), and the same runtime
        object is reused so onvif/rtsp/cdp ports are unchanged.
        """
        message = self.expiry_block()
        if message:
            self.log(message)
            return
        with self.lock:
            runtime = self.runtimes.get(spec["id"])
            if not runtime or runtime.state not in ("starting", "running", "error"):
                restart_fresh = True
            else:
                restart_fresh = False
                ip, owns, iface = runtime.advertised_ip, runtime.owns_alias, runtime.alias_iface
                self.log(f"Restarting {spec['name']}.")
                runtime.stop(self.discovery, release_alias=False)
                runtime.apply_spec(spec)   # picks up an edited resolution / frame rate / fit
                runtime.start(self.discovery, ip, owns, iface)
        if restart_fresh:
            self.start_many([spec])

    def clear_logs(self):
        self.logs.clear()
        self.publish("logs_cleared", {})

    def background(self, target, *args, name="ui-task"):
        def run():
            try:
                target(*args)
            except Exception as error:  # keep the server alive, surface it in Logs
                self.log(f"{name} failed: {error}")
        threading.Thread(target=run, name=name, daemon=True).start()

    # ---- settings / UniFi -------------------------------------------------
    def update_settings(self, body):
        login_changed = False
        with self.lock:
            if "start_on_open" in body:
                self.config["start_on_open"] = bool(body["start_on_open"])
            if "open_at_login" in body:
                new = bool(body["open_at_login"])
                login_changed = new != bool(self.config.get("open_at_login"))
                self.config["open_at_login"] = new
            self.save_user()
        if login_changed:
            if platform_compat.linux_runtime():
                self.log("Open at login does not apply here; Docker restarts the container (restart: unless-stopped).")
                return
            app_core.set_login_item(self.config["open_at_login"], self.log)

    def save_alerts(self, body):
        """Save the Alerts section. New keys reach cameras.json only here (when the user presses Save)."""
        values = alerts.clean_settings(body)
        with self.lock:
            merged = {**alerts.settings_from_config(self.config), **values}
            if merged["enabled"] and not merged["webhook_url"]:
                raise ValueError("Add a webhook address before turning alerts on.")
            alerts.apply_settings(self.config, values)
            self.save_user()
        self.log("Saved the alert settings (alerts are " + ("on" if merged["enabled"] else "off") + ").")
        return alerts.settings_from_config(self.config)

    def send_test_alert(self, body):
        """POST one test alert now (to the address in the form when given, else the saved one)."""
        ok, message = self.alerts.send_test(str((body or {}).get("webhook_url") or "").strip() or None)
        return {"ok": ok, "message": message}

    def save_unifi(self, body):
        with self.lock:
            if "host" in body:
                host = str(body.get("host") or "").strip()
                unifi._base(host)  # raises ValueError for anything but an https console address
                self.config["unifi_host"] = host
            if "username" in body:
                self.config["unifi_username"] = str(body.get("username") or "").strip()
            password = str(body.get("password") or "")
            api_key = str(body.get("api_key") or "")
            if password:
                ok, message = unifi.save_secret(unifi.PASSWORD_ACCOUNT, password)
                if not ok:
                    self.log(f"Could not save the UniFi password. {message}")
                    raise RuntimeError(f"Could not save the UniFi password. {message}")
                self.config["unifi_password_saved"] = True
            if api_key:
                ok, message = unifi.save_secret(unifi.API_KEY_ACCOUNT, api_key)
                if not ok:
                    self.log(f"Could not save the UniFi API key. {message}")
                    raise RuntimeError(f"Could not save the UniFi API key. {message}")
                self.config["unifi_api_key_saved"] = True
            self.save_user()
        self.log("Saved the UniFi console address. The password and API key stay in Keychain.")

    def check_unifi(self, body):
        if body:
            self.save_unifi(body)
        host = self.config.get("unifi_host", "")
        username = self.config.get("unifi_username", "")
        password = unifi.load_secret(unifi.PASSWORD_ACCOUNT) if self.config.get("unifi_password_saved") else ""
        api_key = unifi.load_secret(unifi.API_KEY_ACCOUNT) if self.config.get("unifi_api_key_saved") else ""
        message = unifi.check(host, username, password, api_key)
        ok = message.startswith("Connected to ")
        self.unifi_result = {"message": message, "ok": ok, "at": time.time()}
        self.log(message)
        return self.unifi_result

    def _unifi_login(self):
        host = self.config.get("unifi_host", "")
        username = self.config.get("unifi_username", "")
        password = unifi.load_secret(unifi.PASSWORD_ACCOUNT) if self.config.get("unifi_password_saved") else ""
        return host, username, password

    def _adopt_targets(self, only_id=None):
        """Running cameras with their live 'ip:onvif_port' and the ONVIF login Protect must use."""
        user, password, _require = onvif_credentials.effective(self.config)
        if password is None:
            raise RuntimeError("The saved ONVIF password could not be read from the Keychain, so Protect cannot be given it. "
                               "Set the ONVIF password again in Settings.")
        targets = []
        for spec in self.cameras():
            if only_id is not None and spec["id"] != only_id:
                continue
            runtime = self.runtimes.get(spec["id"])
            if not (runtime and runtime.state == "running" and runtime.advertised_ip and runtime.onvif_port):
                continue
            targets.append({"id": spec["id"], "name": spec.get("name") or "Camera",
                            "host": f"{runtime.advertised_ip}:{runtime.onvif_port}",
                            "shared_ip": not runtime.owns_alias, "username": user, "password": password})
        return targets

    ADOPTION_TTL = 30.0

    def adoption_status(self, force=False):
        """Which running cameras UniFi Protect has (read-only), cached ~30 s. Never raises."""
        targets = []
        for spec in self.cameras():
            runtime = self.runtimes.get(spec["id"])
            if runtime and runtime.state == "running" and runtime.advertised_ip and runtime.onvif_port:
                targets.append({"id": spec["id"], "host": f"{runtime.advertised_ip}:{runtime.onvif_port}",
                                "shared_ip": not runtime.owns_alias})
        host, username, password = self._unifi_login()
        configured = bool(str(host or "").strip())
        key = (host, username, tuple((t["id"], t["host"]) for t in targets))
        with self._adoption_lock:
            cached = self._adoption_cache
            if not force and cached and cached[0] == key and time.time() - cached[1] < self.ADOPTION_TTL:
                return cached[2]
            if not targets:
                result = {"ok": True, "reason": "", "cameras": {}, "adopted": 0, "total": 0, "at": time.time()}
            elif not configured:
                result = unifi._status_failure(targets, "No UniFi console is set up. Add one on the NVRs tab to see adoption status.")
            else:
                try:
                    result = unifi.get_adoption_status(host, username, password, targets)
                except Exception as error:  # status is best effort; never break the camera list
                    result = unifi._status_failure(targets, f"Could not check UniFi Protect ({type(error).__name__}).")
            result["configured"] = configured
            self._adoption_cache = (key, time.time(), result)
            return result

    def _forget_adoption_status(self):
        with self._adoption_lock:
            self._adoption_cache = None

    def adopt_unifi_camera(self, camera_id):
        if not any(spec["id"] == camera_id for spec in self.cameras()):
            raise LookupError("That camera no longer exists.")
        targets = self._adopt_targets(camera_id)
        if not targets:
            raise ValueError("Start the camera first so it has a live IP and ONVIF port.")
        target = targets[0]
        host, username, password = self._unifi_login()
        result = unifi.adopt_camera(host, username, password, target["host"], target["username"],
                                    target["password"], target["name"])
        self.log(f"Adopt in Protect, {target['name']} ({target['host']}): {result['message']}")
        self._forget_adoption_status()
        return {"ok": bool(result["ok"]), "already_adopted": bool(result.get("already_adopted")),
                "needs_login": bool(result.get("needs_login")), "message": result["message"], "host": target["host"]}

    def adopt_unifi_all(self):
        targets = self._adopt_targets()
        if not targets:
            raise ValueError("Start at least one camera first.")
        host, username, password = self._unifi_login()
        result = unifi.adopt_many(host, username, password, targets)
        self.log(f"Adopt running cameras in Protect: {result['message']}")
        self._forget_adoption_status()
        self.unifi_result = {"message": result["message"], "ok": bool(result["ok"]), "at": time.time()}
        return {key: result.get(key) for key in ("ok", "adopted", "already_adopted", "failed", "results", "message", "needs_login")}


    def reset_unifi_pin(self, body):
        """Forget the pinned console certificate. Only runs on an explicit request from the UI."""
        host = str((body or {}).get("host") or self.config.get("unifi_host", "")).strip()
        ok, message = unifi.reset_pin(host)
        self.log(message)
        self.unifi_result = {"message": message, "ok": ok, "at": time.time()}
        return self.unifi_result

    # ---- software updates -------------------------------------------------
    def _update_view(self, result):
        """A copy of a check result with 'skipped' filled in from the saved preference."""
        if not result:
            return None
        view = dict(result)
        skipped = str(self.config.get("skipped_version") or "")
        view["skipped"] = bool(skipped) and skipped == str(view.get("latest_version") or "").lstrip("vV")
        return view

    def update_status(self):
        with self.update_state_lock:
            latest = self._update_view(self.update_result)
            download = dict(self.update_download)
        data = updater.settings_from_config(self.config)
        data["last_update_check"] = getattr(self, "last_update_check", 0.0) or data["last_update_check"]   # older builds saved it
        data.update({
            "current_version": updater.get_current_version(),
            "latest": latest,
            "download": download,
            "default_feed_url": updater.DEFAULT_FEED_URL,
        })
        docker = platform_compat.linux_runtime()
        plan = {"mode": "manual", "reason": ""} if docker else updater.self_update_plan()
        data["self_update"] = plan["mode"] == "auto"
        data["self_update_reason"] = plan.get("reason", "")
        data["docker_update"] = (updater.docker_update_info(latest["latest_version"])
                                 if docker and latest and latest.get("latest_version") else None)
        return data

    def check_updates(self, automatic=False):
        """Live check. Always returns a result dict (status 'error' on failure); never raises."""
        with self.update_check_lock:
            with self.lock:
                feed = str(self.config.get("update_feed_url") or "")
                until = self.config.get("updates_until") or None   # future 1-year-updates licence hook
                include = updater.settings_from_config(self.config)["include_prereleases"]
            result = updater.check_for_update(feed, updater.get_current_version(), until, include_prereleases=include)
            if result["status"] != "error":   # kept in memory only: checking never writes cameras.json
                self.last_update_check = float(result["checked_at"])
            new_error = self.update_scheduler.record(result)   # next automatic check: 12 h, or a back-off after errors
            with self.update_state_lock:
                if result["status"] == "error" and automatic and self.update_result and self.update_result.get("status") != "error":
                    pass   # a background failure (offline, rate limit) keeps the last good answer and its banner
                else:
                    self.update_result = result
            view = self._update_view(result)
        if result["status"] == "update_available":
            if not automatic or not view.get("skipped"):
                self.log(f"Update check: version {result['latest_version']} is available.")
        elif result["status"] == "error":
            if not automatic:
                self.log(f"Update check: {result['message']}")
            elif new_error:   # quiet in the background: each distinct problem is logged once
                self.log(f"Automatic update check failed ({new_error}) It tries again later.")
        elif not automatic:
            self.log(f"Update check: {result['message']}")
        self.publish("update", {"latest": view})
        return view

    def auto_check_updates(self):
        """Run a check only when the 12 h scheduler says so. Safe to call at any time."""
        if self.closed:
            return None
        with self.lock:
            enabled = updater.settings_from_config(self.config)["auto_check_updates"]
        return self.check_updates(automatic=True) if self.update_scheduler.due(enabled) else None

    def update_loop(self, stop_event, first_delay=updater.FIRST_CHECK_DELAY, interval=60.0):
        """Background checks: the first one shortly after launch, then every 12 h (UpdateScheduler decides; this loop
        only wakes up every interval seconds to ask). Runs on its own daemon thread, never blocks the UI or cameras."""
        if stop_event.wait(first_delay):
            return
        while not self.closed:
            try:
                self.auto_check_updates()
            except Exception as error:  # offline or odd feed: never disturb the app
                self.log(f"Update check failed ({type(error).__name__}).")
            if stop_event.wait(interval):
                return

    def save_update_settings(self, body):
        values = updater.clean_settings(body)   # raises ValueError first
        with self.lock:
            feed_changed = ("update_feed_url" in values and values["update_feed_url"] != str(self.config.get("update_feed_url") or "")) or (
                "include_prereleases" in values and values["include_prereleases"] != bool(self.config.get("include_prereleases")))
            updater.apply_settings(self.config, values)
            self.save_user()
        if feed_changed:
            with self.update_state_lock:
                self.update_result = None
        return self.update_status()

    def _set_download(self, **fields):
        with self.update_state_lock:
            self.update_download.update(fields)

    def start_update_download(self):
        """Start (or report) the background download + SHA-256 verification into ~/Downloads."""
        if platform_compat.linux_runtime():
            raise RuntimeError(DOCKER_UPDATE_MESSAGE)
        with self.update_state_lock:
            current = dict(self.update_download)
            result = dict(self.update_result) if self.update_result else None
            if current.get("state") == "downloading":
                return current
            if not result or result.get("status") != "update_available":
                raise RuntimeError("Check for updates first.")
            if not result.get("download_url"):
                raise RuntimeError("This release has no installer to download. Use View Release Page instead.")
            if not result.get("macos_compatible", True):
                raise RuntimeError(f"This release needs macOS {result.get('min_macos_version')} or newer.")
            if not result.get("eligible", True):
                raise RuntimeError("This release was published after your update period ended.")
            if (current.get("state") == "done" and current.get("version") == result["latest_version"]
                    and os.path.isfile(current.get("path", ""))):
                return current
            self.update_download = {
                "state": "downloading", "version": result["latest_version"], "bytes": 0, "total": None,
                "percent": 0, "path": "", "sha256": "", "verified": False, "message": "Starting download\u2026",
            }
            state = dict(self.update_download)
        self.background(self._download_update, result, name="update-download")
        return state

    def _download_update(self, result):
        version = result["latest_version"]
        allow_private = updater.is_private_host(updater._host_of(result.get("feed_url")))

        def progress(done, total):
            percent = int(done * 100 / total) if total else 0
            self._set_download(bytes=done, total=total, percent=percent, message="Downloading\u2026")

        try:
            info = updater.download_and_verify_update(
                result["download_url"], result.get("sha256"), updater.default_download_dir(), progress,
                allow_private=allow_private)
        except updater.VerificationError as error:
            self._set_download(state="error", verification_failed=True, message=str(error))
            self.log(f"Update download: {error}")
        except updater.UpdateError as error:
            self._set_download(state="error", message=str(error))
            self.log(f"Update download failed: {error}")
        except Exception as error:
            self._set_download(state="error", message=f"The download failed ({type(error).__name__}).")
            self.log(f"Update download failed ({type(error).__name__}): {error}")
        else:
            message = ("Downloaded and verified (SHA-256 matches)." if info["verified"]
                       else "Downloaded. No checksum was published for this release, so it could not be verified.")
            self._set_download(state="done", path=info["path"], sha256=info["sha256"], verified=info["verified"],
                               bytes=info["size"], total=info["size"], percent=100, message=message)
            self.log(f"Update {version}: {message} Saved to {info['path']}.")
        with self.update_state_lock:
            snapshot = dict(self.update_download)
        self.publish("update_download", {"download": snapshot})

    @staticmethod
    def _launch_open(target):
        if platform_compat.is_windows():   # os.startfile for the installer, the default browser for links
            platform_compat.open_target(target)
            return
        if sys.platform != "darwin":
            raise RuntimeError("Opening files and links from the app is only available on macOS.")
        subprocess.run(["/usr/bin/open", target], timeout=10, check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def open_update(self, body):
        """Open the verified .dmg (only the exact file we downloaded into ~/Downloads) or the release page."""
        body = body or {}
        if platform_compat.linux_runtime():
            raise RuntimeError(DOCKER_UPDATE_MESSAGE)
        target = str(body.get("target") or "dmg")
        if target == "release_page":
            with self.update_state_lock:
                result = dict(self.update_result) if self.update_result else {}
            url = result.get("release_page_url") or ""
            if not url and result and result.get("feed_url") == updater.DEFAULT_FEED_URL:
                url = updater.DEFAULT_RELEASES_PAGE
            if not url:
                raise RuntimeError("There is no release page for this update.")
            allow_private = updater.is_private_host(updater._host_of(result.get("feed_url")))
            try:
                url = updater.validate_https_url(url, allow_private, "release page URL")
            except updater.UpdateError as error:
                raise RuntimeError(str(error))
            self._launch_open(url)
            return {"ok": True, "opened": "release_page"}
        if target != "dmg":
            raise ValueError("target must be 'dmg' or 'release_page'.")
        with self.update_state_lock:
            download = dict(self.update_download)
        path = str(download.get("path") or "")
        if download.get("state") != "done" or not path:
            raise RuntimeError("There is no downloaded update to open. Download it first.")
        if body.get("path") not in (None, "") and body["path"] != path:
            raise ValueError("That is not the downloaded update.")
        real = os.path.realpath(path)
        folder = os.path.realpath(updater.default_download_dir())
        if (os.path.islink(path) or os.path.dirname(real) != folder
                or not real.lower().endswith(platform_compat.installer_extension())
                or not os.path.isfile(real)):
            raise RuntimeError("The downloaded update is no longer in your Downloads folder.")
        digest = hashlib.sha256()
        with open(real, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() != download.get("sha256"):
            raise RuntimeError("The downloaded file changed after it was verified. Download it again.")
        self._launch_open(real)
        return {"ok": True, "opened": "dmg", "verified": bool(download.get("verified"))}

    # ---- hands-free install (macOS .app swap / Windows silent Setup) -------
    BUSY_UPDATE_STATES = ("downloading", "verifying", "installing", "restarting")

    def start_update_install(self):
        """One click: download, verify SHA-256, then swap/run the installer and restart. Docker cannot self-update."""
        if platform_compat.linux_runtime():
            raise RuntimeError(DOCKER_UPDATE_MESSAGE)
        with self.update_state_lock:
            current = dict(self.update_download)
            result = dict(self.update_result) if self.update_result else None
            if current.get("state") in self.BUSY_UPDATE_STATES:
                return current
            if not result or result.get("status") != "update_available":
                raise RuntimeError("Check for updates first.")
            if not result.get("download_url"):
                raise RuntimeError("This release has no installer to download. Use View Release Page instead.")
            if not result.get("macos_compatible", True):
                raise RuntimeError(f"This release needs macOS {result.get('min_macos_version')} or newer.")
            if not result.get("eligible", True):
                raise RuntimeError("This release was published after your update period ended.")
            self.update_download = {
                "state": "downloading", "version": result["latest_version"], "bytes": 0, "total": None,
                "percent": 0, "path": "", "sha256": "", "verified": False,
                "message": "Downloading update\u2026", "install": True,
            }
            state = dict(self.update_download)
        self.background(self._install_update_worker, result, name="update-install")
        return state

    def stop_for_update(self):
        """Release every camera port before the new version starts: stop the cameras (ONVIF / RTSP servers,
        ffmpeg, Chrome, capture helpers) and end anything left over. Never raises."""
        self.log("Stopping cameras before the update.")
        try:
            self.stop_many(self.cameras())
        except Exception as error:
            self.log(f"Stopping cameras for the update: {error}")
        for cleanup in (camera.kill_orphan_capture_helpers, camera.kill_orphan_encoders):
            try:
                cleanup(self.log)
            except Exception:
                pass

    def _install_update_worker(self, result):
        work_dir = None
        try:
            version = result["latest_version"]
            allow_private = updater.is_private_host(updater._host_of(result.get("feed_url")))

            def progress(done, total):
                self._set_download(bytes=done, total=total, percent=int(done * 100 / total) if total else 0,
                                   message="Downloading update\u2026")

            try:
                info = updater.download_and_verify_update(
                    result["download_url"], result.get("sha256"), updater.default_download_dir(), progress,
                    allow_private=allow_private)
            except updater.VerificationError as error:
                self._set_download(state="error", verification_failed=True, message=str(error))
                self.log(f"Update download: {error}")
                return
            done = dict(path=info["path"], sha256=info["sha256"], verified=info["verified"], bytes=info["size"],
                        total=info["size"], percent=100)
            if not info["verified"]:   # never install an unverified file automatically
                self._set_download(state="done", message="No checksum was published for this release, so it was not "
                                   "installed automatically. The installer was opened instead.", **done)
                self._launch_open(info["path"])
                return
            self._set_download(state="verifying", message="Verifying checksum\u2026", **done)
            plan = updater.self_update_plan()
            if plan["mode"] != "auto":
                self._set_download(state="done", message=(plan["reason"] + " The verified installer was opened.").strip(),
                                   **done)
                self._launch_open(info["path"])
                return
            self._set_download(state="installing", message="Installing update\u2026")
            work_dir = tempfile.mkdtemp(prefix="b2o-update-")   # private (0700) staging area
            staged = updater.stage_verified_file(info["path"], info["sha256"], work_dir,
                                                 os.path.basename(info["path"]))   # re-hashed while copying
            log_dir = platform_compat.logs_dir_path()
            os.makedirs(log_dir, mode=0o700, exist_ok=True)
            log_path = os.path.join(log_dir, "update-helper.log")
            ppid = os.getppid()
            if platform_compat.is_windows():
                self.stop_for_update()
                updater.launch_windows_installer(staged, ppid if ppid > 1 else os.getpid(), log_path)
                work_dir = None   # the installer reads the staged copy; Windows temp cleanup removes it later
            else:
                pids = [os.getpid()]
                if ppid > 1 and self._parent_is_app_shell(plan["target"]):
                    pids.append(ppid)
                helper = updater.launch_self_update(staged, plan["target"], pids, work_dir, log_path)
                status = updater.read_helper_status(helper["status_file"])
                if status != "ready":
                    reason = status.split(":", 1)[-1].strip() or "unknown error"
                    self._set_download(state="error", message="Update not installed: " + reason + ". Nothing was changed.")
                    self.log(f"Update {version} not installed: {reason}")
                    return
                work_dir = None   # the helper owns (and cleans up) its files from here
                self.stop_for_update()
            self._set_download(state="restarting", message="Installing & restarting\u2026")
            with self.update_state_lock:
                snapshot = dict(self.update_download)
            self.publish("update_download", {"download": snapshot})
            self.log(f"Update {version}: verified; installing and restarting.")
            self._request_app_quit()
        except Exception as error:   # never crash the running app over an update problem
            self._set_download(state="error", message=str(error) if isinstance(error, updater.UpdateError)
                               else f"The update could not be installed ({type(error).__name__}).")
            self.log(f"Update install failed ({type(error).__name__}): {error}")
        finally:
            if work_dir:
                shutil.rmtree(work_dir, ignore_errors=True)

    @staticmethod
    def _parent_is_app_shell(target):
        """True when our parent process is the native shell inside this .app (so it should quit too)."""
        try:
            out = subprocess.run(["/bin/ps", "-p", str(os.getppid()), "-o", "command="], capture_output=True,
                                 text=True, timeout=5).stdout
            return bool(target) and os.path.join(target, "Contents", "MacOS") in out
        except Exception:
            return False

    def _request_app_quit(self):
        """Quit cleanly so the helper/installer can replace the files. macOS: the native shell quits on this stdout
        line (it stops cameras via /api/shutdown); Windows: stop cameras and exit (the launcher exits with us)."""
        def stop():
            _shutdown(self, getattr(Handler, "httpd", None))

        if platform_compat.is_windows():
            timer = threading.Timer(1.0, stop)
        else:
            print("B2O_QUIT_FOR_UPDATE", flush=True)
            timer = threading.Timer(15.0, stop)   # fallback if the shell did not react
        timer.daemon = True
        timer.start()

    # ---- ONVIF camera credentials -----------------------------------------
    def apply_onvif_credentials(self):
        """Load the saved ONVIF credentials into the live ONVIF servers (admin / admin when none are saved)."""
        try:
            readable = onvif_credentials.apply_to_live(self.config)
        except Exception as error:  # never stop the app opening over this
            onvif_credentials.CURRENT.set(
                onvif_credentials.settings_from_config(self.config)["username"], None,
                bool(self.config.get("onvif_require_auth")))
            self.log(f"Could not read the saved ONVIF password from Keychain ({type(error).__name__}).")
            return False
        if not readable:
            self.log("The saved ONVIF password could not be read from Keychain. Set it again in Settings.")
        return readable

    def onvif_credentials_view(self):
        return onvif_credentials.settings_from_config(self.config)

    def save_onvif_credentials(self, body):
        """Save the ONVIF user name / password / require-auth flag and apply them to running cameras at once.

        The password goes to the Keychain only. "admin" or reset_default clears the custom password.
        A blank or missing password keeps the saved one. Nothing is changed if validation or the Keychain fails.
        """
        body = body if isinstance(body, dict) else {}
        reset = bool(body.get("reset_default"))
        with self.lock:
            current = onvif_credentials.settings_from_config(self.config)
            username = current["username"]
            new_password = None   # None keep, "" clear, text set
            if reset:
                username, new_password = onvif_credentials.DEFAULT_USERNAME, ""
            else:
                if "username" in body:
                    username = onvif_credentials.clean_username(body.get("username"))
                typed = body.get("password")
                if typed is not None and str(typed) != "":
                    typed = onvif_credentials.clean_password(typed)
                    new_password = "" if typed == onvif_credentials.DEFAULT_PASSWORD else typed
            require_auth = bool(body["require_auth"]) if "require_auth" in body else current["require_auth"]
            saved = current["has_custom_password"]
            if new_password:
                ok, message = self._keychain(onvif_credentials.save_password, new_password)
                if not ok:
                    self.log(f"Could not save the ONVIF password. {message}")
                    raise RuntimeError(f"Could not save the ONVIF password. {message}")
                saved = True
            elif new_password == "" and saved:
                ok, message = self._keychain(onvif_credentials.save_password, "")
                if not ok:
                    raise RuntimeError(f"Could not remove the saved ONVIF password. {message}")
                saved = False
            self.config["onvif_username"] = username
            self.config["onvif_require_auth"] = require_auth
            self.config["onvif_password_saved"] = saved
            self.save_user()
            fresh = new_password if new_password else None
            onvif_credentials.apply_to_live(self.config, (lambda: fresh) if fresh else None)
        self.log(
            f"Saved the ONVIF credentials (user name {username}, "
            f"{'custom password in Keychain' if saved else 'default password'}, "
            f"authentication {'required' if require_auth else 'optional'})."
        )
        self.publish("state", self.state())
        return self.onvif_credentials_view()

    @staticmethod
    def _keychain(action, secret):
        try:
            return action(secret)
        except OSError:
            return False, f"The {platform_compat.secret_store_name()} is not available."

    # ---- NVR integrations (Blue Iris + generic ONVIF/RTSP) ----------------
    def blueiris_config(self):
        return nvr_integrations.settings_from_config(self.config)

    def save_blueiris(self, body):
        """Save the non-secret Blue Iris settings; the password goes to the Keychain, never to the settings file."""
        password = str((body or {}).get("password") or "")
        clear = bool((body or {}).get("clear_password"))
        with self.lock:
            values = nvr_integrations.clean_settings(body, self.blueiris_config())  # raises ValueError first
            if password:
                ok, message = nvr_integrations.save_password(password)
                if not ok:
                    self.log(f"Could not save the Blue Iris password. {message}")
                    raise RuntimeError(f"Could not save the Blue Iris password. {message}")
                self.config["blueiris_password_saved"] = True
            elif clear:
                ok, message = nvr_integrations.save_password("")
                if not ok:
                    raise RuntimeError(f"Could not remove the Blue Iris password. {message}")
                self.config["blueiris_password_saved"] = False
            nvr_integrations.apply_settings(self.config, values)
            self.save_user()
        self.log("Saved the Blue Iris settings. The password stays in Keychain.")
        return self.blueiris_config()

    def nvr_camera_infos(self):
        """Per-camera facts the NVR presets need (address only while the camera is running)."""
        infos = []
        for item in self.state()["cameras"]:
            infos.append({
                "id": item["id"],
                "name": item["name"],
                "ip": item["ip"],
                "onvif_port": item["ports"]["onvif"],
                "rtsp_port": item["ports"]["rtsp"],
                "width": item["width"],
                "height": item["height"],
                "fps": item["fps"],
            })
        return infos

    def nvr_configs(self, selector=""):
        return {"cameras": nvr_integrations.build_configs(
            self.nvr_camera_infos(), selector, onvif_credentials.preset_view(self.config))}

    def check_blueiris(self, body):
        """Test a Blue Iris login. Typed values win over saved ones; nothing is saved by a test."""
        body = body if isinstance(body, dict) else {}
        saved = self.blueiris_config()
        values = nvr_integrations.clean_settings(body, saved)
        if not values["host"]:
            raise ValueError("Enter the Blue Iris address first, for example 192.168.1.50:81.")
        if not values["username"]:
            raise ValueError("Enter the Blue Iris user name first.")
        password = str(body.get("password") or "")
        if not password and saved["has_password"]:
            password = nvr_integrations.load_password()
        result = nvr_integrations.test_connection(
            values["host"], values["username"], password, values["use_https"], values["verify_tls"]
        )
        password = ""
        if result["ok"]:
            infos = self.nvr_camera_infos()
            result["matches"] = nvr_integrations.match_cameras(result["cameras"], infos)
            result["unmatched"] = [i["id"] for i in infos if i["id"] not in {m["camera_id"] for m in result["matches"]}]
        else:
            result["matches"] = []
            result["unmatched"] = []
        result["at"] = time.time()
        self.log(f"Blue Iris: {result['message']}")
        return result

    # ---- lifecycle --------------------------------------------------------
    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            for camera_id in list(getattr(self, "login_windows", {})):
                self.close_login_window(camera_id)
            self.stop_many(self.cameras())
        finally:
            try:
                self.discovery.stop()
            except Exception:
                pass
            camera.kill_orphan_profile_chrome(self.log)
            camera.kill_orphan_capture_helpers(self.log)
            try:
                camera.kill_orphan_encoders(self.log)
            except Exception:
                pass
            self._close_log()

    def state_pump(self, stop_event):
        """Publish state when it changes (ignoring the ever-growing frame counter), plus a slow heartbeat."""
        last = None
        last_sent = 0.0
        while not stop_event.wait(2.0):
            snapshot = self.state()
            comparable = {**snapshot, "cameras": [{k: v for k, v in item.items() if k != "frames"} for item in snapshot["cameras"]]}
            encoded = json.dumps(comparable, sort_keys=True)
            now = time.monotonic()
            if encoded != last or now - last_sent >= STATE_HEARTBEAT:
                last = encoded
                last_sent = now
                self.publish("state", snapshot)


class Handler(BaseHTTPRequestHandler):
    server_version = "Browser2ONVIF"
    protocol_version = "HTTP/1.1"
    controller = None  # set in main()
    token = ""
    httpd = None
    port = 0
    timeout = REQUEST_TIMEOUT
    remote = False          # Docker only: LAN clients allowed (still token / password protected)
    password = ""           # Docker only: optional HTTP Basic password (B2O_UI_PASSWORD)
    username = "admin"
    allowed_hosts = ()      # Docker only: extra host names from B2O_UI_ALLOWED_HOSTS ("*" = any)
    _failures = {}
    _failures_lock = threading.Lock()

    def log_message(self, fmt, *args):  # keep stdout clean for the handshake
        return

    # ---- helpers ----
    def _authorized(self, query):
        supplied = self.headers.get("X-Auth-Token") or (query.get("token") or [""])[0]
        if bool(supplied) and bool(self.token) and hmac.compare_digest(supplied.encode(), self.token.encode()):
            return True
        return self._basic_ok()

    def _basic_ok(self):
        """Docker only: HTTP Basic with B2O_UI_PASSWORD. Never used on macOS / Windows."""
        if not (self.remote and self.password):
            return False
        header = self.headers.get("Authorization") or ""
        if not header[:6].lower() == "basic ":
            return False
        try:
            user, _, typed = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8").partition(":")
        except (ValueError, UnicodeDecodeError):
            return False
        user_ok = hmac.compare_digest(user.encode(), self.username.encode())
        pass_ok = hmac.compare_digest(typed.encode(), self.password.encode())
        return user_ok and pass_ok

    def _client(self):
        return (self.client_address or ("?",))[0]

    def _throttled(self):
        if not self.remote:
            return False
        now = time.monotonic()
        with self._failures_lock:
            recent = [t for t in self._failures.get(self._client(), []) if now - t < AUTH_FAIL_WINDOW]
            self._failures[self._client()] = recent
            return len(recent) >= AUTH_FAIL_LIMIT

    def _note_failure(self):
        if not self.remote:
            return
        with self._failures_lock:
            if len(self._failures) > 4096:
                self._failures.clear()
            self._failures.setdefault(self._client(), []).append(time.monotonic())

    def _deny(self):
        """401 for a missing / wrong token (and, in Docker, count it towards the per-address throttle)."""
        self._note_failure()
        extra = {"WWW-Authenticate": 'Basic realm="Browser2ONVIF", charset="UTF-8"'} if (self.remote and self.password) else None
        body = json.dumps({"error": "Missing or wrong token."}).encode()
        return self._send(401, body, extra=extra)

    def _send(self, status, body=b"", content_type="application/json", extra=None):
        self.send_response(status)
        if body or status not in (204, 304):
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, payload):
        self._send(status, json.dumps(payload).encode())

    def _error(self, status, message):
        self._json(status, {"error": message})

    def _body(self, limit=1_000_000):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("Invalid Content-Length.")
        if length <= 0:
            return {}
        if length > limit:
            raise ValueError("Request body too large.")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("Body must be JSON.")
        if not isinstance(data, dict):
            raise ValueError("Body must be a JSON object.")
        return data

    def _host_ok(self):
        """DNS-rebinding defence: only our own loopback name:port is a valid Host."""
        host = (self.headers.get("Host") or "").strip().lower()
        if self.remote:
            return lan_host_ok(host, self.allowed_hosts)
        allowed = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"} if self.port else None
        if allowed is None:  # not started through main() (unit tests): accept loopback hosts on any port
            return bool(re.fullmatch(r"(127\.0\.0\.1|localhost):[0-9]{1,5}", host))
        return host in allowed

    def _same_origin(self):
        """No Origin (same-origin GET, curl) is fine; a present Origin must be exactly this server."""
        site = (self.headers.get("Sec-Fetch-Site") or "").lower()
        if site == "cross-site":
            return False
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        host = (self.headers.get("Host") or "").strip().lower()
        if self.remote:   # Docker behind an HTTPS reverse proxy keeps the Host header
            return origin.strip().lower() in (f"http://{host}", f"https://{host}")
        return origin.strip().lower() == f"http://{host}"

    def _guard(self):
        """Host and Origin checks for every request. True when the request may continue."""
        if not self._host_ok():
            self._error(403, "Bad host.")
            return False
        if not self._same_origin():
            self._error(403, "Cross-origin requests are not allowed.")
            return False
        return True

    # ---- GET ----
    def do_GET(self):
        if not self._guard():
            return None
        parsed = urlparse(self.path)
        path, query = parsed.path, parse_qs(parsed.query)
        if path in ("/api/health", "/health"):   # Docker HEALTHCHECK: no token, nothing private
            return self._json(200, {"status": "ok", "version": updater.get_current_version(),
                                    "closed": bool(self.controller and self.controller.closed)})
        if self._throttled():
            return self._error(429, "Too many failed sign-in attempts. Wait a few minutes and try again.")
        if not path.startswith("/api/"):
            if self.remote and self.password and not self._authorized(query):
                return self._deny()
            return self._static(path)
        if path == "/api/session":   # Docker only: a signed-in (Basic) browser gets the API token once
            if not self.remote:
                return self._error(404, "Not found.")
            if not self._authorized(query):
                self._note_failure()
                return self._error(401, "Missing or wrong token.")
            return self._json(200, {"token": self.token})
        if not self._authorized(query):
            return self._deny()
        ctl = self.controller
        if path == "/api/state":
            return self._json(200, ctl.state(include_logs=True))
        if path == "/api/events":
            return self._events()
        if path == "/api/capture/sources":
            return self._json(200, ctl.capture_sources())
        if path == "/api/ui-state":   # remembered open-screen settings (view, tabs, theme...); never 500s
            return self._json(200, ui_state.load(app_core.support_dir()))
        if path == "/api/nvr/blueiris/config":
            return self._json(200, ctl.blueiris_config())
        if path == "/api/settings/onvif-credentials":
            return self._json(200, ctl.onvif_credentials_view())
        if path == "/api/updates/status":
            return self._json(200, ctl.update_status())
        if path == "/api/diagnostics":   # scrubbed, non-sensitive summary + pre-filled GitHub issue link
            return self._json(200, diagnostics.summary(ctl))
        if path == "/api/diagnostics/export":   # scrubbed .zip; generated locally, never sent anywhere
            data, filename = diagnostics.build_diagnostics_zip(ctl)
            return self._send(200, data, "application/zip",
                              extra={"Content-Disposition": f'attachment; filename="{filename}"'})
        if path == "/api/config/export":   # the export file; secrets only with ?secrets=1
            data, filename = ctl.export_config(query.get("secrets") == ["1"])
            return self._send(200, data, "application/json",
                              extra={"Content-Disposition": f'attachment; filename="{filename}"'})
        if path == "/api/config/backups":
            return self._json(200, ctl.list_backups())
        if path == "/api/build-info":
            info = dict(ctl.build_expiry())
            info["version"] = updater.get_current_version()
            return self._json(200, info)
        if path == "/api/unifi/adoption-status":   # read-only, cached ~30 s; ?refresh=1 skips the cache
            return self._json(200, ctl.adoption_status(force=query.get("refresh") == ["1"]))
        if path == "/api/nvr/configs":
            try:
                return self._json(200, ctl.nvr_configs((query.get("camera") or [""])[0]))
            except LookupError as error:
                return self._error(404, str(error))
        if path == "/api/overlays/assets":
            return self._json(200, ctl.overlay_assets())
        match = OVERLAY_ASSET_PATH.match(path)
        if match:
            try:
                data, content_type = overlays.read_asset(unquote(match.group(1)))
            except ValueError as error:
                return self._error(400, str(error))
            except LookupError as error:
                return self._error(404, str(error))
            return self._send(200, data, content_type)
        match = CAMERA_PATH.match(path)
        if match and match.group(2) == "snapshot":
            if not ctl.find(match.group(1)):
                return self._error(404, "No camera with that id.")
            runtime = ctl.runtimes.get(match.group(1))
            running = bool(runtime and runtime.state == "running")
            if query.get("full") == ["1"]:   # the whole page, for the crop "pick region" preview
                ask = getattr(runtime, "request_full_frame", None) if running else None
                frame = ask() if ask else b""
                if not frame:
                    return self._error(404, "No live frame yet. Start the camera to pick a region on its picture.")
                return self._send(200, frame, "image/jpeg")
            if query.get("raw") == ["1"]:   # the clean frame (no overlays) the Overlays editor draws behind its preview
                frame = (getattr(runtime, "raw_jpeg", b"") or getattr(runtime, "latest_jpeg", b"")) if running else b""
                if not frame:
                    return self._error(404, "No live frame yet.")
                return self._send(200, frame, "image/jpeg")
            frame = (getattr(runtime, "latest_output", b"") or runtime.latest_jpeg) if running else b""
            if not frame:
                return self._send(204)
            return self._send(200, frame, "image/jpeg")
        return self._error(404, "Not found.")

    def do_HEAD(self):
        self.do_GET()

    def _static(self, path):
        entry = STATIC.get(path)
        if not entry:
            return self._error(404, "Not found.")
        filename, content_type = entry
        try:
            with open(os.path.join(UI_DIR, filename), "rb") as handle:
                body = handle.read()
        except OSError:
            return self._error(404, "Not found.")
        extra = {
            "Content-Security-Policy": "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; frame-ancestors 'none'",
            "Referrer-Policy": "no-referrer",
        }
        self._send(200, body, content_type, extra)

    def _events(self):
        ctl = self.controller
        target = ctl.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.close_connection = True
            first = f"retry: 2000\nevent: state\ndata: {json.dumps(ctl.state())}\n\n".encode()
            self.wfile.write(first)
            self.wfile.flush()
            while not ctl.closed:
                try:
                    message = target.get(timeout=15)
                except queue.Empty:
                    message = b": keep-alive\n\n"
                self.wfile.write(message)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            ctl.unsubscribe(target)

    # ---- mutating verbs ----
    def _mutating(self, handler):
        if not self._guard():
            return None
        parsed = urlparse(self.path)
        if self._throttled():
            return self._error(429, "Too many failed sign-in attempts. Wait a few minutes and try again.")
        if not self._authorized(parse_qs(parsed.query)):
            return self._deny()
        try:
            body = self._body(OVERLAY_UPLOAD_LIMIT if parsed.path == "/api/overlays/assets" else 1_000_000)
            return handler(parsed.path, body)
        except ValueError as error:
            return self._error(400, str(error))
        except LookupError as error:
            return self._error(404, str(error))
        except RuntimeError as error:
            return self._error(409, str(error))
        except Exception as error:  # never kill the server on one bad request
            self.controller.log(f"UI request failed ({type(error).__name__}): {error}")
            return self._error(500, "Something went wrong. See the log for details.")

    def do_POST(self):
        self._mutating(self._post)

    def do_PUT(self):
        self._mutating(self._put)

    def do_DELETE(self):
        self._mutating(self._delete)

    def _post(self, path, body):
        ctl = self.controller
        if path == "/api/cameras":
            return self._json(201, ctl.add_camera(body))
        if path == "/api/overlays/assets":
            return self._json(201, ctl.upload_overlay_asset(body))
        if path == "/api/cameras/start-all":
            ctl.ensure_can_start()
            ctl.background(ctl.start_many, ctl.cameras(), name="start-all")
            return self._json(200, {"ok": True})
        if path == "/api/cameras/stop-all":
            ctl.background(ctl.stop_many, ctl.cameras(), name="stop-all")
            return self._json(200, {"ok": True})
        if path == "/api/ui-state":
            return self._json(200, ui_state.save(app_core.support_dir(), body))
        if path == "/api/settings":
            ctl.update_settings(body)
            return self._json(200, ctl.state()["settings"])
        if path == "/api/settings/onvif-credentials":
            return self._json(200, ctl.save_onvif_credentials(body))
        if path == "/api/alerts/save":
            return self._json(200, ctl.save_alerts(body))
        if path == "/api/alerts/test":
            return self._json(200, ctl.send_test_alert(body))
        if path == "/api/unifi/save":
            ctl.save_unifi(body)
            return self._json(200, ctl.state()["unifi"])
        if path == "/api/unifi/check":
            return self._json(200, ctl.check_unifi(body))
        if path == "/api/unifi/reset-pin":
            return self._json(200, ctl.reset_unifi_pin(body))
        if path == "/api/unifi/adopt-all":
            return self._json(200, ctl.adopt_unifi_all())
        match = ADOPT_CAMERA_PATH.match(path)
        if match:
            return self._json(200, ctl.adopt_unifi_camera(match.group(1)))
        if path == "/api/nvr/blueiris/config":
            return self._json(200, ctl.save_blueiris(body))
        if path == "/api/nvr/blueiris/test":
            return self._json(200, ctl.check_blueiris(body))
        if path == "/api/capture/request-permission":
            return self._json(200, ctl.request_capture_permission())
        if path == "/api/updates/check":
            return self._json(200, ctl.check_updates())
        if path == "/api/updates/settings":
            return self._json(200, ctl.save_update_settings(body))
        if path == "/api/updates/download":
            return self._json(200, ctl.start_update_download())
        if path == "/api/updates/open":
            return self._json(200, ctl.open_update(body))
        if path == "/api/updates/install":
            return self._json(200, ctl.start_update_install())
        if path == "/api/diagnostics/save":   # desktop web views that cannot download a blob: save to ~/Downloads
            if platform_compat.linux_runtime():
                raise ValueError("Use Download Diagnostics in the browser; this server has no Downloads folder.")
            return self._json(200, {"path": diagnostics.save_diagnostics_zip(ctl)})
        if path == "/api/config/export/save":   # the native macOS window cannot download a blob: save to ~/Downloads
            if platform_compat.linux_runtime():
                raise ValueError("Use Export in the browser; this server has no Downloads folder.")
            return self._json(200, {"path": ctl.save_export(bool((body or {}).get("secrets")))})
        if path == "/api/config/import/preview":
            return self._json(200, ctl.import_preview(body))
        if path == "/api/config/import/apply":
            return self._json(200, ctl.import_apply(body))
        if path == "/api/logs/clear":
            ctl.clear_logs()
            return self._json(200, {"ok": True})
        if path == "/api/shutdown":
            self._json(200, {"ok": True})
            threading.Thread(target=_shutdown, args=(ctl, self.httpd), name="shutdown", daemon=True).start()
            return None
        match = CAMERA_PATH.match(path)
        if match and match.group(2) == "login":
            action = str(body.get("action") or "open") if isinstance(body, dict) else "open"
            if action not in ("open", "close"):
                raise ValueError("action must be 'open' or 'close'.")
            return self._json(200, ctl.close_login_window(match.group(1)) if action == "close" else ctl.open_login_window(match.group(1)))
        if match and match.group(2) in ("start", "stop", "restart"):
            spec = ctl.find(match.group(1))
            if not spec:
                raise LookupError("No camera with that id.")
            action = match.group(2)
            if action in ("start", "restart"):
                ctl.ensure_can_start()
            if action == "restart":
                ctl.background(ctl.restart, spec, name=f"restart-{spec['name']}")
            else:
                work = ctl.start_many if action == "start" else ctl.stop_many
                ctl.background(work, [spec], name=f"{action}-{spec['name']}")
            return self._json(200, {"ok": True})
        return self._error(404, "Not found.")

    def _put(self, path, body):
        if path == "/api/ui-state":   # partial merge patch; unknown keys / bad values are dropped, null forgets a key
            return self._json(200, ui_state.save(app_core.support_dir(), body))
        match = CAMERA_PATH.match(path)
        if match and not match.group(2):
            return self._json(200, self.controller.update_camera(match.group(1), body))
        return self._error(404, "Not found.")

    def _delete(self, path, body):
        match = OVERLAY_ASSET_PATH.match(path)
        if match:
            self.controller.delete_overlay_asset(unquote(match.group(1)))
            return self._json(200, {"ok": True})
        match = CAMERA_PATH.match(path)
        if match and not match.group(2):
            self.controller.remove_camera(match.group(1))
            return self._json(200, {"ok": True})
        return self._error(404, "Not found.")


def lan_host_ok(host, allowed_hosts=()):
    """Docker Host check: IP literals, localhost, single-label and local-suffix names (any port), plus names in
    B2O_UI_ALLOWED_HOSTS. A public DNS name, which is what a DNS-rebinding attack needs, is refused unless listed."""
    if not host or len(host) > 255 or any(ch.isspace() for ch in host):
        return False
    if host.startswith("["):
        name, _, rest = host[1:].partition("]")
        if rest and not re.fullmatch(r":[0-9]{1,5}", rest):
            return False
    else:
        name, _, port = host.rpartition(":") if host.count(":") == 1 else (host, "", "")
        if port and not port.isdigit():
            return False
    name = name.rstrip(".")
    if "*" in allowed_hosts or name in allowed_hosts:
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    if not re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,62})(\.[a-z0-9]([a-z0-9-]{0,62}))*", name):
        return False
    return name == "localhost" or "." not in name or name.endswith(LOCAL_SUFFIXES)


def claim_instance(controller, wait=20.0, lock_factory=None):
    """Take the single-instance lock (waiting for a previous run that is still shutting down, e.g. right after
    Update Now), then end anything an earlier run left holding camera ports. Without the lock, cameras stay off."""
    path = os.path.join(app_core.support_dir(), "instance.lock")
    instance = (lock_factory or process_guard.InstanceLock)(path)
    if not instance.acquire(wait=wait):
        holder = instance.holder_pid()
        controller.instance_block = ("Another Browser2ONVIF is already running"
                                     + (f" (PID {holder})" if holder else "")
                                     + ", so cameras were not started here. Quit the other copy, then reopen this one.")
        controller.log(controller.instance_block)
        return instance
    for cleanup in (camera.kill_stale_engines, camera.kill_orphan_encoders):
        try:
            cleanup(controller.log)
        except Exception as error:   # cleanup trouble must never stop the app
            controller.log(f"Cleanup of an earlier run failed: {error}")
    return instance


def _shutdown(controller, httpd):
    try:
        controller.close()
    finally:
        httpd.shutdown()


def _install_shutdown_handlers(controller, httpd):
    """SIGTERM / SIGINT / SIGHUP tear everything down (Chrome, helper, ffmpeg, IP aliases) cleanly."""
    started = threading.Event()

    def handle(signum, frame):
        if started.is_set():
            return
        started.set()
        controller.log(f"Received signal {signum}; shutting down.")
        threading.Thread(target=_shutdown, args=(controller, httpd), name="signal-shutdown", daemon=True).start()

    for name in ("SIGTERM", "SIGINT", "SIGHUP"):
        try:
            signal.signal(getattr(signal, name), handle)
        except (ValueError, OSError, AttributeError):
            pass  # not the main thread, or not available on this platform
    return handle


def _parent_alive(pid):
    """Windows never re-parents an orphan, so ask whether the launcher process is still running."""
    import platform_win
    return platform_win.pid_alive(pid)


def _watch_parent(controller, httpd, parent_pid, interval=2.0):
    """Shut down if the macOS shell that launched us dies without a clean Quit (we get re-parented)."""
    def run():
        while not controller.closed:
            time.sleep(interval)
            if os.getppid() != parent_pid or (platform_compat.is_windows() and not _parent_alive(parent_pid)):
                controller.log("The Browser2ONVIF window process is gone; shutting down.")
                _shutdown(controller, httpd)
                return

    thread = threading.Thread(target=run, name="parent-watchdog", daemon=True)
    thread.start()
    return thread


def main(argv=None):
    parser = argparse.ArgumentParser(description="Browser2ONVIF web UI server")
    parser.add_argument("--browser", action="store_true", help="open the UI in the default browser")
    parser.add_argument("--port", type=int, default=0, help="port on 127.0.0.1 (default: ephemeral; 8090 headless)")
    parser.add_argument("--headless", action="store_true",
                        help="Docker / headless Linux: run in the foreground with no window and no handshake line")
    parser.add_argument("--no-autostart", action="store_true", help="ignore start_on_open for this run")
    parser.add_argument("--exit-with-parent", action="store_true",
                        help="shut down (and clean up) if the launching process dies; used by the macOS app")
    args = parser.parse_args(argv)
    os.umask(0o077)  # everything we create (config, logs, Chrome profiles) is private to this user
    if args.headless and platform_compat.is_linux():
        platform_compat.HEADLESS = True
    headless = platform_compat.linux_runtime()
    remote = platform_compat.is_docker()
    host, wanted_port = resolve_ui_bind(args.port)
    Controller.echo_stdout = headless

    controller = Controller()
    if remote:
        token, token_source = load_ui_token()
        Handler.password = _env_secret("B2O_UI_PASSWORD")
        Handler.username = (os.environ.get("B2O_UI_USERNAME") or "admin").strip() or "admin"
        Handler.allowed_hosts = tuple(name.strip().lower().rstrip(".") for name in
                                      (os.environ.get("B2O_UI_ALLOWED_HOSTS") or "").split(",") if name.strip())
    else:
        token, token_source = secrets.token_urlsafe(32), ""
    Handler.remote = remote
    httpd = ThreadingHTTPServer((host, wanted_port), Handler)
    httpd.daemon_threads = True
    Handler.controller = controller
    Handler.token = token
    Handler.httpd = httpd
    port = httpd.server_address[1]
    Handler.port = port
    _install_shutdown_handlers(controller, httpd)
    if args.exit_with_parent:
        _watch_parent(controller, httpd, os.getppid())

    atexit.register(controller.close)
    instance = claim_instance(controller)
    atexit.register(instance.release)
    if not headless:
        print(json.dumps({"port": port, "token": token}), flush=True)   # handshake for the macOS / Windows shell

    pump_stop = threading.Event()
    threading.Thread(target=controller.state_pump, args=(pump_stop,), name="state-pump", daemon=True).start()
    # Dedicated address watchdog: a camera's own IP can vanish from the interface (macOS network refresh).
    address_watchdog = alias_watchdog.AliasWatchdog(lambda: controller.runtimes, controller.discovery, controller.log)
    threading.Thread(target=address_watchdog.run, args=(pump_stop,), name="address-watchdog", daemon=True).start()
    threading.Thread(target=controller.alerts.run, args=(pump_stop,), name="alert-monitor", daemon=True).start()
    controller.log(f"Browser2ONVIF UI ready on {host}:{port}.")
    if remote:   # the token itself is never printed or logged
        where = "from B2O_UI_TOKEN" if token_source == "B2O_UI_TOKEN" else f"saved in {token_source}"
        controller.log(f"Docker mode: open http://<docker-host-ip>:{port}/?token=<token> (token {where}"
                       f"{'; or sign in with B2O_UI_USERNAME / B2O_UI_PASSWORD' if Handler.password else ''}).")
        controller.log("Docker mode captures webpages only (headless Chromium). " + platform_compat.DOCKER_IP_HINT)
    # Daily update check: a background thread that starts a few seconds after launch and never blocks startup.
    threading.Thread(target=controller.update_loop, args=(pump_stop,), name="update-check", daemon=True).start()
    expiry_message = controller.expiry_block()
    if expiry_message:   # an expired test build never auto-starts cameras (cameras.json is left as is)
        controller.log(expiry_message)
    elif not args.no_autostart and controller.config.get("start_on_open", True) and controller.cameras():
        threading.Timer(0.6, lambda: controller.background(controller.start_many, controller.cameras(), name="start-on-open")).start()
    if args.browser:
        url = f"http://127.0.0.1:{port}/?token={token}"
        print(url, file=sys.stderr, flush=True)
        webbrowser.open(url)
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        pump_stop.set()
        controller.close()
        httpd.server_close()


if __name__ == "__main__":
    main()
