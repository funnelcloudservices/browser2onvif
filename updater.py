#!/usr/bin/env python3
"""Browser2ONVIF built-in update checker (stdlib only, UI-free).

* Reads the running version (Info.plist B2OVersion, build_info.json / B2O_VERSION, CFBundleShortVersionString)
  or falls back to APP_VERSION.
* Understands two HTTPS feeds: a custom updates.json and the GitHub Releases API (/releases/latest; pre-release builds read /releases).
* Downloads the .dmg to a .part file, verifies its SHA-256 and only then renames it into place.
* Every URL (feed, download, release page, redirect target) must be https://. Redirects to
  localhost / private addresses are refused unless the feed itself lives on such a host.

Nothing here touches cameras.json camera entries or network settings; the four update preferences
are plain top-level keys that ui_server.py stores next to the other app settings.
"""

import hashlib
import ipaddress
import json
import os
import platform
import plistlib
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone

import platform_compat

APP_VERSION = "2.0.0"
REPO = "funnelcloudservices/browser2onvif"
DEFAULT_FEED_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
# /releases/latest never returns a pre-release, so alpha / beta / rc builds read the full list instead.
PRERELEASE_FEED_URL = f"https://api.github.com/repos/{REPO}/releases?per_page=30"
DEFAULT_RELEASES_PAGE = f"https://github.com/{REPO}/releases"

NETWORK_TIMEOUT = 10                  # seconds, connect and every read
MAX_FEED_BYTES = 512 * 1024           # updates.json / GitHub release JSON
MAX_SHA_BYTES = 16 * 1024             # a .dmg.sha256 file
MAX_DOWNLOAD_BYTES = 1024 * 1024 * 1024
MAX_NOTES_CHARS = 20000
CHECK_INTERVAL_SECONDS = 12 * 60 * 60   # automatic checks: shortly after launch, then every 12 hours
FIRST_CHECK_DELAY = 20.0                 # seconds after launch before the first automatic check
ERROR_BACKOFF_SECONDS = 60 * 60          # after a failed automatic check: 1 h, 2 h, 4 h ... (capped at the interval)
UPDATE_CHECK_ENV = "B2O_UPDATE_CHECK"    # "0" / "1": the default for automatic checks when the user has not saved one
MAX_REDIRECTS = 5
CHUNK = 256 * 1024

NO_RELEASES_MESSAGE = "No public releases published yet. Updates will show up here once the first release is out."

_SEMVER = re.compile(
    r"^[vV]?(\d{1,9})(?:\.(\d{1,9}))?(?:\.(\d{1,9}))?"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z.-]+)?$"
)
_SHA256 = re.compile(r"^[0-9a-fA-F]{64}$")


class UpdateError(Exception):
    """Anything that goes wrong while checking or downloading; the message is safe to show the user."""


class NoReleasesError(UpdateError):
    """The feed answered 404 (private repo, or nothing published yet)."""


class RateLimitError(UpdateError):
    """GitHub (or the feed) answered 403 / 429. retry_after: seconds to wait, when the server said so."""

    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


def retry_after_seconds(headers, now=None):
    """Seconds to wait from Retry-After (seconds) or X-RateLimit-Reset (epoch). None when absent or unreadable."""
    now = time.time() if now is None else now
    try:
        value = str(headers.get("Retry-After") or "").strip()
        if value.isdigit():
            return int(value)
        reset = str(headers.get("X-RateLimit-Reset") or "").strip()
        if reset.isdigit() and int(reset) > now:
            return int(int(reset) - now)
    except Exception:
        pass
    return None


class VerificationError(UpdateError):
    """The downloaded file's SHA-256 did not match."""


# ---------------------------------------------------------------- version handling

def _usable_version(value):
    """'v2.0.0-alpha.4' -> '2.0.0-alpha.4'; '' when the value is not a version number."""
    text = str(value or "").strip()
    if text[:1] in ("v", "V"):
        text = text[1:]
    try:
        parse_version(text)
    except ValueError:
        return ""
    return text


def _read_plist_dict(path):
    try:
        with open(path, "rb") as handle:
            data = plistlib.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:  # a missing or damaged plist must never stop the app
        return {}


def get_current_version(info_plist=None, build_info_json=None):
    """The full running version, pre-release tag included (e.g. '2.0.0-alpha.4'). First usable of:

    1. Info.plist B2OVersion (macOS .app). macOS needs CFBundleShortVersionString to stay numeric
       ('2.0.0'), so build_app.sh stamps the full semver string into this custom key.
    2. build_info.json "version" (Windows: next to Browser2ONVIF.exe; Docker: /app/build_info.json),
       then the B2O_VERSION env var (Docker / headless Linux).
    3. Info.plist CFBundleShortVersionString (older builds).
    4. APP_VERSION.
    """
    linux = platform_compat.linux_runtime()
    windows = platform_compat.is_windows()
    plist_path = info_plist
    if not plist_path and not build_info_json and not linux and not windows:
        plist_path = _bundle_info_plist()
    plist_data = _read_plist_dict(plist_path) if plist_path else {}
    found = _usable_version(plist_data.get("B2OVersion"))
    if found:
        return found
    json_path = build_info_json
    if not json_path and not info_plist:
        if linux:
            json_path = platform_compat.build_info_path()   # Docker: /app/build_info.json stamped at image build
        elif windows:
            import platform_win
            json_path = platform_win.find_build_info()
    if json_path:
        import platform_win
        found = _usable_version(platform_win.read_build_info_json(json_path).get("version"))
        if found:
            return found
    if linux and not info_plist and not build_info_json:
        found = _usable_version(os.environ.get("B2O_VERSION"))
        if found:
            return found
    return _usable_version(plist_data.get("CFBundleShortVersionString")) or APP_VERSION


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


