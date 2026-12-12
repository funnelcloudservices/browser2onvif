"""ONVIF user name / password for Browser2ONVIF cameras.

* Default is admin / admin. A custom password lives only in the macOS Keychain (account
  "onvif_password", service "Browser2ONVIF", written through the stdin helper in unifi.py). The
  settings file keeps just the non-secret user name, the "require authentication" flag and a
  "password saved" marker, as top-level keys (never inside a camera entry).
* ONVIF requests may carry a WS-Security UsernameToken (PasswordText or PasswordDigest) or an HTTP
  Basic header. verify() checks them against the live credentials with constant-time compares.
* "Require ONVIF authentication" is OFF by default so NVRs that were adopted before this setting
  existed keep streaming. While it is off, a client that sends credentials is still checked, but a
  mismatch is only logged (never refused). Turning it on refuses unauthenticated requests, except
  the few pre-authentication calls the ONVIF spec says must stay open (GetSystemDateAndTime, ...).
* The RTSP /live stream is not password protected by this setting.

Passwords are never logged and never returned by the API.
"""

import base64
import hashlib
import hmac
import threading
from xml.etree import ElementTree

import unifi

KEYCHAIN_ACCOUNT = "onvif_password"   # service is unifi.SERVICE ("Browser2ONVIF")
DEFAULT_USERNAME = "admin"
DEFAULT_PASSWORD = "admin"
USERNAME_LIMIT = 64
PASSWORD_LIMIT = 128

CONFIG_KEYS = ("onvif_username", "onvif_require_auth", "onvif_password_saved")

# ONVIF Core: these device-service calls are pre-authentication. NVRs call GetSystemDateAndTime first
# so they can build a correct WS-UsernameToken digest, so it must never need credentials.
PRE_AUTH_ACTIONS = frozenset({
    "GetSystemDateAndTime",
    "GetCapabilities",
    "GetServices",
    "GetServiceCapabilities",
    "GetWsdlUrl",
})

VALID, ABSENT, INVALID = "valid", "absent", "invalid"
WSSE_DIGEST = "PasswordDigest"
_PASSWORD_UNAVAILABLE = None   # a saved password that could not be read: nothing matches (fail closed)


def _clean(value, limit):
    return "".join(ch for ch in str(value if value is not None else "") if ch >= " " and ch != "\x7f").strip()[:limit]


class Credentials:
    """Thread-safe, live credentials shared by every running ONVIF server."""

    def __init__(self):
        self._lock = threading.Lock()
        self._username = DEFAULT_USERNAME
        self._password = DEFAULT_PASSWORD
        self._require_auth = False

    def set(self, username, password, require_auth):
        with self._lock:
            self._username = str(username or DEFAULT_USERNAME)
            self._password = password
            self._require_auth = bool(require_auth)

    def snapshot(self):
        with self._lock:
            return self._username, self._password, self._require_auth


CURRENT = Credentials()


# ---------------------------------------------------------------- settings + Keychain
def settings_from_config(config):
    """What the UI may see. Never the password itself."""
    has_custom = bool(config.get("onvif_password_saved"))
    return {
        "username": _clean(config.get("onvif_username"), USERNAME_LIMIT) or DEFAULT_USERNAME,
        "using_default_password": not has_custom,
        "has_custom_password": has_custom,
        "require_auth": bool(config.get("onvif_require_auth", False)),
    }


def clean_username(value):
    text = _clean(value, USERNAME_LIMIT + 1)
    if not text:
        raise ValueError("Enter an ONVIF user name, or use Reset to Default.")
    if len(text) > USERNAME_LIMIT:
        raise ValueError(f"The ONVIF user name can be at most {USERNAME_LIMIT} characters.")
    if ":" in text:
        raise ValueError("The ONVIF user name cannot contain a colon.")
    return text


def clean_password(value):
    text = str(value if value is not None else "")
    if any(ch < " " or ch == "\x7f" for ch in text):
        raise ValueError("The ONVIF password cannot contain control characters.")
    if len(text) > PASSWORD_LIMIT:
        raise ValueError(f"The ONVIF password can be at most {PASSWORD_LIMIT} characters.")
    return text


def save_password(password):
    """Store (or, when empty, delete) the custom ONVIF password in the Keychain, sent on stdin."""
    return unifi.save_secret(KEYCHAIN_ACCOUNT, password)


def load_password():
    return unifi.load_secret(KEYCHAIN_ACCOUNT)


