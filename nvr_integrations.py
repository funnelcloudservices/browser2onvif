"""Blue Iris and generic ONVIF/RTSP NVR helpers for Browser2ONVIF.

Two independent pieces, both free of UI and of ui_server state:

* A small client for Blue Iris' JSON API (POST /json). The login is the standard
  challenge/response: the password itself is never sent, only md5("user:session:password").
  The password lives in the macOS Keychain (account "blueiris_password"); only the host,
  user name and two flags are kept in the settings file. Passwords, session tokens and
  hashes are never logged and are scrubbed from every error message.
* A generator for copy-ready connection details (ONVIF URL, RTSP URL, ports and presets for
  Blue Iris, Frigate, Synology, Scrypted, Home Assistant and VLC/ffplay). Only endpoints
  Browser2ONVIF really serves are listed: ONVIF device service, the JPEG snapshot and RTSP /live.

Nothing here changes a camera entry, an address or a port.
"""

import hashlib
import ipaddress
import json
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

import onvif_credentials
import unifi

KEYCHAIN_ACCOUNT = "blueiris_password"   # service is unifi.SERVICE ("Browser2ONVIF")

# Non-secret settings, stored as top-level keys of the settings file (never inside a camera entry).
CONFIG_KEYS = ("blueiris_host", "blueiris_username", "blueiris_https", "blueiris_verify_tls", "blueiris_password_saved")

# What Browser2ONVIF actually serves (see onvif_server.py and camera.py).
ONVIF_PATH = "/onvif/device_service"
SNAPSHOT_PATH = "/snapshot.jpg"
RTSP_PATH = "/live"
DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 720
DEFAULT_FPS = 10
HOST_PLACEHOLDER = "CAMERA_IP"

DEFAULT_HTTP_PORT = 81     # Blue Iris' default web server port
DEFAULT_HTTPS_PORT = 443
MAX_RESPONSE = 2_000_000
MAX_CAMERAS = 64           # camconfig is asked for at most this many cameras
USER_AGENT = "Browser2ONVIF"


class BlueIrisError(Exception):
    """A failure whose message is safe to show and log (secrets are scrubbed before it is raised)."""


def _clean(value, limit=100):
    """Trimmed single-line text with control characters removed."""
    text = "".join(ch for ch in str(value if value is not None else "") if ch >= " " and ch != "\x7f")
    return text.strip()[:limit]


# ---------------------------------------------------------------- address handling
_HOST_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")


def parse_host(host, use_https=False):
    """Normalise what the user typed ("192.168.1.50:81", "https://bi.local") into a target.

    Returns {"scheme", "host", "port", "base", "display", "use_https"}. Raises ValueError with a
    message that is fine to show. Only a host name or IP and an optional port are accepted: no
    user name, password, path or query. An explicit http:// or https:// overrides use_https.
    """
    text = str(host or "").strip()
    if not text:
        raise ValueError("Enter the Blue Iris address, for example 192.168.1.50:81.")
    if any(ord(ch) < 33 or ord(ch) == 127 for ch in text):
        raise ValueError("The Blue Iris address cannot contain spaces or control characters.")
    explicit = ""
    if "://" in text:
        explicit = text.split("://", 1)[0].lower()
        if explicit not in ("http", "https"):
            raise ValueError("The Blue Iris address must use http:// or https:// (or just the IP or name and port).")
        text = text.split("://", 1)[1]
    try:
        parts = urllib.parse.urlsplit("//" + text)
        port = parts.port
    except ValueError:
        raise ValueError("The Blue Iris address is not valid. Use the form 192.168.1.50:81.") from None
    if parts.username is not None or parts.password is not None or "@" in text:
        raise ValueError("Put the Blue Iris user name and password in their own boxes, not in the address.")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ValueError("Enter only the Blue Iris host and port, without a path.")
    name = parts.hostname or ""
    if not name:
        raise ValueError("The Blue Iris address is not valid. Use the form 192.168.1.50:81.")
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        address = None
        if not _HOST_RE.fullmatch(name):
            raise ValueError("The Blue Iris address is not a valid host name or IP.") from None
    if address is not None and (address.is_unspecified or address.is_multicast or address.is_link_local):
        raise ValueError("That address cannot be a Blue Iris server.")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("The Blue Iris port must be between 1 and 65535.")
    https = (explicit == "https") if explicit else bool(use_https)
    scheme = "https" if https else "http"
    effective = port or (DEFAULT_HTTPS_PORT if https else DEFAULT_HTTP_PORT)
    shown = f"[{name}]" if ":" in name else name
    display = shown if (https and effective == DEFAULT_HTTPS_PORT) else f"{shown}:{effective}"
    return {
        "scheme": scheme,
        "host": name,
        "port": effective,
        "base": f"{scheme}://{shown}:{effective}",
        "display": display,
        "use_https": https,
    }


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: it could carry the login to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _build_opener(scheme, verify_tls):
    handlers = [urllib.request.ProxyHandler({}), _NoRedirect()]  # a LAN server: never via an env proxy
    if scheme == "https":
        context = ssl.create_default_context()
        if not verify_tls:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        handlers.append(urllib.request.HTTPSHandler(context=context))
    return urllib.request.build_opener(*handlers)