def parse_version(value):
    """'v2.1.0', '2.0.1', '2.1.0-beta.1' -> (major, minor, patch, prerelease_identifiers). Raises ValueError."""
    match = _SEMVER.match(str(value or "").strip())
    if not match:
        raise ValueError(f"Not a version number: {str(value)[:40]!r}")
    major, minor, patch, pre = match.groups()
    identifiers = ()
    if pre:
        parts = pre.split(".")
        identifiers = tuple(int(p) if p.isdigit() else p for p in parts)
    return (int(major), int(minor or 0), int(patch or 0), identifiers)


def compare_versions(a, b):
    """-1, 0 or 1. A prerelease is lower than the stable release of the same major.minor.patch."""
    pa, pb = parse_version(a), parse_version(b)
    if pa[:3] != pb[:3]:
        return -1 if pa[:3] < pb[:3] else 1
    ia, ib = pa[3], pb[3]
    if ia == ib:
        return 0
    if not ia:
        return 1
    if not ib:
        return -1
    for x, y in zip(ia, ib):
        if x == y:
            continue
        if isinstance(x, int) and isinstance(y, int):
            return -1 if x < y else 1
        if isinstance(x, int):      # numeric identifiers sort before alphanumeric ones
            return -1
        if isinstance(y, int):
            return 1
        return -1 if x < y else 1
    if len(ia) == len(ib):
        return 0
    return -1 if len(ia) < len(ib) else 1


def is_newer_version(latest, current):
    try:
        return compare_versions(latest, current) > 0
    except ValueError:
        return False


# ---------------------------------------------------------------- URL safety

def is_private_host(host):
    """True for localhost-ish names and loopback / private / link-local / reserved IP literals."""
    name = (host or "").strip().strip("[]").lower().rstrip(".")
    if not name:
        return True
    if name == "localhost" or name.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa")):
        return True
    address = None
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        try:  # odd IPv4 spellings such as 2130706433, 0x7f.1 or 127.1
            address = ipaddress.ip_address(socket.inet_aton(name))
        except (OSError, ValueError):
            address = None
    if address is None:
        return False
    if getattr(address, "ipv4_mapped", None):
        address = address.ipv4_mapped
    return bool(address.is_private or address.is_loopback or address.is_link_local or address.is_reserved
                or address.is_unspecified or address.is_multicast)


def validate_https_url(url, allow_private=False, what="URL"):
    """Return the URL if it is a plain https:// URL (no credentials, no control characters)."""
    text = str(url or "").strip()
    if not text or len(text) > 2048 or re.search(r"[\x00-\x20\x7f]", text):
        raise UpdateError(f"The {what} is empty or not valid.")
    try:
        parsed = urllib.parse.urlsplit(text)
        parsed.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        raise UpdateError(f"The {what} is not valid.")
    if parsed.scheme.lower() != "https":
        raise UpdateError(f"The {what} must start with https:// (got {parsed.scheme or 'no scheme'}://).")
    if not parsed.hostname:
        raise UpdateError(f"The {what} has no host name.")
    if parsed.username is not None or parsed.password is not None:
        raise UpdateError(f"The {what} must not contain a user name or password.")
    if not allow_private and is_private_host(parsed.hostname):
        raise UpdateError(f"The {what} points at a local or private address, which is not allowed.")
    return text


def _host_of(url):
    try:
        return urllib.parse.urlsplit(str(url or "")).hostname or ""
    except ValueError:
        return ""


def user_agent():
    label = "Windows" if platform_compat.is_windows() else ("Docker" if platform_compat.is_docker() else
                                                          ("Linux" if platform_compat.linux_runtime() else "macOS"))
    return f"Browser2ONVIF/{get_current_version()} ({label})"


# ---------------------------------------------------------------- HTTPS plumbing

def _ssl_context():
    return ssl.create_default_context()


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    max_redirections = MAX_REDIRECTS

    def __init__(self, allow_private):
        self.allow_private = allow_private

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_https_url(newurl, self.allow_private, "redirect target")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener(allow_private):
    """An opener that only speaks https (no http/file/ftp handlers, no proxies) and checks every redirect."""
    opener = urllib.request.OpenerDirector()
    for handler in (urllib.request.HTTPSHandler(context=_ssl_context()), _SafeRedirect(allow_private),
                    urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor(),
                    urllib.request.UnknownHandler()):
        opener.add_handler(handler)
    return opener


