"""Opt-in expiry for alpha / beta test builds.

`build_app.sh --channel beta|alpha` (optionally `--expires-days N`) stamps three keys into the app's Info.plist:

    B2OBuildChannel   release | beta | alpha
    B2OBuildDate      UTC, YYYY-MM-DDTHH:MM:SSZ
    B2OExpiresAt      UTC, YYYY-MM-DDTHH:MM:SSZ   (left out of release builds)

A normal release build has no B2OExpiresAt, so it never expires. Running from source (not inside an .app) never
expires either, and a missing or damaged plist fails open: a stamp problem must never stop the app opening.

When a build is expired the app only refuses to START cameras (see ui_server.py). It never touches cameras.json,
and the update routes, /api/state and Settings stay fully usable so a tester can fetch a newer build.

Testing hooks (never used unless explicitly set in the environment):
    B2O_TEST_CHANNEL      overrides B2OBuildChannel
    B2O_TEST_EXPIRES_AT   overrides B2OExpiresAt (ISO-8601, UTC if no offset is given)
"""
import datetime
import math
import os
import plistlib

import platform_compat

CHANNELS = ("release", "beta", "alpha")
WARNING_DAYS = 7
DEFAULT_DAYS = {"release": 0, "beta": 60, "alpha": 30}
EXPIRED_MESSAGE = "This {channel} build has expired. Please check for updates to download a newer version."

PLIST_CHANNEL = "B2OBuildChannel"
PLIST_BUILD_DATE = "B2OBuildDate"
PLIST_EXPIRES_AT = "B2OExpiresAt"
ENV_CHANNEL = "B2O_TEST_CHANNEL"
ENV_EXPIRES_AT = "B2O_TEST_EXPIRES_AT"


def parse_iso(value):
    """'2026-12-12T18:30:00Z' (or a date, or an offset form) -> aware UTC datetime, or None when unusable."""
    text = str(value or "").strip()
    if not text:
        return None
    if text[-1] in "zZ":
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def format_iso(moment):
    return moment.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def clean_channel(value):
    text = str(value or "").strip().lower()
    return text if text in CHANNELS else "release"


def _bundle_info_plist():
    here = os.path.dirname(os.path.abspath(__file__))
    current = here
    for _ in range(4):
        if os.path.basename(current) == "Contents" and current.endswith(".app/Contents"):
            candidate = os.path.join(current, "Info.plist")
            return candidate if os.path.isfile(candidate) else None
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return None


def _windows_build_info(build_info_json=None):
    """build_info.json (next to Browser2ONVIF.exe) mapped onto the Info.plist key names. Never raises."""
    import platform_win
    path = build_info_json or platform_win.find_build_info()
    data = platform_win.read_build_info_json(path) if path else {}
    return {PLIST_CHANNEL: data.get("channel"), PLIST_BUILD_DATE: data.get("build_date"),
            PLIST_EXPIRES_AT: data.get("expires_at")}


def read_build_info(info_plist=None, build_info_json=None):
    # macOS reads the Info.plist of the app; Windows reads build_info.json next to Browser2ONVIF.exe.
    """-> {'channel', 'build_date', 'expires_at'} as raw strings (None when absent). Never raises."""
    info = {}
    if not info_plist and not build_info_json and platform_compat.linux_runtime():
        build_info_json = platform_compat.build_info_path()   # Docker: /app/build_info.json stamped at image build
    path = info_plist or _bundle_info_plist()
    if build_info_json or (not info_plist and platform_compat.is_windows()):
        info = _windows_build_info(build_info_json)
        path = None
    if path:
        try:
            with open(path, "rb") as handle:
                info = plistlib.load(handle)
        except Exception:  # a missing or damaged plist must never stop the app
            info = {}
    channel = clean_channel(info.get(PLIST_CHANNEL))
    build_date = str(info.get(PLIST_BUILD_DATE) or "").strip() or None
    expires_at = str(info.get(PLIST_EXPIRES_AT) or "").strip() or None
    test_channel = os.environ.get(ENV_CHANNEL, "").strip()
    if test_channel:
        channel = clean_channel(test_channel)
    test_expires = os.environ.get(ENV_EXPIRES_AT, "").strip()
    if test_expires:
        expires_at = test_expires
    return {"channel": channel, "build_date": build_date, "expires_at": expires_at}


def _as_datetime(now):
    if now is None:
        return datetime.datetime.now(datetime.timezone.utc)
    if isinstance(now, (int, float)):
        return datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=datetime.timezone.utc)
    return now.astimezone(datetime.timezone.utc)


def expired_message(channel):
    channel = clean_channel(channel)
    return EXPIRED_MESSAGE.format(channel=channel)


def get_build_expiry_status(now=None, info_plist=None, build_info_json=None):
    """Current build channel / expiry. `now` may be a datetime or epoch seconds (tests)."""
    info = read_build_info(info_plist, build_info_json)
    moment = _as_datetime(now)
    expires = parse_iso(info["expires_at"])   # an unreadable stamp is treated as "no expiry" (fail open)
    status = {
        "channel": info["channel"],
        "build_date": info["build_date"],
        "expires_at": format_iso(expires) if expires else None,
        "days_remaining": None,
        "warning": False,
        "expired": False,
        "message": "",
    }
    if expires is None:
        return status
    seconds = (expires - moment).total_seconds()
    if seconds <= 0:
        status.update(expired=True, days_remaining=0, message=expired_message(info["channel"]))
        return status
    days = int(math.ceil(seconds / 86400.0))
    status.update(days_remaining=days, warning=days <= WARNING_DAYS)
    return status