def _redact(text, secrets):
    for secret in secrets:
        if secret and secret in text:
            text = text.replace(secret, "••••")
    return text


# ---------------------------------------------------------------- Blue Iris JSON API
class BlueIrisClient:
    """One login session against the Blue Iris /json API. Use as a context manager."""

    def __init__(self, host, username, password, use_https=False, verify_tls=True, timeout=8.0, opener=None):
        self.target = parse_host(host, use_https)
        self.username = str(username or "")
        self._password = str(password or "")
        self.verify_tls = bool(verify_tls)
        self.timeout = float(timeout)
        self._opener = opener or _build_opener(self.target["scheme"], self.verify_tls)
        self._session = ""
        self._hash = ""
        self.login_data = {}
        self.deadline = None

    # -- plumbing --
    def _secrets(self):
        return [self._password, self._session, self._hash]

    def _remaining(self, cap):
        if self.deadline is None:
            return cap
        left = self.deadline - time.monotonic()
        if left <= 0.2:
            raise BlueIrisError("Blue Iris took too long to answer.")
        return min(cap, left)

    def _post(self, payload, timeout=None):
        body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            self.target["base"] + "/json",
            data=body,
            headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": USER_AGENT},
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=self._remaining(timeout or self.timeout)) as response:
                raw = response.read(MAX_RESPONSE + 1)
        except urllib.error.HTTPError as error:
            text = f"Blue Iris answered HTTP {error.code}"
            if 300 <= error.code < 400:
                text += " (redirect refused)"
            raise BlueIrisError(text + ". Check the address, port and the HTTPS setting.") from None
        except BlueIrisError:
            raise
        except Exception as error:  # URLError, socket and TLS errors
            raise BlueIrisError(self._describe(error)) from None
        if len(raw) > MAX_RESPONSE:
            raise BlueIrisError("Blue Iris sent a response that was too large.")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            raise BlueIrisError("That address answered, but not like Blue Iris. Check the host and port.") from None
        if not isinstance(data, dict):
            raise BlueIrisError("That address answered, but not like Blue Iris. Check the host and port.")
        return data

    def _describe(self, error):
        reason = getattr(error, "reason", error)
        where = self.target["display"]
        if isinstance(reason, ssl.SSLCertVerificationError):
            return ("Blue Iris' HTTPS certificate could not be verified. If it is self-signed, "
                    "turn off Verify certificate and try again.")
        if isinstance(reason, ssl.SSLError):
            return f"Could not make a secure connection to {where}. Check the HTTPS setting and port."
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return f"Blue Iris at {where} did not answer in time."
        if isinstance(reason, ConnectionRefusedError):
            return f"Nothing is listening at {where}. Check the address and port."
        detail = _clean(_redact(str(reason), self._secrets()), 160)
        return f"Could not reach Blue Iris at {where}" + (f" ({detail})." if detail else ".")

    # -- login / logout --
    def login(self):
        first = self._post({"cmd": "login"})
        session = str(first.get("session") or "")
        if not session:
            raise BlueIrisError("That address answered, but not like Blue Iris. Check the host and port.")
        self._session = session
        if str(first.get("result")) == "success":  # a server with logins turned off
            self.login_data = first.get("data") if isinstance(first.get("data"), dict) else {}
            return self.login_data
        self._hash = hashlib.md5(
            f"{self.username}:{session}:{self._password}".encode("utf-8"), usedforsecurity=False
        ).hexdigest()
        second = self._post({"cmd": "login", "session": session, "response": self._hash})
        if str(second.get("result")) != "success":
            hint = "" if self._password else " No password was typed or saved."
            self._session = ""
            raise BlueIrisError("Blue Iris rejected the user name or password." + hint)
        self._session = str(second.get("session") or session)
        self.login_data = second.get("data") if isinstance(second.get("data"), dict) else {}
        return self.login_data

    def logout(self):
        """Best effort; a failed logout must never hide the real result."""
        session, self._session = self._session, ""
        if not session:
            return
        try:
            self._post({"cmd": "logout", "session": session}, timeout=3.0)
        except Exception:
            pass

    def call(self, cmd, timeout=None, **params):
        if not self._session:
            raise BlueIrisError("Not signed in to Blue Iris.")
        payload = {"cmd": cmd, "session": self._session}
        payload.update(params)
        result = self._post(payload, timeout=timeout)
        if str(result.get("result")) == "fail":
            data = result.get("data")
            reason = _clean(data.get("reason"), 120) if isinstance(data, dict) else ""
            reason = _redact(reason, self._secrets())
            raise BlueIrisError(f"Blue Iris would not run {cmd}" + (f": {reason}." if reason else "."))
        data = result.get("data")
        return data if data is not None else []

    def __enter__(self):
        self.login()
        return self

    def __exit__(self, *exc):
        self.logout()
        return False


