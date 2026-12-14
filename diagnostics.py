"""Privacy-first diagnostics for Browser2ONVIF.

Everything here runs locally. Nothing is ever sent anywhere: the user downloads a .zip (or opens a pre-filled GitHub
issue form in their own browser) and decides what to share. scrub_text() removes LAN / public IP addresses, URLs,
credentials, tokens, e-mail and MAC addresses and local user names before anything is written to the zip.
"""
import datetime
import functools
import io
import ipaddress
import json
import os
import platform
import re
import socket
import subprocess
import time
import zipfile
from urllib.parse import quote, urlsplit, urlunsplit

import app_core
import camera
import copy
import overlays
import platform_compat
import updater

ISSUES_URL = f"https://github.com/{updater.REPO}/issues/new"
LOG_TAIL_BYTES = 5 * 1024 * 1024   # the newest ~5 MB of browser2onvif.log (+ its .1 backup when the log just rotated)
PROCESS_START = time.monotonic()
KNOWN_ENCODERS = ("h264_videotoolbox", "h264_nvenc", "h264_qsv", "h264_amf", "h264_vaapi", "libx264", "libopenh264")

# ---------------------------------------------------------------- scrubber
_SCHEMES = r"(?:https?|rtsps?|rtmps?|wss?|ftp|onvif)"
_CRED_URL = re.compile(r"(?i)\b(" + _SCHEMES + r")://[^\s/@\"'<>]*@")
_URL = re.compile(r"(?i)\b" + _SCHEMES + r"://(?:\[REDACTED\]|[^\s\"'<>)\]}])+")
_SAFE_URL = re.compile(
    r"(?i)^(?:https?://(?:"
    r"(?:www\.)?github\.com/" + re.escape("funnelcloudservices") + r"(?:/|$)"
    r"|api\.github\.com/repos/" + re.escape("funnelcloudservices") + r"/"
    r"|(?:[a-z0-9-]+\.)*browser2onvif\.com(?:[:/]|$)"
    r"|localhost(?::\d+)?(?:[/?#]|$)"
    r"|127\.0\.0\.1(?::\d+)?(?:[/?#]|$)"
    r"))")
_SENSITIVE_NAME = (r"[\w.-]*(?:token|api[_-]?key|apikey|key|password|passwd|pwd|secret|auth|session|cookie|signature|sig)"
                   r"[\w.-]*")
_QUERY_PARAM = re.compile(r"(?i)(?<![\w.-])(" + _SENSITIVE_NAME + r")=([^&\s\"'<>#]*)")
_JSON_SECRET = re.compile(r"(?i)([\"'](?:" + _SENSITIVE_NAME + r")[\"']\s*:\s*)([\"'])(.*?)(\2)")
_HEADER = re.compile(
    r"(?i)\b(authorization|proxy-authorization|x-b2o-token|x-auth-token|set-cookie|cookie)\s*:\s*[^\r\n]*")
_ASSIGNED = re.compile(r"(?i)\b(password|passwd|passphrase|secret|api[_-]?key|access[_-]?token|token)\s*:\s*([^\s,;\"']+)")
_USER_DIRS = (
    (re.compile(r"(?i)(/Users/)(?!\[REDACTED\])[^/\\\s\"'<>:;,]+"), r"\1[REDACTED]"),
    (re.compile(r"(/home/)(?!\[REDACTED\])[^/\\\s\"'<>:;,]+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)([A-Z]:[\\/]+Users[\\/]+)(?!\[REDACTED\])[^\\/\s\"'<>:;,]+"), r"\1[REDACTED]"),
)
_EMAIL = re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9-]+(?:\.[A-Z0-9-]+)+\b")
_MAC = re.compile(r"(?i)(?<![0-9a-f:-])(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}(?![0-9a-f:-])")
_IPV4 = re.compile(r"(?<![\w.])(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(?!\.?\d)")
_IPV6 = re.compile(r"(?<![\w:.])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![\w:])")
_KEEP_IPS = ("127.0.0.1", "0.0.0.0")


def _url_repl(match):
    url = match.group(0)
    trail = ""
    while url and url[-1] in ".,;:!?":
        trail = url[-1] + trail
        url = url[:-1]
    return (url if _SAFE_URL.match(url) else "[REDACTED_URL]") + trail