def open_url(url, allow_private=False, accept="*/*", timeout=None, what="URL"):
    """Open an https URL and return the response (caller closes it). Raises UpdateError with a friendly message."""
    validate_https_url(url, allow_private, what)
    request = urllib.request.Request(url, headers={
        "User-Agent": user_agent(), "Accept": accept, "Accept-Encoding": "identity",
    })
    try:
        return _opener(allow_private).open(request, timeout=timeout or NETWORK_TIMEOUT)
    except urllib.error.HTTPError as error:
        error.close()
        if error.code == 404:
            if what == "update feed URL":
                raise NoReleasesError(NO_RELEASES_MESSAGE)
            raise UpdateError(f"The {what} was not found on the server (HTTP 404).")
        if error.code in (403, 429):
            raise RateLimitError("The update server is limiting requests right now. Try again later.",
                                 retry_after_seconds(error.headers or {}))
        raise UpdateError(f"The update server answered HTTP {error.code}.")
    except urllib.error.URLError as error:
        reason = error.reason
        if isinstance(reason, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(reason):
            raise UpdateError("The update server's TLS certificate could not be verified.")
        if isinstance(reason, UpdateError):
            raise reason
        raise UpdateError("Could not reach the update server. Check your internet connection.")
    except (TimeoutError, socket.timeout):
        raise UpdateError("The update server took too long to answer.")
    except ssl.SSLError:
        raise UpdateError("A secure (TLS) connection to the update server could not be made.")
    except UpdateError:
        raise
    except Exception:  # a check must never crash the app
        raise UpdateError("Could not reach the update server. Check your internet connection.")


def _read_capped(response, limit, what):
    length = response.headers.get("Content-Length")
    try:
        if length is not None and int(length) > limit:
            raise UpdateError(f"The {what} is larger than the {limit // 1024} KB limit.")
    except ValueError:
        pass
    try:
        data = response.read(limit + 1)
    except UpdateError:
        raise
    except Exception:
        raise UpdateError(f"The {what} download was interrupted.")
    if len(data) > limit:
        raise UpdateError(f"The {what} is larger than the {limit // 1024} KB limit.")
    return data


def fetch_json(url, allow_private=False):
    response = open_url(url, allow_private, "application/vnd.github+json, application/json", what="update feed URL")
    try:
        data = _read_capped(response, MAX_FEED_BYTES, "update feed")
    finally:
        response.close()
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise UpdateError("The update feed is not valid JSON.")


def normalize_sha256(value):
    text = str(value or "").strip()
    return text.lower() if _SHA256.match(text) else None


def fetch_sha256(url, allow_private=False):
    """Fetch a '<hex>  file.dmg' style checksum file (16 KB cap) and return the lowercase hex digest."""
    response = open_url(url, allow_private, "text/plain, */*", what="checksum URL")
    try:
        data = _read_capped(response, MAX_SHA_BYTES, "checksum file")
    finally:
        response.close()
    match = re.search(r"(?<![0-9a-fA-F])([0-9a-fA-F]{64})(?![0-9a-fA-F])", data.decode("utf-8", "replace"))
    if not match:
        raise UpdateError("The published checksum file does not contain a SHA-256 value.")
    return match.group(1).lower()


# ---------------------------------------------------------------- feed parsing

def _clean_notes(value):
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    return text[:MAX_NOTES_CHARS]


def _optional_https(url, allow_private, what):
    if url in (None, ""):
        return ""
    return validate_https_url(url, allow_private, what)


def _macos_tuple(text):
    try:
        return tuple(int(p) for p in str(text).split(".")[:3])
    except ValueError:
        return None


def macos_compatible(minimum, running=None):
    """True when the running macOS (platform.mac_ver) is at least 'minimum'; unknown means compatible."""
    wanted = _macos_tuple(minimum) if minimum else None
    have = _macos_tuple(running if running is not None else platform.mac_ver()[0])
    if not wanted or not have:
        return True
    return have >= wanted


def is_prerelease_version(value):
    """True for '2.0.0-alpha.3', '2.1.0-rc.1'; False for '2.0.0' or anything unreadable."""
    try:
        return bool(parse_version(value)[3])
    except ValueError:
        return False


def _pick_from_list(items, include_prereleases=False):
    """GitHub /releases (list) -> the published, non-draft release to offer, or None.

    Stable builds keep the old rule: the newest non-prerelease. Pre-release builds (alpha / beta / rc)
    also see pre-releases and get the highest version number among them all.
    """
    published = [item for item in items if isinstance(item, dict) and not item.get("draft")]
    if not include_prereleases:
        return next((item for item in published if not item.get("prerelease")), None)
    best = None
    for item in published:
        try:
            parse_version(item.get("tag_name"))
        except ValueError:
            continue
        if best is None or compare_versions(item.get("tag_name"), best.get("tag_name")) > 0:
            best = item
    return best


def parse_feed(data, allow_private=False, include_prereleases=False):
    """Normalize either feed format. Returns a dict; raises NoReleasesError / UpdateError."""
    if isinstance(data, list):
        data = _pick_from_list(data, include_prereleases)
        if data is None:
            raise NoReleasesError(NO_RELEASES_MESSAGE)
    if not isinstance(data, dict):
        raise UpdateError("The update feed has an unexpected format.")
    if "tag_name" in data:
        return _parse_github(data, allow_private)
    if "version" in data:
        return _parse_custom(data, allow_private)
    raise UpdateError("The update feed has an unexpected format.")


def _version_field(value):
    text = str(value or "").strip()
    try:
        parse_version(text)
    except ValueError:
        raise UpdateError("The update feed has a version number this app cannot read.")
    return text


def _windows_entry(data):
    """Windows download fields of a custom feed: platforms.windows {...} or windows_download_url / windows_sha256.

    A top-level download_url is only used on Windows when it points at an .exe (never hand a .dmg to Windows).
    """
    platforms = data.get("platforms") if isinstance(data.get("platforms"), dict) else {}
    entry = platforms.get("windows")
    if isinstance(entry, dict) and entry.get("download_url"):
        return {"download_url": entry.get("download_url"), "sha256": entry.get("sha256")}
    if data.get("windows_download_url"):
        return {"download_url": data.get("windows_download_url"), "sha256": data.get("windows_sha256")}
    url = str(data.get("download_url") or "")
    if urllib.parse.urlsplit(url).path.lower().endswith(".exe"):
        return {"download_url": url, "sha256": data.get("sha256")}
    return {"download_url": "", "sha256": None}


def _parse_custom(data, allow_private):
    if platform_compat.is_windows():
        data = dict(data, **_windows_entry(data))
    sha = data.get("sha256")
    if sha not in (None, "") and not normalize_sha256(sha):
        raise UpdateError("The update feed has an invalid SHA-256 value.")
    return {
        "source": "custom",
        "version": _version_field(data.get("version")).lstrip("vV"),
        "published_at": str(data.get("published_at") or "")[:40],
        "release_notes": _clean_notes(data.get("release_notes")),
        "download_url": _optional_https(data.get("download_url"), allow_private, "download URL"),
        "sha256": normalize_sha256(sha),
        "sha256_url": "",
        "release_page_url": _optional_https(data.get("release_page_url"), allow_private, "release page URL"),
        "min_macos_version": str(data.get("min_macos_version") or "")[:16],
    }


def _parse_github(data, allow_private):
    if data.get("draft"):
        raise NoReleasesError(NO_RELEASES_MESSAGE)
    assets = [a for a in (data.get("assets") or []) if isinstance(a, dict)]

    def asset_url(asset):
        return str(asset.get("browser_download_url") or "")

    ext = platform_compat.installer_extension()           # ".exe" on Windows, ".dmg" on macOS
    tag = "windows" if ext == ".exe" else "macos"
    dmgs = [a for a in assets if str(a.get("name") or "").lower().endswith(ext) and asset_url(a)]
    dmgs.sort(key=lambda a: (0 if tag in str(a.get("name")).lower() else 1))
    dmg = dmgs[0] if dmgs else None
    sha_url = ""
    if dmg:
        wanted = str(dmg.get("name")).lower() + ".sha256"
        sums = [a for a in assets if str(a.get("name") or "").lower() == wanted and asset_url(a)]
        sums = sums or [a for a in assets if str(a.get("name") or "").lower().endswith(ext + ".sha256") and asset_url(a)]
        sha_url = asset_url(sums[0]) if sums else ""
    return {
        "source": "github",
        "asset_name": str(dmg.get("name") or "")[:120] if dmg else "",
        "version": _version_field(data.get("tag_name")).lstrip("vV"),
        "tag": str(data.get("tag_name") or "")[:64],
        "published_at": str(data.get("published_at") or "")[:40],
        "release_notes": _clean_notes(data.get("body")),
        "download_url": _optional_https(asset_url(dmg) if dmg else "", allow_private, "download URL"),
        "sha256": None,
        "sha256_url": _optional_https(sha_url, allow_private, "checksum URL"),
        "release_page_url": _optional_https(data.get("html_url"), allow_private, "release page URL"),
        "min_macos_version": "",
    }


# ---------------------------------------------------------------- licence hook

def _parse_when(value):
    """ISO date or datetime ('2026-12-20', '2026-12-20T00:00:00Z', epoch number) -> aware UTC datetime, or None."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(value, timezone.utc)
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return None
    if len(text) <= 10:   # a bare date means "through the end of that day"
        parsed = parsed.replace(hour=23, minute=59, second=59)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def is_eligible_for_update(published_at, updates_until=None):
    """Hook for a future Blue Iris-style licence: 1 year of updates from purchase.

    No licence limit (updates_until is None/empty) -> always eligible. Otherwise a release is eligible
    when it was published on or before updates_until. An unreadable date never locks anybody out.
    """
    limit = _parse_when(updates_until)
    if limit is None:
        return True
    published = _parse_when(published_at)
    if published is None:
        return True
    return published <= limit


# ---------------------------------------------------------------- checking

def check_for_update(feed_url="", current_version=None, updates_until=None, now=None, include_prereleases=False):
    """Live check. Never raises: returns {status: up_to_date|update_available|no_releases|error, ...}.

    By default the release GitHub marks Latest is offered. Alpha / beta builds, or include_prereleases=True,
    look at the newest releases instead and offer the highest version, pre-releases included."""
    current = current_version or get_current_version()
    prerelease_build = is_prerelease_version(current) or bool(include_prereleases)
    url = (feed_url or "").strip() or DEFAULT_FEED_URL
    if url == DEFAULT_FEED_URL and prerelease_build:
        url = PRERELEASE_FEED_URL   # alpha / beta builds (or the opt-in) follow pre-releases too
    result = {"status": "error", "current_version": current, "feed_url": url, "checked_at": now or time.time(),
              "message": ""}
    try:
        validate_https_url(url, True, "update feed URL")
        allow_private = is_private_host(_host_of(url))   # a feed on your own LAN may serve from the LAN
        release = parse_feed(fetch_json(url, allow_private), allow_private, prerelease_build)
        if release["sha256_url"] and release["download_url"]:
            release["sha256"] = fetch_sha256(release["sha256_url"], allow_private)
        latest = release["version"]
        newer = is_newer_version(latest, current)
        eligible = is_eligible_for_update(release["published_at"], updates_until)
        compatible = macos_compatible(release["min_macos_version"])
        result.update({
            "status": "update_available" if newer else "up_to_date",
            "latest_version": latest,
            "published_at": release["published_at"],
            "release_notes": release["release_notes"],
            "download_url": release["download_url"],
            "sha256": release["sha256"],
            "release_page_url": release["release_page_url"],
            "min_macos_version": release["min_macos_version"],
            "macos_compatible": compatible,
            "eligible": eligible,
            "source": release["source"],
            "asset_name": release.get("asset_name", ""),
            "message": "",
        })
        if newer:
            result["message"] = f"Version {latest} is available."
            if not compatible:
                result["message"] += f" It needs macOS {release['min_macos_version']} or newer."
            elif not eligible:
                result["message"] += " It was published after your update period ended."
        else:
            result["message"] = f"Browser2ONVIF {current} is up to date."
    except NoReleasesError as error:
        result.update({"status": "no_releases", "message": str(error)})
    except RateLimitError as error:
        result.update({"status": "error", "message": str(error), "rate_limited": True, "retry_after": error.retry_after})
    except UpdateError as error:
        result.update({"status": "error", "message": str(error)})
    except Exception as error:  # defensive: the UI must always get an answer
        result.update({"status": "error", "message": f"Update check failed ({type(error).__name__})."})
    return result


# ---------------------------------------------------------------- download + verify

def sanitize_filename(url_or_name, extension=None):
    """A safe '<name>.dmg' base name taken from a URL path (or plain name). Windows: '<name>.exe'."""
    ext = extension or platform_compat.installer_extension()
    text = str(url_or_name or "")
    path = urllib.parse.unquote(urllib.parse.urlsplit(text).path) if "://" in text else text
    name = os.path.basename(path.replace("\\", "/"))
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name).lstrip(".-_") or "Browser2ONVIF-update"
    if name.lower().endswith(ext):
        name = name[:-len(ext)]
    name = name.strip("._-")[:100] or "Browser2ONVIF-update"
    return name + ext


def default_download_dir():
    return os.path.expanduser("~/Downloads")


def download_and_verify_update(download_url, expected_sha256=None, dest_dir=None, progress_cb=None,
                               max_bytes=MAX_DOWNLOAD_BYTES, allow_private=False):
    """Stream the .dmg to '<name>.dmg.part', hash it, verify, then atomically rename.

    Returns {path, sha256, verified, size}. A SHA-256 mismatch deletes the .part file and raises
    VerificationError. verified is False only when no expected checksum was supplied.
    """
    expected = None
    if expected_sha256 not in (None, ""):
        expected = normalize_sha256(expected_sha256)
        if not expected:
            raise UpdateError("The expected SHA-256 value is not valid.")
    folder = os.path.abspath(dest_dir or default_download_dir())
    os.makedirs(folder, exist_ok=True)
    final = os.path.join(folder, sanitize_filename(download_url))
    part = final + ".part"
    response = open_url(download_url, allow_private, "application/octet-stream, */*", what="download URL")
    digest = hashlib.sha256()
    size = 0
    handle = None
    try:
        total = None
        try:
            total = int(response.headers.get("Content-Length"))
            if total < 0:
                total = None
        except (TypeError, ValueError):
            total = None
        if total is not None and total > max_bytes:
            raise UpdateError("The update file is larger than this app allows.")
        if os.path.lexists(part):
            os.unlink(part)   # never write through a stale file or symlink
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        handle = os.fdopen(os.open(part, flags, 0o600), "wb")
        if progress_cb:
            progress_cb(0, total)
        while True:
            try:
                chunk = response.read(CHUNK)
            except UpdateError:
                raise
            except Exception:
                raise UpdateError("The download was interrupted.")
            if not chunk:
                break
            size += len(chunk)
            if size > max_bytes:
                raise UpdateError("The update file is larger than this app allows.")
            digest.update(chunk)
            handle.write(chunk)
            if progress_cb:
                progress_cb(size, total)
        if total is not None and size != total:
            raise UpdateError("The download ended early. Try again.")
        if size == 0:
            raise UpdateError("The update file was empty.")
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        handle = None
        actual = digest.hexdigest()
        if expected and actual != expected:
            raise VerificationError(
                "The downloaded file does not match its published SHA-256 checksum, so it was deleted. "
                "Do not install it.")
        os.replace(part, final)
    except BaseException:
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass
        try:
            if os.path.lexists(part):
                os.unlink(part)
        except OSError:
            pass
        raise
    finally:
        response.close()
    return {"path": final, "sha256": actual, "verified": bool(expected), "size": size}


# ---------------------------------------------------------------- settings (top-level keys in the app settings file)

def settings_from_config(config):
    config = config or {}
    try:
        last = float(config.get("last_update_check") or 0)
    except (TypeError, ValueError):
        last = 0.0
    return {
        "auto_check_updates": bool(config.get("auto_check_updates", auto_check_default())),
        "last_update_check": last,
        "skipped_version": str(config.get("skipped_version") or ""),
        "update_feed_url": str(config.get("update_feed_url") or ""),
        "include_prereleases": bool(config.get("include_prereleases", False)),
    }


def auto_check_default(environ=None):
    """Automatic checks when the user has not saved a choice: on in the desktop apps, off in Docker / headless
    Linux. B2O_UPDATE_CHECK=0 / 1 overrides that default (tests and CI set 0); a saved setting always wins."""
    value = str((os.environ if environ is None else environ).get(UPDATE_CHECK_ENV, "")).strip().lower()
    if value in ("0", "false", "no", "off"):
        return False
    if value in ("1", "true", "yes", "on"):
        return True
    return not platform_compat.linux_runtime()


def clean_settings(body, current=None):
    """Validate an update-settings request body; returns only the keys that were supplied. Raises ValueError."""
    body = body or {}
    values = {}
    if "auto_check_updates" in body:
        if not isinstance(body["auto_check_updates"], bool):
            raise ValueError("auto_check_updates must be true or false.")
        values["auto_check_updates"] = body["auto_check_updates"]
    if "include_prereleases" in body:
        if not isinstance(body["include_prereleases"], bool):
            raise ValueError("include_prereleases must be true or false.")
        values["include_prereleases"] = body["include_prereleases"]
    if "skipped_version" in body:
        text = str(body["skipped_version"] or "").strip()
        if text:
            try:
                parse_version(text)
            except ValueError:
                raise ValueError("That is not a version number.")
            text = text.lstrip("vV")
        values["skipped_version"] = text
    if "update_feed_url" in body:
        text = str(body["update_feed_url"] or "").strip()
        if text:
            try:
                validate_https_url(text, True, "update feed URL")
            except UpdateError as error:
                raise ValueError(str(error))
        values["update_feed_url"] = text
    return values


def apply_settings(config, values):
    for key in ("auto_check_updates", "skipped_version", "update_feed_url", "include_prereleases"):
        if key in values:
            config[key] = values[key]
    if "last_update_check" in values:
        config["last_update_check"] = float(values["last_update_check"])


def should_auto_check(settings, now=None, interval_seconds=CHECK_INTERVAL_SECONDS):
    """True only when automatic checks are on and at least interval_seconds passed since the last one."""
    values = settings_from_config(settings)
    if not values["auto_check_updates"]:
        return False
    now = time.time() if now is None else now
    last = values["last_update_check"]
    if last <= 0 or last > now + 60:   # never checked, or a clock that jumped: check again
        return True
    return now - last >= interval_seconds


class UpdateScheduler:
    """When the next automatic check is due (pure bookkeeping: no I/O, no threads; tests use a fake clock).

    After a good answer the next check is interval later (12 h). After a failure it backs off 1 h, 2 h, 4 h ...
    up to the interval, or longer when the server sent Retry-After / X-RateLimit-Reset. record() returns the error
    message only when it differs from the previous one, so an offline Mac does not fill the log."""

    def __init__(self, clock=time.monotonic, interval=CHECK_INTERVAL_SECONDS, first_delay=0.0,
                 error_backoff=ERROR_BACKOFF_SECONDS, max_backoff=CHECK_INTERVAL_SECONDS):
        self.clock = clock
        self.interval = interval
        self.error_backoff = error_backoff
        self.max_backoff = max_backoff
        self.failures = 0
        self.last_error = ""
        self.next_due = clock() + first_delay

    def due(self, enabled):
        return bool(enabled) and self.clock() >= self.next_due

    def record(self, result):
        now = self.clock()
        result = result or {}
        if result.get("status") != "error":
            self.failures, self.last_error = 0, ""
            self.next_due = now + self.interval
            return None
        self.failures += 1
        wait = min(self.max_backoff, self.error_backoff * 2 ** min(self.failures - 1, 16))
        retry = result.get("retry_after")
        if isinstance(retry, (int, float)) and not isinstance(retry, bool) and retry > 0:
            wait = max(wait, min(float(retry), self.max_backoff))
        self.next_due = now + wait
        message = str(result.get("message") or "Update check failed.")
        if message == self.last_error:
            return None
        self.last_error = message
        return message


# ---------------------------------------------------------------- hands-free self-update (macOS .app swap, Windows silent Setup)
# Drafted with a local model (qwen2.5-coder:14b), reviewed and corrected here.
import shutil  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402

APP_BUNDLE_NAME = "Browser2ONVIF.app"
DOCKER_IMAGE = "ghcr.io/funnelcloudservices/browser2onvif"


def find_app_bundle(start=None):
    """The enclosing '<name>.app' (with Contents/Info.plist) of 'start' (default: this file), else None."""
    path = os.path.realpath(start or __file__)
    while True:
        if path.endswith(".app") and os.path.isfile(os.path.join(path, "Contents", "Info.plist")):
            return path
        parent = os.path.dirname(path)
        if parent == path:
            return None
        path = parent


def self_update_plan(bundle=None, platform=None, find=find_app_bundle):
    """{'mode': 'auto'|'manual', 'target': app path|None, 'reason': str}. 'auto' = this build can replace itself."""
    platform = platform or sys.platform
    if platform == "win32":
        if getattr(sys, "frozen", False):
            return {"mode": "auto", "target": None, "reason": ""}
        return {"mode": "manual", "target": None, "reason": "This is not the installed Windows app."}
    if platform != "darwin":
        return {"mode": "manual", "target": None,
                "reason": "Automatic updates are only available in the macOS and Windows apps."}
    bundle = bundle or find()
    if not bundle:
        return {"mode": "manual", "target": None,
                "reason": "Browser2ONVIF is not running from an installed .app (development copy)."}
    real = os.path.realpath(bundle)
    if real.startswith("/Volumes/") or bundle.startswith("/Volumes/"):
        return {"mode": "manual", "target": None,
                "reason": "Browser2ONVIF is running from a disk image. Drag it to Applications first."}
    if os.path.islink(bundle) or not os.path.isdir(real):
        return {"mode": "manual", "target": None, "reason": "The app bundle location could not be trusted."}
    parent = os.path.dirname(real)
    if not os.access(parent, os.W_OK | os.X_OK):
        return {"mode": "manual", "target": None,
                "reason": "This account cannot write to " + parent + ", so the app cannot replace itself."}
    return {"mode": "auto", "target": real, "reason": ""}


def stage_verified_file(src_path, expected_sha256, dest_dir, name):
    """Copy src into dest_dir/name while hashing; delete it and raise unless it matches the published SHA-256.
    A missing checksum is refused outright: nothing unverified is ever staged for installation."""
    expected = normalize_sha256(expected_sha256) if expected_sha256 else None
    if not expected:
        raise UpdateError("There is no valid SHA-256 checksum for this update, so it will not be installed automatically.")
    if not name or name != os.path.basename(name) or name in (".", ".."):
        raise UpdateError("Invalid staging file name.")
    dest = os.path.join(dest_dir, name)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    digest = hashlib.sha256()
    try:
        with open(src_path, "rb") as src, os.fdopen(os.open(dest, flags, 0o600), "wb") as out:
            for chunk in iter(lambda: src.read(1024 * 1024), b""):
                digest.update(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
    except BaseException:
        if os.path.lexists(dest):
            os.unlink(dest)
        raise
    if digest.hexdigest() != expected:
        os.unlink(dest)
        raise VerificationError("The update file changed or does not match its SHA-256 checksum, so it was not installed.")
    return dest


# POSIX sh. Args: $1 DMG  $2 TARGET_APP  $3 BACKUP_APP  $4 MNT (empty dir)  $5 PIDS (space separated)  $6 STATUS_FILE.
# stdout/stderr are the update-helper log. Paths are only ever expanded quoted; nothing is eval'd.
HELPER_SCRIPT = r"""#!/bin/sh
DMG="$1"
TARGET_APP="$2"
BACKUP_APP="$3"
MNT="$4"
PIDS="$5"
STATUS_FILE="$6"
NEW_APP="$MNT/Browser2ONVIF.app"

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*"; }
status() { echo "$1" > "$STATUS_FILE.tmp" && mv -f "$STATUS_FILE.tmp" "$STATUS_FILE"; }
detach() {
    /usr/bin/hdiutil detach "$MNT" -quiet >/dev/null 2>&1 || /usr/bin/hdiutil detach "$MNT" -force -quiet >/dev/null 2>&1
    rmdir "$MNT" 2>/dev/null
}
fail_preflight() { log "preflight failed: $1"; detach; status "failed: $1"; exit 1; }

log "update helper started: target=$TARGET_APP"
/usr/bin/hdiutil attach -nobrowse -readonly -noautoopen -mountpoint "$MNT" "$DMG" >/dev/null 2>&1 \
    || { log "preflight failed: could not mount the update disk image"; status "failed: could not mount the update disk image"; exit 1; }
[ -f "$NEW_APP/Contents/Info.plist" ] || fail_preflight "the update disk image does not contain Browser2ONVIF.app"
NEW_ID=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$NEW_APP/Contents/Info.plist" 2>/dev/null)
OLD_ID=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$TARGET_APP/Contents/Info.plist" 2>/dev/null)
if [ -n "$NEW_ID" ] && [ -n "$OLD_ID" ] && [ "$NEW_ID" != "$OLD_ID" ]; then
    fail_preflight "the update is for a different app ($NEW_ID)"
fi
log "preflight ok"
status "ready"

alive() {
    for p in $PIDS; do
        kill -0 "$p" 2>/dev/null && return 0
    done
    return 1
}
i=0
while alive && [ "$i" -lt 25 ]; do sleep 1; i=$((i + 1)); done
if alive; then
    log "app still running after 25s; asking it to quit"
    for p in $PIDS; do kill -TERM "$p" 2>/dev/null; done
    i=0
    while alive && [ "$i" -lt 10 ]; do sleep 1; i=$((i + 1)); done
    if alive; then
        log "app did not quit after SIGTERM; forcing it"
        for p in $PIDS; do kill -KILL "$p" 2>/dev/null; done
        i=0
        while alive && [ "$i" -lt 5 ]; do sleep 1; i=$((i + 1)); done
    fi
    if alive; then
        log "app did not quit; update aborted, nothing was changed"
        detach
        rm -f "$DMG"
        exit 1
    fi
fi

# Anything still running out of the old bundle (engine, bundled ffmpeg, capture helper) would keep the
# cameras' ports; end it so the new version binds cleanly.
/usr/bin/pkill -TERM -f "$TARGET_APP/Contents/" >/dev/null 2>&1 && sleep 1
/usr/bin/pkill -KILL -f "$TARGET_APP/Contents/" >/dev/null 2>&1
log "swapping app bundle"
rm -rf "$BACKUP_APP"
if mv "$TARGET_APP" "$BACKUP_APP" \
    && /usr/bin/ditto "$NEW_APP" "$TARGET_APP" \
    && [ -f "$TARGET_APP/Contents/Info.plist" ]; then
    /usr/bin/xattr -dr com.apple.quarantine "$TARGET_APP" >/dev/null 2>&1
    rm -rf "$BACKUP_APP"
    detach
    rm -f "$DMG"
    log "update installed; relaunching"
    /usr/bin/open "$TARGET_APP"
    exit 0
fi
log "install failed; restoring the previous version"
rm -rf "$TARGET_APP"
[ -e "$BACKUP_APP" ] && mv "$BACKUP_APP" "$TARGET_APP"
detach
rm -f "$DMG"
/usr/bin/open "$TARGET_APP"
exit 1
"""


def launch_self_update(dmg_path, target_app, pids, work_dir, log_path, popen=None):
    """Write the helper into the private work_dir and start it fully detached (argv only, never a shell string)."""
    popen = popen or subprocess.Popen
    script = os.path.join(work_dir, "apply-update.sh")
    fd = os.open(script, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o700)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(HELPER_SCRIPT)
    mnt = os.path.join(work_dir, "mnt")
    os.makedirs(mnt, mode=0o700, exist_ok=True)
    backup = os.path.join(os.path.dirname(target_app), "." + os.path.basename(target_app) + ".update-old")
    status = os.path.join(work_dir, "status")
    log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(log_fd, "ab", buffering=0) as logfile:
        proc = popen(
            ["/bin/sh", script, dmg_path, target_app, backup, mnt, " ".join(str(int(p)) for p in pids), status],
            stdin=subprocess.DEVNULL, stdout=logfile, stderr=subprocess.STDOUT,
            start_new_session=True, close_fds=True)
    return {"status_file": status, "pid": getattr(proc, "pid", 0), "script": script}


def read_helper_status(status_file, timeout=60, poll=0.25, sleep=time.sleep, clock=time.monotonic):
    """Wait for the helper's preflight verdict: 'ready' or 'failed: <reason>'."""
    deadline = clock() + timeout
    while True:
        if os.path.isfile(status_file):
            with open(status_file, "r", encoding="utf-8") as handle:
                text = handle.read().strip()
            if text:
                return text
        if clock() >= deadline:
            return "failed: the installer helper did not respond"
        sleep(poll)


def windows_install_args(waitpid, log_path):
    """Silent Inno Setup run: waits for this app to exit, then relaunches it (see windows/installer.iss)."""
    return ["/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS", "/RELAUNCH=1",
            "/WAITPID=%d" % int(waitpid), "/LOG=" + str(log_path)]


def launch_windows_installer(setup_path, waitpid, log_path, shell_execute=None):
    """Start the verified Setup.exe elevated (one UAC prompt). Raises UpdateError if Windows refuses."""
    params = subprocess.list2cmdline(windows_install_args(waitpid, log_path))
    if shell_execute is None:
        import ctypes
        shell_execute = ctypes.windll.shell32.ShellExecuteW
    result = shell_execute(None, "runas", str(setup_path), params, None, 1)
    if int(result or 0) <= 32:
        raise UpdateError("Windows did not start the installer. The administrator prompt may have been declined, "
                          "so nothing was changed.")
    return True


def docker_update_info(version):
    """Copyable host commands for the Docker image (a container cannot replace its own image)."""
    tag = re.sub(r"[^A-Za-z0-9._-]", "", str(version or "").lstrip("vV")).lstrip(".-") or "latest"
    image = DOCKER_IMAGE + ":" + tag
    return {"image": image, "commands": [
        {"label": "Docker Compose", "command": "docker compose pull && docker compose up -d"},
        {"label": "Docker run", "command": "docker pull " + image},
        {"label": "Unraid", "command": "Docker tab \u2192 Check for Updates \u2192 Apply Update"},
    ]}