def _host_of(value):
    """The host part of a camera address Blue Iris stores ("192.168.1.1", "192.168.1.1:80", "http://h/x")."""
    text = _clean(value, 200)
    if not text:
        return ""
    if "://" in text:
        text = text.split("://", 1)[1]
    text = text.split("/", 1)[0].rsplit("@", 1)[-1]
    if text.startswith("["):
        text = text[1:].split("]", 1)[0]
    elif text.count(":") == 1:
        text = text.split(":", 1)[0]
    text = text.strip().lower()
    try:
        ipaddress.ip_address(text)
        return text
    except ValueError:
        return text if _HOST_RE.fullmatch(text) else ""


def _is_group(item):
    value = str(item.get("optionValue") or "")
    return not value or value.startswith("@") or value.lower() == "index"


def _parse_camlist(data):
    rows = data if isinstance(data, list) else []
    cameras = []
    for item in rows:
        if not isinstance(item, dict) or _is_group(item):
            continue
        short = _clean(item.get("optionValue"), 64)
        cameras.append({
            "short": short,
            "name": _clean(item.get("optionDisplay"), 100) or short,
            "ip": _host_of(item.get("ip")),
            "enabled": item.get("isEnabled") if isinstance(item.get("isEnabled"), bool) else None,
            "online": item.get("isOnline") if isinstance(item.get("isOnline"), bool) else None,
        })
        if len(cameras) >= 500:
            break
    return cameras


def _fail(message):
    return {"ok": False, "message": message, "server": None, "camera_count": 0, "cameras": [], "partial": False}


def test_connection(host, username, password, use_https=False, verify_tls=True, timeout=8.0, budget=20.0, opener=None):
    """Sign in, read the server info and camera list, sign out. Never raises; never returns a secret.

    Returns {"ok", "message", "server": {"name", "version"}, "camera_count", "cameras": [{"short",
    "name", "ip", "enabled", "online"}], "partial"}. "ip" comes from camconfig and may be empty when
    the account cannot read it; "partial" is True when the time budget ran out before every
    camera's address was read.
    """
    try:
        client = BlueIrisClient(host, username, password, use_https, verify_tls, timeout, opener)
    except ValueError as error:
        return _fail(str(error))
    if not str(username or "").strip():
        return _fail("Enter the Blue Iris user name.")
    client.deadline = time.monotonic() + float(budget)
    try:
        client.login()
        info = client.login_data
        server = {
            "name": _clean(info.get("system name") or info.get("name"), 80),
            "version": _clean(info.get("version"), 40),
        }
        try:  # needs an administrator; only used to fill gaps
            system = client.call("sysconfig")
            if isinstance(system, dict):
                server["name"] = server["name"] or _clean(system.get("name") or system.get("system name"), 80)
                server["version"] = server["version"] or _clean(system.get("version"), 40)
        except BlueIrisError:
            pass
        cameras = _parse_camlist(client.call("camlist"))
        partial = False
        for entry in cameras[:MAX_CAMERAS]:
            if entry["ip"]:
                continue
            try:
                config = client.call("camconfig", timeout=4.0, camera=entry["short"])
            except BlueIrisError as error:
                if "too long" in str(error):
                    partial = True
                    break
                continue
            if isinstance(config, dict):  # only the address is read; nothing else from camconfig is kept
                entry["ip"] = _host_of(config.get("ip") or config.get("address") or config.get("host"))
        if len(cameras) > MAX_CAMERAS:
            partial = True
        label = server["name"] or client.target["display"]
        version = f" (version {server['version']})" if server["version"] else ""
        message = f"Connected to {label}{version}. Blue Iris has {len(cameras)} camera(s)."
        return {"ok": True, "message": message, "server": server, "camera_count": len(cameras),
                "cameras": cameras, "partial": partial}
    except BlueIrisError as error:
        return _fail(_clean(_redact(str(error), client._secrets()), 300))
    except Exception as error:  # never let a surprise leak a secret through a traceback
        return _fail(f"Blue Iris check failed ({type(error).__name__}).")
    finally:
        client.logout()