def _ipv6_repl(match):
    text = match.group(0)
    try:
        address = ipaddress.IPv6Address(text)
    except ValueError:
        return text            # a time stamp such as 12:34:56, not an address
    return text if address.is_loopback or address.is_unspecified else "[REDACTED_IP]"


def _term_pattern(term):
    if len(term) < 3:
        return re.compile(r"(?<![\w])" + re.escape(term) + r"(?![\w])")
    return re.compile(re.escape(term))


def scrub_text(text, terms=None):
    """Remove everything that could identify the user, their network or their cameras from text.

    terms: optional {literal: replacement} (camera names, window titles, ...) replaced first, longest first.
    """
    text = "" if text is None else str(text)
    for literal, replacement in sorted((terms or {}).items(), key=lambda item: -len(item[0])):
        if literal:
            text = _term_pattern(str(literal)).sub(replacement, text)
    text = _CRED_URL.sub(lambda m: f"{m.group(1)}://[REDACTED]@", text)
    text = _HEADER.sub(lambda m: f"{m.group(1)}: [REDACTED]", text)
    text = _JSON_SECRET.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]{m.group(4)}", text)
    text = _QUERY_PARAM.sub(lambda m: f"{m.group(1)}=[REDACTED]", text)
    text = _ASSIGNED.sub(lambda m: f"{m.group(1)}: [REDACTED]", text)
    for pattern, replacement in _USER_DIRS:
        text = pattern.sub(replacement, text)
    text = _URL.sub(_url_repl, text)
    text = _EMAIL.sub("[REDACTED_EMAIL]", text)
    text = _MAC.sub("[REDACTED_MAC]", text)
    text = _IPV4.sub(lambda m: m.group(0) if m.group(0) in _KEEP_IPS else "[REDACTED_IP]", text)
    text = _IPV6.sub(_ipv6_repl, text)
    return text


# ---------------------------------------------------------------- facts about this install
@functools.lru_cache(maxsize=4)
def _ffmpeg_version(binary):
    try:
        out = subprocess.run([binary, "-version"], capture_output=True, text=True, timeout=5,
                             **platform_compat.popen_kwargs()).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    first = (out.splitlines() or [""])[0]
    match = re.match(r"ffmpeg version (\S+)", first)
    return match.group(1) if match else scrub_text(first)[:80]


def _ffmpeg_facts():
    binary = camera.ffmpeg_path()
    if not binary:
        return "", []
    available = camera.encoder_names(binary)
    return _ffmpeg_version(binary), [name for name in KNOWN_ENCODERS if name in available]


def _runtime(ctl, spec):
    return (getattr(ctl, "runtimes", None) or {}).get(spec.get("id"))


def _os_release():
    try:
        if platform_compat.is_windows():
            return platform.version()
        if sys_is_mac():
            return platform.mac_ver()[0] or platform.release()
        return platform.release()
    except Exception:
        return ""


def sys_is_mac():
    return platform.system() == "Darwin"


def summary(ctl):
    """Safe, non-sensitive summary used by GET /api/diagnostics (no names, URLs, addresses or credentials)."""
    specs = list(ctl.cameras())
    types, running, in_use = {}, 0, []
    for spec in specs:
        types[camera.source_type(spec)] = types.get(camera.source_type(spec), 0) + 1
        runtime = _runtime(ctl, spec)
        if runtime and runtime.state == "running":
            running += 1
        encoder = getattr(runtime, "encoder", "") if runtime else ""
        if encoder and encoder not in in_use:
            in_use.append(encoder)
    ffmpeg_version, encoders = _ffmpeg_facts()
    data = {
        "app_version": updater.get_current_version(),
        "os": platform_compat.system(),
        "os_release": _os_release(),
        "arch": platform.machine(),
        "python_version": platform.python_version(),
        "docker_mode": bool(platform_compat.is_docker()),
        "ffmpeg_version": ffmpeg_version,
        "encoders": encoders,
        "encoders_in_use": in_use,
        "camera_count": len(specs),
        "running_cameras": running,
        "source_types": types,
        "streams": ["{}x{} @ {} fps".format(*camera.stream_size(spec), camera.stream_fps(spec)) for spec in specs],
        "uptime_seconds": int(time.monotonic() - PROCESS_START),
    }
    data["github_issue_url"] = github_issue_url(data)
    return data