def effective(config, loader=None):
    """(username, password, require_auth) for this settings dict.

    No saved custom password means admin / admin. A custom password that cannot be read back from the
    Keychain gives password None, which matches nothing, so enforcement fails closed rather than
    quietly falling back to the public default.
    """
    view = settings_from_config(config)
    password = DEFAULT_PASSWORD
    if view["has_custom_password"]:
        try:
            password = (loader or load_password)() or _PASSWORD_UNAVAILABLE
        except Exception:
            password = _PASSWORD_UNAVAILABLE
    return view["username"], password, view["require_auth"]


def apply_to_live(config, loader=None):
    """Point every running ONVIF server at the credentials in this settings dict. True if readable."""
    username, password, require_auth = effective(config, loader)
    CURRENT.set(username, password, require_auth)
    return password is not _PASSWORD_UNAVAILABLE


def preset_view(config):
    """Safe-to-copy facts for NVR presets: no password, only whether it is the default."""
    view = settings_from_config(config)
    return {
        "username": view["username"],
        "using_default_password": view["using_default_password"],
        "require_auth": view["require_auth"],
    }


# ---------------------------------------------------------------- request authentication
def _equal(left, right):
    return hmac.compare_digest(str(left).encode("utf-8"), str(right).encode("utf-8"))


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _basic_header(value):
    """(username, password) from an Authorization: Basic header, or None."""
    parts = str(value or "").split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "basic":
        return None
    try:
        text = base64.b64decode(parts[1].strip(), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return ("", None)
    user, sep, password = text.partition(":")
    return (user, password) if sep else (user, None)


def _wsse_token(body):
    """The UsernameToken in a SOAP header as a dict, or None when there is none / it is unreadable."""
    if not body or b"<!DOCTYPE" in body[:4096].upper() or b"<!ENTITY" in body.upper() or b"UsernameToken" not in body:
        return None
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError:
        return None
    for element in root.iter():
        if _local(element.tag) != "UsernameToken":
            continue
        token = {"username": None, "password": None, "type": "", "nonce": None, "created": None}
        for child in element:
            name = _local(child.tag)
            if name == "Username":
                token["username"] = (child.text or "").strip()
            elif name == "Password":
                token["password"] = child.text or ""
                token["type"] = (child.get("Type") or "").rsplit("#", 1)[-1].rsplit("/", 1)[-1]
            elif name == "Nonce":
                token["nonce"] = (child.text or "").strip()
            elif name == "Created":
                token["created"] = (child.text or "").strip()
        return token
    return None


def digest_for(nonce_b64, created, password):
    """Base64(SHA1(nonce_bytes + created_bytes + password_bytes)), the ONVIF PasswordDigest."""
    nonce = base64.b64decode(nonce_b64, validate=True)
    raw = nonce + str(created).encode("utf-8") + str(password).encode("utf-8")
    return base64.b64encode(hashlib.sha1(raw, usedforsecurity=False).digest()).decode("ascii")


def _check_wsse(token, username, password):
    user_ok = token["username"] is not None and _equal(token["username"], username)
    if password is _PASSWORD_UNAVAILABLE or token["password"] is None:
        return False
    if token["type"] == WSSE_DIGEST:
        if not token["nonce"] or token["created"] is None:
            return False
        try:
            expected = digest_for(token["nonce"], token["created"], password)
        except ValueError:
            return False
        secret_ok = _equal(token["password"].strip(), expected)
    else:  # PasswordText, or no Type attribute (the spec default is text)
        secret_ok = _equal(token["password"], password)
    return user_ok and secret_ok


def verify(headers, body, credentials=None):
    """VALID, INVALID or ABSENT for one request. Never raises, never logs.

    credentials: a (username, password, require_auth) tuple, default the live CURRENT credentials.
    WS-UsernameToken in the SOAP body wins over an HTTP Basic header when both are present.
    """
    username, password, _ = credentials if credentials is not None else CURRENT.snapshot()
    token = _wsse_token(body)
    if token is not None:
        return VALID if _check_wsse(token, username, password) else INVALID
    basic = _basic_header(headers.get("Authorization") if headers is not None else "")
    if basic is not None:
        user, secret = basic
        if secret is None or password is _PASSWORD_UNAVAILABLE:
            return INVALID
        ok_user = _equal(user, username)
        ok_pass = _equal(secret, password)
        return VALID if ok_user and ok_pass else INVALID
    return ABSENT


def decide(action, outcome, require_auth):
    """What to do with a request: "allow", "allow-mismatch" (logged only) or "deny"."""
    if action in PRE_AUTH_ACTIONS:
        return "allow"
    if outcome == VALID:
        return "allow"
    if require_auth:
        return "deny"
    return "allow-mismatch" if outcome == INVALID else "allow"