# ---------------------------------------------------------------- matching
def _norm(name):
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def suggested_short_name(name):
    """A Blue Iris style short name: letters, digits and underscores only."""
    text = re.sub(r"[^A-Za-z0-9_]+", "", str(name or ""))[:16]
    return text or "B2OCam"


def match_cameras(blueiris_cameras, cameras):
    """Which Browser2ONVIF cameras Blue Iris already has, by IP address first, then by name.

    cameras: [{"id", "name", "ip"}]. Returns [{"camera_id", "camera_name", "short", "name", "matched_by"}].
    """
    matches = []
    for cam in cameras:
        ip = str(cam.get("ip") or "").lower()
        found = None
        if ip:
            found = next((b for b in blueiris_cameras if b.get("ip") == ip), None)
            how = "ip"
        if found is None:
            wanted = _norm(cam.get("name"))
            if wanted:
                found = next((b for b in blueiris_cameras if wanted in (_norm(b.get("short")), _norm(b.get("name")))), None)
                how = "name"
        if found is not None:
            matches.append({
                "camera_id": cam.get("id", ""),
                "camera_name": cam.get("name", ""),
                "short": found.get("short", ""),
                "name": found.get("name", ""),
                "matched_by": how,
            })
    return matches


# ---------------------------------------------------------------- settings + Keychain
def settings_from_config(config):
    """What the UI may see: never the password, only whether one is saved."""
    return {
        "host": str(config.get("blueiris_host") or ""),
        "username": str(config.get("blueiris_username") or ""),
        "use_https": bool(config.get("blueiris_https", False)),
        "verify_tls": bool(config.get("blueiris_verify_tls", True)),
        "has_password": bool(config.get("blueiris_password_saved")),
    }


def clean_settings(body, current):
    """Validate a settings body against the current settings. Raises ValueError; changes nothing.

    Returns {"host", "username", "use_https", "verify_tls"}; keys missing from the body keep their value.
    """
    body = body if isinstance(body, dict) else {}
    result = {key: current[key] for key in ("host", "username", "use_https", "verify_tls")}
    if "use_https" in body:
        result["use_https"] = bool(body["use_https"])
    if "verify_tls" in body:
        result["verify_tls"] = bool(body["verify_tls"])
    if "host" in body:
        text = str(body.get("host") or "").strip()
        if text:
            target = parse_host(text, result["use_https"])
            result["host"] = target["display"]
            result["use_https"] = target["use_https"]
        else:
            result["host"] = ""
    elif result["host"]:
        result["use_https"] = parse_host(result["host"], result["use_https"])["use_https"]
    if "username" in body:
        result["username"] = _clean(body.get("username"), 100)
    return result


def apply_settings(config, values):
    """Write validated non-secret settings into the settings dict (top-level keys only)."""
    config["blueiris_host"] = values["host"]
    config["blueiris_username"] = values["username"]
    config["blueiris_https"] = bool(values["use_https"])
    config["blueiris_verify_tls"] = bool(values["verify_tls"])


def save_password(password):
    """Store (or, when empty, delete) the Blue Iris password in the Keychain, sent on stdin."""
    return unifi.save_secret(KEYCHAIN_ACCOUNT, password)


def load_password():
    return unifi.load_secret(KEYCHAIN_ACCOUNT)


# ---------------------------------------------------------------- generic ONVIF/RTSP configs
def _safe_host(ip):
    text = str(ip or "").strip()
    try:
        return str(ipaddress.ip_address(text)) if text else ""
    except ValueError:
        return text if _HOST_RE.fullmatch(text) else ""


def _slug(name):
    text = re.sub(r"[^a-z0-9]+", "_", str(name or "").lower()).strip("_")
    return text[:40] or "browser2onvif_camera"


def _field(label, value):
    return {"label": label, "value": str(value)}


def _block(label, text):
    return {"label": label, "text": text}