def github_issue_url(info):
    mode = "Docker" if info.get("docker_mode") else "Native app"
    encoder = ", ".join(info.get("encoders_in_use") or []) or ", ".join(info.get("encoders") or []) or "none detected"
    body = "\n".join([
        "**Describe the problem**",
        "",
        "",
        "**Steps to reproduce**",
        "1. ",
        "2. ",
        "",
        "**Expected**",
        "",
        "",
        "**Actual**",
        "",
        "",
        "**Environment** (filled in automatically; contains no addresses, names or URLs)",
        f"- Browser2ONVIF: {info.get('app_version', '')}",
        f"- OS: {info.get('os', '')} {info.get('os_release', '')} ({info.get('arch', '')})",
        f"- Mode: {mode}",
        f"- Encoder: {encoder}",
        f"- FFmpeg: {info.get('ffmpeg_version') or 'not found'}",
        f"- Cameras: {info.get('camera_count', 0)} ({info.get('running_cameras', 0)} running)",
        "",
        "_Optional: attach your scrubbed diagnostics .zip (Settings > Diagnostics & Support > Download Diagnostics Bundle). "
        "Please look inside it first._",
    ])
    title = "[Bug] "
    return f"{ISSUES_URL}?title={quote(title, safe='')}&body={quote(body, safe='')}"


def _terms(ctl):
    """Literal private strings (camera names, URLs, window titles, host names, NVR logins) -> placeholder."""
    terms = {}
    config = getattr(ctl, "config", {}) or {}
    for index, spec in enumerate(config.get("cameras", []), start=1):
        for key in ("name", "url", "window_title", "app_name", "display_name", "bundle_id"):
            value = spec.get(key)
            if isinstance(value, str) and value.strip():
                terms[value.strip()] = f"cam_{index}" if key == "name" else f"[REDACTED_{key.upper()}]"
    for key, value in config.items():
        low = key.lower()
        if isinstance(value, str) and value.strip() and (low.startswith(("unifi_", "blueiris")) or "host" in low
                                                         or "user" in low or "password" in low):
            if low.endswith(("_saved", "_enabled")):
                continue
            terms.setdefault(value.strip(), "[REDACTED]")
    for name in (socket.gethostname(), platform.node(), getattr(platform_compat, "host_label", lambda: "")()):
        if isinstance(name, str) and len(name) >= 3 and name.lower() not in ("localhost", "this mac", "this pc", "this computer"):
            terms.setdefault(name, "[REDACTED_HOST]")
            terms.setdefault(name.split(".")[0], "[REDACTED_HOST]")
    return terms


def _camera_rows(ctl, terms):
    rows = {}
    badges, _overall = protect_badges(ctl)
    for index, spec in enumerate(ctl.cameras(), start=1):
        runtime = _runtime(ctl, spec)
        kind = camera.source_type(spec)
        rows[f"cam_{index}"] = {
            "source_type": kind,
            "resolution": "{}x{}".format(*camera.stream_size(spec)),
            "fps": camera.stream_fps(spec),
            "fit": camera.stream_fit(spec),
            "stream": "{}x{} @ {} fps".format(*camera.stream_size(spec), camera.stream_fps(spec)),
            "encoder": (getattr(runtime, "encoder", "") if runtime else "") or "",
            "state": runtime.state if runtime else "stopped",
            "detail": scrub_text(getattr(runtime, "detail", "") if runtime else "", terms)[:300],
            "frames_received": int(getattr(runtime, "frames", 0) or 0) if runtime else 0,
            "headless": bool(spec.get("headless")),
            "view_only": bool(spec.get("view_only")),
            "dedicated_ip": bool(spec.get("dedicated_ip", True)),
            "overlays": overlays.summary(spec.get("overlays")),   # counts and types only, never image names
            "address_lost": bool(getattr(runtime, "address_lost", False)) if runtime else False,
            "offline": bool(runtime is None or runtime.state != "running"),
            "auto_refresh": _auto_refresh_row(runtime),
            "audio": bool(spec.get("audio")),
            "audio_state": str(getattr(runtime, "audio_state", "") or "") if runtime else "",
            "protect": badges.get(spec.get("id"), "not checked"),
        }
    return rows


