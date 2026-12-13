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
from urllib.parse import quote

import app_core
import camera
import overlays
import platform_compat
import updater

ISSUES_URL = f"https://github.com/{updater.REPO}/issues/new"
LOG_LINES = 300
LOG_TAIL_BYTES = 256 * 1024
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
        "_Optional: attach your scrubbed diagnostics .zip (Settings > Diagnostics & Support > Download Diagnostics). "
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
        }
    return rows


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
    except Exception:
        info["build_channel"] = ""
    info["cameras"] = _camera_rows(ctl, terms)
    info["generated_at"] = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    return info


def _tail_lines(ctl):
    lines = []
    try:
        path = app_core.log_path()
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - LOG_TAIL_BYTES))
            lines = handle.read().decode("utf-8", "replace").splitlines()
            if size > LOG_TAIL_BYTES and lines:
                lines = lines[1:]   # the first line is probably cut in half
    except OSError:
        lines = []
    if not lines:
        lines = list(getattr(ctl, "logs", []) or [])
    return lines[-LOG_LINES:]


README = """Browser2ONVIF diagnostics
=========================

Generated: {when}

What this is
  A small report to help debug a problem. It was generated locally on this computer and it was NOT sent anywhere.
  Browser2ONVIF never uploads diagnostics by itself - you decide whether to attach this file to a GitHub issue:
  https://github.com/funnelcloudservices/browser2onvif/issues

What is inside
  README.txt   this file
  system.json  app version, OS / architecture, Docker or native mode, FFmpeg version, detected video encoders and an
               anonymous summary of your cameras (cam_1, cam_2, ...: source type, resolution, FPS, encoder, state)
  logs.txt     the last {lines} lines of the app log

What was scrubbed
  IPv4 / IPv6 addresses, MAC addresses, e-mail addresses, every web / RTSP URL (except GitHub project links),
  user names and passwords inside URLs, tokens, API keys, cookies and Authorization headers, your computer's
  user name in file paths, your computer's host name, and camera names / page URLs / window titles.
  Camera names are shown as cam_1, cam_2, ... in the logs and in system.json.

Please open system.json and logs.txt and look through them before sharing. If anything private is left, delete it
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
    readme = README.format(when=now.astimezone().isoformat(timespec="seconds"), lines=LOG_LINES).replace("\n", "\r\n" if platform_compat.is_windows() else "\n")
    buffer = io.BytesIO()
    stamp = (now.year, now.month, now.day, now.hour, now.minute, now.second)
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in (("README.txt", readme), ("system.json", _checked_json(report)),
                              ("logs.txt", logs)):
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