def credential_note(credentials):
    """One line telling the user which ONVIF login to type. A custom password is never written out."""
    username, default, _ = _credential_parts(credentials)
    if default:
        return f"ONVIF login: {username} / admin (default \u2014 change in Settings \u2192 ONVIF Camera Credentials)."
    return f"ONVIF login: {username} / <your ONVIF password> (set in Settings \u2192 ONVIF Camera Credentials)."


def _credential_parts(credentials):
    credentials = credentials if isinstance(credentials, dict) else {}
    username = _clean(credentials.get("username"), 64) or onvif_credentials.DEFAULT_USERNAME
    default = bool(credentials.get("using_default_password", True))
    return username, default, bool(credentials.get("require_auth", False))


def camera_config(info, credentials=None):
    """Copy-ready connection details for one Browser2ONVIF camera.

    info: {"id", "name", "ip" ("" until the camera is running), "onvif_port", "rtsp_port",
    "width", "height", "fps"}.
    credentials: {"username", "using_default_password", "require_auth"} from onvif_credentials.preset_view().
    Only the default password ("admin") is ever written out; a custom one becomes <your ONVIF password>.
    """
    cred_user, cred_default, cred_required = _credential_parts(credentials)
    cred_password = onvif_credentials.DEFAULT_PASSWORD if cred_default else "<your ONVIF password>"
    cred_line = credential_note(credentials)
    host = _safe_host(info.get("ip"))
    ready = bool(host)
    host = host or HOST_PLACEHOLDER
    onvif_port = int(info.get("onvif_port") or 0)
    rtsp_port = int(info.get("rtsp_port") or 0)
    width = int(info.get("width") or DEFAULT_WIDTH)
    height = int(info.get("height") or DEFAULT_HEIGHT)
    fps = int(info.get("fps") or DEFAULT_FPS)
    name = _clean(info.get("name"), 120)
    shown = f"[{host}]" if ":" in host else host
    onvif_url = f"http://{shown}:{onvif_port}{ONVIF_PATH}"
    rtsp_url = f"rtsp://{shown}:{rtsp_port}{RTSP_PATH}"
    snapshot_url = f"http://{shown}:{onvif_port}{SNAPSHOT_PATH}"
    slug = _slug(name)
    short = suggested_short_name(name)
    no_login = cred_line + " The RTSP /live stream itself needs no password."
    login_fields = [_field("ONVIF user name", cred_user), _field("ONVIF password", cred_password)]

    presets = {
        "blueiris": {
            "id": "blueiris",
            "label": "Blue Iris",
            "fields": [
                _field("Short name", short),
                _field("Display name", name),
                _field("IP address", host),
                _field("Discovery / ONVIF port", onvif_port),
                _field("RTSP port", rtsp_port),
                _field("Make", "Generic/ONVIF"),
                _field("Model", "*RTSP H.264/H.265/MJPG/MPEG4"),
                _field("Main stream path", RTSP_PATH),
                *login_fields,
            ],
            "steps": [
                "In Blue Iris click the + button (Add new camera) and give it the short and display names above.",
                f"Open the camera's Video tab, click Configure, and set Make to Generic/ONVIF and Model to *RTSP H.264/H.265/MJPG/MPEG4.",
                f"Enter {host} as the IP address and {onvif_port} as the discovery/ONVIF port, then click Find/inspect.",
                f"If it does not fill in the stream, set the RTSP port to {rtsp_port} and the main stream path to {RTSP_PATH}.",
                f"Expect H.264 at {width}\u00d7{height}. {no_login}",
            ],
            "blocks": [],
        },
        "frigate": {
            "id": "frigate",
            "label": "Frigate",
            "fields": [],
            "steps": [
                "Paste the cameras: block into Frigate's config.yml (merge it if you already have a cameras: section) and restart Frigate.",
                "Detect fps is set to the camera's real frame rate; lower it (5 is typical) to save CPU.",
            ],
            "blocks": [
                _block("Direct RTSP input", "\n".join([
                    "cameras:",
                    f"  {slug}:",
                    "    enabled: true",
                    "    ffmpeg:",
                    "      inputs:",
                    f"        - path: {rtsp_url}",
                    "          input_args: preset-rtsp-generic",
                    "          roles:",
                    "            - detect",
                    "            - record",
                    "    detect:",
                    "      enabled: true",
                    f"      width: {width}",
                    f"      height: {height}",
                    f"      fps: {fps}",
                ]) + "\n"),
                _block("Through go2rtc", "\n".join([
                    "go2rtc:",
                    "  streams:",
                    f"    {slug}:",
                    f"      - {rtsp_url}",
                    "cameras:",
                    f"  {slug}:",
                    "    enabled: true",
                    "    ffmpeg:",
                    "      inputs:",
                    f"        - path: rtsp://127.0.0.1:8554/{slug}",
                    "          input_args: preset-rtsp-restream",
                    "          roles:",
                    "            - detect",
                    "            - record",
                    "    detect:",
                    "      enabled: true",
                    f"      width: {width}",
                    f"      height: {height}",
                    f"      fps: {fps}",
                ]) + "\n"),
            ],
        },
        "synology": {
            "id": "synology",
            "label": "Synology",
            "fields": [
                _field("Brand", "[ONVIF]"),
                _field("IP address", host),
                _field("Port", onvif_port),
                _field("RTSP port", rtsp_port),
                _field("RTSP path", RTSP_PATH),
                *login_fields,
            ],
            "steps": [
                "In Surveillance Station open IP Camera, click Add, and choose Add camera.",
                f"Pick Brand [ONVIF], enter the IP address and port {onvif_port}, then test the connection. {no_login}",
                f"If the test fails, choose Brand [User Define] instead and use RTSP port {rtsp_port} with path {RTSP_PATH}.",
            ],
            "blocks": [],
        },
        "scrypted": {
            "id": "scrypted",
            "label": "Scrypted",
            "fields": [
                _field("ONVIF plugin: IP address", f"{shown}:{onvif_port}"),
                _field("RTSP plugin: RTSP stream URL", rtsp_url),
                _field("Snapshot URL (optional)", snapshot_url),
                *login_fields,
            ],
            "steps": [
                "ONVIF Camera plugin: Add Device, enter the IP address with its port, then the ONVIF user name and password shown here.",
                "RTSP Camera plugin: Add Device, paste the RTSP stream URL, and optionally the snapshot URL.",
                no_login,
            ],
            "blocks": [],
        },
        "homeassistant": {
            "id": "homeassistant",
            "label": "Home Assistant",
            "fields": [
                _field("ONVIF host", host),
                _field("ONVIF port", onvif_port),
                _field("Generic Camera: stream source", rtsp_url),
                _field("Generic Camera: still image URL", snapshot_url),
                *login_fields,
            ],
            "steps": [
                "Settings \u2192 Devices & services \u2192 Add integration \u2192 ONVIF: enter the host and port.",
                "Or add Generic Camera: paste the stream source and still image URL, and set the RTSP transport to TCP.",
                no_login,
            ],
            "blocks": [],
        },
        "vlc": {
            "id": "vlc",
            "label": "VLC / ffplay",
            "fields": [_field("Network stream URL", rtsp_url)],
            "steps": [
                "VLC: File \u2192 Open Network\u2026 and paste the URL. ffplay: run the command below in Terminal.",
            ],
            "blocks": [
                _block("ffplay", f"ffplay -rtsp_transport tcp {rtsp_url}"),
                _block("VLC", f"vlc {rtsp_url}"),
            ],
        },
    }
    return {
        "id": str(info.get("id") or ""),
        "name": name,
        "ready": ready,
        "note": "" if ready else f"This camera is not running, so it has no address yet. Start it and {HOST_PLACEHOLDER} below becomes its real address.",
        "host": host,
        "onvif_port": onvif_port,
        "rtsp_port": rtsp_port,
        "stream_path": RTSP_PATH,
        "onvif_url": onvif_url,
        "rtsp_url": rtsp_url,
        "snapshot_url": snapshot_url,
        "video": {"codec": "H.264", "width": width, "height": height, "fps": fps},
        "auth": "required" if cred_required else "optional",
        "credentials": {
            "username": cred_user,
            "password": cred_password,
            "using_default_password": cred_default,
            "require_auth": cred_required,
            "note": cred_line,
        },
        "presets": presets,
        "preset_order": ["blueiris", "frigate", "synology", "scrypted", "homeassistant", "vlc"],
    }


def build_configs(cameras, selector="", credentials=None):
    """Configs for every camera, or for those whose name or id equals selector (case-insensitive)."""
    wanted = str(selector or "").strip().lower()
    chosen = [c for c in cameras if not wanted or wanted in (str(c.get("name", "")).lower(), str(c.get("id", "")).lower())]
    if wanted and not chosen:
        raise LookupError("No camera with that name or id.")
    return [camera_config(c, credentials) for c in chosen]