def _auto_refresh_row(runtime):
    try:
        info = runtime.auto_refresh_info() if runtime is not None else {}
    except Exception:
        info = {}
    return {"count": int(info.get("count") or 0), "last_reason": str(info.get("last_reason") or "")[:80]}


def protect_badges(ctl):
    """Protect badge per camera id from the adoption status the UI already fetched (cached). Never asks Protect:
    the diagnostics module stays offline. 'not checked' when nothing is cached yet."""
    cached = getattr(ctl, "_adoption_cache", None)
    try:
        result = cached[2] if cached else None
    except (TypeError, IndexError):
        result = None
    if not isinstance(result, dict):
        return {}, {"checked": False}
    badges = {cid: str((row or {}).get("state", "unknown")) for cid, row in (result.get("cameras") or {}).items()}
    overall = {"checked": True, "ok": bool(result.get("ok")), "configured": bool(result.get("configured", True)),
               "adopted": int(result.get("adopted") or 0), "total": int(result.get("total") or 0),
               "reason": scrub_text(result.get("reason") or "")[:200]}
    return badges, overall


def system_report(ctl, terms=None):
    terms = _terms(ctl) if terms is None else terms
    info = summary(ctl)
    info.pop("github_issue_url", None)
    config = getattr(ctl, "config", {}) or {}
    info["settings"] = {"open_at_login": bool(config.get("open_at_login")),
                        "start_on_open": bool(config.get("start_on_open", True)),
                        "unifi_configured": bool(config.get("unifi_host")),
                        "blueiris_configured": bool(config.get("blueiris_host"))}
    try:
        expiry = ctl.build_expiry() or {}
        info["build_channel"] = str(expiry.get("channel", ""))[:20]
        info["build"] = {key: str(expiry.get(key) or "")[:40] for key in ("channel", "build_date", "expires_at")}
        info["build"]["expired"] = bool(expiry.get("expired"))
    except Exception:
        info["build_channel"] = ""
        info["build"] = {}
    info["protect"] = protect_badges(ctl)[1]
    info["cameras"] = _camera_rows(ctl, terms)
    info["generated_at"] = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    return info


def _read_tail(path, limit):
    """The last limit bytes of path as (text, cut): cut is True when older bytes were left out."""
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        handle.seek(max(0, size - limit))
        return handle.read().decode("utf-8", "replace"), size > limit


def _tail_lines(ctl, limit=None):
    """The newest ~limit bytes of the app log: the .1 backup first when the current log is shorter than that."""
    limit = LOG_TAIL_BYTES if limit is None else limit
    text, cut = "", False
    try:
        path = app_core.log_path()
        try:
            text, cut = _read_tail(path, limit)
        except FileNotFoundError:
            text, cut = "", False
        remaining = limit - len(text.encode("utf-8", "replace"))
        if remaining > 0 and not cut and os.path.exists(path + ".1"):
            older, cut = _read_tail(path + ".1", remaining)
            text = older + ("" if older.endswith("\n") or not older else "\n") + text
    except OSError:
        text, cut = "", False
    lines = text.splitlines()
    if cut and lines:
        lines = lines[1:]   # the first line is probably cut in half
    if not lines:
        lines = list(getattr(ctl, "logs", []) or [])
    return lines


# ---------------------------------------------------------------- redacted config (config.json in the zip)
REDACTED = "[REDACTED]"
_SECRET_KEY = re.compile(r"(?i)(password|passwd|pwd|passphrase|secret|token|api[_-]?key|apikey|(?:^|[_-])key$|^key[_-]|auth"
                         r"|cookie|session|credential|signature|private|cert|pem|p12)")
_USER_KEY = re.compile(r"(?i)(?:^|[_-])(user|username|login|email|e_mail|account|owner)(?:$|[_-])")
_HOST_KEY = re.compile(r"(?i)(?:^|[_-])(host|hostname|server|console)$")
_MASKED_KEYS = {"window_title": "[REDACTED_WINDOW_TITLE]"}


def _ip_literal(text):
    try:
        return ipaddress.ip_address(str(text).strip("[]"))
    except ValueError:
        return None


def _v4_net(a, b, bits):
    return ipaddress.IPv4Network(((a << 24) | (b << 16), bits))


# RFC 1918, loopback, link-local, CGNAT (Tailscale), "unspecified"; built from numbers so no IP literal ships in the source.
_LAN_NETS = (_v4_net(10, 0, 8), _v4_net(172, 16, 12), _v4_net(192, 168, 16), _v4_net(127, 0, 8), _v4_net(169, 254, 16),
             _v4_net(100, 64, 10), _v4_net(0, 0, 32),
             ipaddress.ip_network("::1/128"), ipaddress.ip_network("fc00::/7"), ipaddress.ip_network("fe80::/10"))


def _is_lan(address):
    """RFC 1918 / loopback / link-local / CGNAT (Tailscale) / ULA only. Documentation and public ranges are masked."""
    return bool(address) and any(address.version == net.version and address in net for net in _LAN_NETS)


def _redact_host(value):
    """Keep a LAN / loopback IP (optionally with :port); mask public IPs and every host name."""
    text = str(value).strip()
    if text in ("", REDACTED, "[REDACTED_HOST]"):
        return text
    host, port = text, ""
    if text.count(":") == 1:
        host, port = text.split(":")
        port = ":" + port if port.isdigit() else ""
    address = _ip_literal(host)
    return text if _is_lan(address) and (port or host == text) else "[REDACTED_HOST]"


def _redact_url(value):
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return "[REDACTED_URL]"
    if not parts.scheme or not parts.netloc:
        return "[REDACTED_URL]"
    host = parts.hostname or ""
    address = _ip_literal(host)
    if address is not None and not _is_lan(address):
        host = "[REDACTED_HOST]"
    elif address is not None and address.version == 6:
        host = f"[{host}]"
    netloc = host + (f":{port}" if port else "")
    query = REDACTED if (parts.query or "?" in value) else ""
    return urlunsplit((parts.scheme, netloc, parts.path, query, ""))


_URL_IN_TEXT = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s\"'<>]+")


def _public_ip_repl(match):
    address = _ip_literal(match.group(0))
    return match.group(0) if _is_lan(address) else "[REDACTED_IP]"


def _redact_text(text):
    text = _URL_IN_TEXT.sub(lambda m: _redact_url(m.group(0)), text)
    text = _HEADER.sub(lambda m: f"{m.group(1)}: {REDACTED}", text)
    text = _ASSIGNED.sub(lambda m: f"{m.group(1)}: {REDACTED}", text)
    for pattern, replacement in _USER_DIRS:
        text = pattern.sub(replacement, text)
    text = _EMAIL.sub("[REDACTED_EMAIL]", text)
    text = _MAC.sub("[REDACTED_MAC]", text)
    text = _IPV4.sub(_public_ip_repl, text)
    text = _IPV6.sub(lambda m: m.group(0) if _ip_literal(m.group(0)) is None or _is_lan(_ip_literal(m.group(0)))
                     else "[REDACTED_IP]", text)
    return text


def _redact(value, key=""):
    if isinstance(value, bool) or value is None or isinstance(value, (int, float)):
        return value   # flags such as unifi_password_saved: true, ports, sizes
    name = str(key)
    if name in _MASKED_KEYS:
        return _MASKED_KEYS[name]
    if name and _SECRET_KEY.search(name):
        return REDACTED
    if name and _USER_KEY.search(name):
        return value if value == "" else REDACTED
    if name == "overlays" and isinstance(value, list):
        return overlays.summary(value)   # counts and types only: overlay text and image names can be personal
    if isinstance(value, dict):
        return {str(k): _redact(v, k) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(item, key if not isinstance(item, (dict, list, tuple)) else "") for item in value]
    if isinstance(value, str):
        if name and _HOST_KEY.search(name):
            return _redact_host(value)
        return _redact_text(value)
    return REDACTED   # anything unexpected (bytes, objects) is never written out


def redact_config(config):
    """A redacted deep copy of cameras.json for the diagnostics bundle. The input is never changed.

    Masked: passwords, tokens, API keys, secrets, cookies and other credential-like keys (at any depth), user names and
    e-mail addresses, window titles, overlay text, credentials and query strings in URLs, public IPs, host names that
    are not LAN IPs, home-folder user names and MAC addresses. Kept: camera names and ids, ports, LAN IPs (assigned_ip),
    resolution / fps and every feature switch, including the *_saved flags that say a secret exists."""
    return _redact(copy.deepcopy(config if isinstance(config, dict) else {}))


def labeled_config(config):
    """redact_config() plus each camera's cam_N label (the name the scrubbed logs and system.json use)."""
    data = redact_config(config)
    cameras = data.get("cameras")
    if isinstance(cameras, list):
        for index, item in enumerate(cameras, start=1):
            if isinstance(item, dict):
                item["diagnostics_label"] = f"cam_{index}"
    return data


README = """Browser2ONVIF diagnostics
=========================

Generated: {when}

What this is
  A diagnostics bundle to help debug a problem. It was generated locally and it was NOT sent anywhere.
  Browser2ONVIF never uploads diagnostics by itself.

  It is meant to be safe to attach to a GitHub issue - but please REVIEW IT FIRST:
  https://github.com/funnelcloudservices/browser2onvif/issues

What is inside
  README.txt   this file
  system.json  app version and build (channel, date, expiry), OS / version / architecture, Docker or native mode,
               FFmpeg version, detected video encoders, the UniFi Protect status summary and an anonymous summary of
               your cameras (cam_1, cam_2, ...: source type, resolution, FPS, encoder, state, offline /
               address lost, auto-refresh count, audio, Protect badge)
  config.json  a redacted copy of your camera settings (cameras.json). Passwords, tokens, API keys, user names,
               e-mail addresses, window titles, credentials and query strings inside URLs, public IP addresses and
               non-IP host names are masked. Camera names, ports, LAN IP addresses and feature switches are KEPT so the
               problem can be matched to a camera; each camera also carries its cam_N label from the logs.
  logs.txt     the newest ~{log_mb} MB of the app log

What was scrubbed in system.json and logs.txt
  IPv4 / IPv6 addresses, MAC addresses, e-mail addresses, every web / RTSP URL (except GitHub project links),
  user names and passwords inside URLs, tokens, API keys, cookies and Authorization headers, your computer's
  user name in file paths, your computer's host name, and camera names / page URLs / window titles.
  Camera names are shown as cam_1, cam_2, ... in the logs and in system.json.

Never included: passwords from the Keychain / credential store, signing keys or certificates, or any other file.

Please open config.json, system.json and logs.txt and look through them before sharing. If anything private is left, delete it
from the file (or tell us so we can improve the scrubber).
"""


def _checked_json(text):
    """Defence in depth: run the finished report through the scrubber too, and keep it valid JSON."""
    cleaned = scrub_text(text)
    try:
        json.loads(cleaned)
    except ValueError:
        return text
    return cleaned


def build_diagnostics_zip(ctl):
    """Return (zip_bytes, filename) for GET /api/diagnostics/export."""
    terms = _terms(ctl)
    now = datetime.datetime.now()
    logs = "\n".join(scrub_text(line, terms) for line in _tail_lines(ctl)) + "\n"
    report = json.dumps(system_report(ctl, terms), indent=2, sort_keys=True)
    config = json.dumps(labeled_config(getattr(ctl, "config", {}) or {}), indent=2, sort_keys=True)
    readme = README.format(when=now.astimezone().isoformat(timespec="seconds"), log_mb=LOG_TAIL_BYTES // (1024 * 1024)).replace("\n", "\r\n" if platform_compat.is_windows() else "\n")
    buffer = io.BytesIO()
    stamp = (now.year, now.month, now.day, now.hour, now.minute, now.second)
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in (("README.txt", readme), ("system.json", _checked_json(report)),
                              ("config.json", config), ("logs.txt", logs)):
            info = zipfile.ZipInfo(name, date_time=stamp)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            archive.writestr(info, content)
    return buffer.getvalue(), now.strftime("browser2onvif-diagnostics-%Y%m%d-%H%M%S.zip")


def save_diagnostics_zip(ctl, folder=None):
    """Desktop apps whose web view cannot download blobs: write the zip to ~/Downloads and return its path."""
    data, filename = build_diagnostics_zip(ctl)
    folder = folder or os.path.expanduser("~/Downloads")
    if not os.path.isdir(folder):
        folder = app_core.support_dir()
    path = os.path.join(folder, filename)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)
    return path
