"""Talk to a local UniFi console. Secrets stay in the macOS Keychain."""

import hashlib
import http.client
import json
import os
import re
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import platform_compat

SECURITY = "/usr/bin/security"
SERVICE = "Browser2ONVIF"
PASSWORD_ACCOUNT = "unifi-password"
API_KEY_ACCOUNT = "unifi-api-key"


def save_secret(account, secret):
    """Store or replace one Keychain item. An empty secret deletes it.

    The secret is sent to `security -i` on stdin (hex encoded), never as a command
    line argument, so it cannot be read from the process list while it runs.
    On Windows the same item lives in Credential Manager as "Browser2ONVIF:<account>".
    """
    if platform_compat.is_windows():
        import platform_win
        return platform_win.set_secret(account, secret)
    if platform_compat.linux_runtime():   # Docker / headless Linux: 0600 secrets file in the data folder
        import secret_store
        return secret_store.set_secret(account, secret)
    subprocess.run(
        [SECURITY, "delete-generic-password", "-s", SERVICE, "-a", account],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if not secret:
        return True, ""
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", account):
        return False, "Keychain account name is not valid."
    # Hex avoids every quoting problem in security's interactive parser.
    command = (
        f"add-generic-password -s {SERVICE} -a {account} "
        f"-X {secret.encode('utf-8').hex()} -U\n"
    )
    result = subprocess.run(
        [SECURITY, "-i"],
        input=command,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    if result.returncode != 0:
        message = (result.stderr or "Keychain could not store the secret.").strip()
        return False, _redact(message, secret)
    # `security -i` can report a failed command on stderr and still exit 0, so confirm it stuck.
    stored = load_secret(account)
    if stored != secret and stored != secret.encode("utf-8").hex():
        return False, "Keychain did not keep the new secret. Try again, or check Keychain Access."
    return True, ""


def load_secret(account):
    if platform_compat.is_windows():
        import platform_win
        return platform_win.get_secret(account)
    if platform_compat.linux_runtime():
        import secret_store
        return secret_store.get_secret(account)
    result = subprocess.run(
        [SECURITY, "find-generic-password", "-s", SERVICE, "-a", account, "-w"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    if result.returncode != 0:
        return ""
    return result.stdout[:-1] if result.stdout.endswith("\n") else result.stdout


def check(host, username, password, api_key):
    """Ask the console who it is and which cameras it has. Returns a log line."""
    try:
        base = _base(host)
    except ValueError as error:
        return str(error)
    if not base:
        return "Enter the UniFi console address first, for example 192.168.1.1."
    username = (username or "").strip()
    password = (password or "").strip()
    api_key = (api_key or "").strip()
    if not api_key and not (username and password):
        return "Enter an API key, or a local username and password, then check again."
    context = _opener(base)
    api_error = ""
    if api_key:
        info, info_error = _get_json(
            base + "/proxy/protect/integration/v1/meta/info", context, api_key=api_key
        )
        cameras, camera_error = _get_json(
            base + "/proxy/protect/integration/v1/cameras", context, api_key=api_key
        )
        if info is not None or cameras is not None:
            return _summarize(base, info, cameras, "API key")
        api_error = info_error or camera_error or "no response"
        if _PIN_MARK in api_error or not _auth_failure(api_error):
            return f"UniFi console did not answer at {base}. {api_error}"
    if username and password:
        session, login_error = _login(base, username, password, context)
        if session is None:
            if _PIN_MARK in login_error:
                return f"UniFi console did not answer at {base}. {login_error}"
            return _refused(base, username, api_error, login_error, api_key)
        info, _ignored = _get_json(base + "/proxy/protect/api/bootstrap", context, session=session)
        if info is None:
            return f"Signed in as {username}, but Protect did not return its camera list."
        return _summarize(base, info, info.get("cameras"), f"local user {username}")
    return _refused(base, username, api_error, "", api_key)


def _base(host):
    """Normalise the console address to `https://host[:port]`. Raises ValueError otherwise."""
    text = (host or "").strip()
    if not text:
        return ""
    if any(ord(ch) < 33 or ord(ch) == 127 for ch in text):
        raise ValueError("The UniFi console address cannot contain spaces or control characters.")
    if "://" not in text:
        text = "https://" + text
    try:
        parts = urllib.parse.urlsplit(text)
        port = parts.port
    except ValueError:
        raise ValueError("The UniFi console address is not valid.") from None
    if parts.scheme.lower() != "https":
        raise ValueError("The UniFi console address must use https:// (or just the console's IP or name).")
    if not parts.hostname or parts.username is not None or parts.password is not None:
        raise ValueError("The UniFi console address must be a host name or IP, without a user name or password.")
    host_text = parts.hostname
    if ":" in host_text:
        host_text = f"[{host_text}]"
    return f"https://{host_text}" + (f":{port}" if port else "")


# ---------------------------------------------------------------- TLS pinning
# UniFi consoles use self-signed certificates, so a normal CA check cannot work.
# Instead the first certificate we see is pinned (trust on first use) and every
# later connection must present the same one. Nothing is sent before the check.


class PinMismatchError(ssl.SSLError):
    pass


_PIN_MARK = "TLS certificate changed"


def pin_path():
    folder = platform_compat.support_dir_path()
    return os.path.join(folder, "unifi_cert_pin.json")


def _load_pins():
    try:
        with open(pin_path(), encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_pins(pins):
    path = pin_path()
    folder = os.path.dirname(path)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    handle, temp = tempfile.mkstemp(prefix=".unifi_cert_pin.", dir=folder)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(pins, out, indent=2)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    except OSError:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def _pin_key(host, port):
    return f"{host.lower()}:{port}"


def fingerprint(der_cert):
    digest = hashlib.sha256(der_cert).hexdigest()
    return ":".join(digest[i : i + 2] for i in range(0, len(digest), 2))


def pinned_fingerprint(host):
    """Pinned SHA-256 for a console address as the user typed it, or ''."""
    try:
        parts = urllib.parse.urlsplit(_base(host))
    except ValueError:
        return ""
    return str(_load_pins().get(_pin_key(parts.hostname or "", parts.port or 443), ""))


def reset_pin(host):
    """Forget the pinned certificate for a console. The next check pins whatever it presents.

    Only call this on an explicit user action: it re-opens the trust-on-first-use window.
    """
    try:
        parts = urllib.parse.urlsplit(_base(host))
    except ValueError as error:
        return False, str(error)
    if not parts.hostname:
        return False, "Enter the UniFi console address first."
    key = _pin_key(parts.hostname, parts.port or 443)
    pins = _load_pins()
    if key not in pins:
        return True, "No certificate was pinned for that console."
    del pins[key]
    try:
        _save_pins(pins)
    except OSError as error:
        return False, f"Could not update the pinned certificate file ({error})."
    return True, "Forgot the pinned UniFi certificate. The next check will pin the console's current certificate."


class _PinnedConnection(http.client.HTTPSConnection):
    def connect(self):
        super().connect()
        try:
            der = self.sock.getpeercert(binary_form=True)
            if not der:
                raise PinMismatchError("The UniFi console did not present a certificate.")
            seen = fingerprint(der)
            key = _pin_key(self.host, self.port)
            pins = _load_pins()
            known = pins.get(key)
            if known is None:
                pins[key] = seen
                try:
                    _save_pins(pins)
                except OSError:
                    pass  # still connect; the pin is simply not remembered
            elif known != seen:
                raise PinMismatchError(
                    f"The UniFi console's TLS certificate changed (pinned SHA-256 {known}, now {seen}). "
                    "Nothing was sent. If you replaced the console or its certificate, choose "
                    "Reset pinned certificate in the UniFi settings and check again; "
                    "otherwise someone on your network may be impersonating it."
                )
        except Exception:
            self.close()
            raise


class _PinnedHandler(urllib.request.HTTPSHandler):
    def https_open(self, request):
        return self.do_open(_PinnedConnection, request, context=self._context)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: it could forward X-API-KEY or a login to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _opener(base):
    """urllib opener: https only, no redirects, certificate pinned (TOFU)."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE  # replaced by the fingerprint pin in _PinnedConnection
    handler = _PinnedHandler(context=context)
    return urllib.request.build_opener(handler, _NoRedirect())


def _get_json(url, context, api_key="", session=None):
    headers = {"Accept": "application/json"}
    if api_key:
        headers["X-API-KEY"] = api_key
    if session:
        headers["Cookie"] = session["cookie"]
        if session.get("csrf"):
            headers["X-CSRF-Token"] = session["csrf"]
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with context.open(request, timeout=8) as response:
            payload = response.read(2_000_000)
    except urllib.error.HTTPError as error:
        return None, _http_failure(error, [api_key])
    except Exception as error:
        return None, _redact(_describe(error), api_key)
    try:
        return json.loads(payload.decode("utf-8")), ""
    except (UnicodeError, json.JSONDecodeError):
        return None, "Protect returned a response that was not JSON."


def _login(base, username, password, context):
    payload = json.dumps({"username": username, "password": password, "rememberMe": True}).encode()
    request = urllib.request.Request(
        base + "/api/auth/login",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "Browser2ONVIF",
        },
        method="POST",
    )
    try:
        with context.open(request, timeout=8) as response:
            csrf = (response.headers.get("X-CSRF-Token") or response.headers.get("X-Updated-CSRF-Token") or "")
            getter = getattr(response.headers, "get_all", None)
            raw_cookies = getter("Set-Cookie") if getter else [response.headers.get("Set-Cookie") or ""]
            body = response.read(2_000_000)
    except urllib.error.HTTPError as error:
        return None, _http_failure(error, [password, username])
    except Exception as error:
        return None, _redact(_redact(_describe(error), password), username)
    token = ""
    for cookie in raw_cookies or []:
        for part in str(cookie).split(";"):
            item = part.strip()
            if item.upper().startswith("TOKEN="):
                token = item.split("=", 1)[1]
                break
    if not token:
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            payload = {}
        if isinstance(payload, dict):
            token = str(payload.get("token") or payload.get("deviceToken") or "")
    if not token:
        return None, "Protect did not start a session."
    return {"cookie": "TOKEN=" + token, "csrf": csrf or token}, ""


def _summarize(base, info, cameras, how):
    name = ""
    if isinstance(info, dict):
        name = str(info.get("name") or info.get("applicationVersion") or "")
    items = _camera_list(cameras if cameras is not None else info)
    label = name or base
    if not items:
        return f"Connected to {label} with the {how}. Protect returned no cameras."
    shown = ", ".join(items[:8])
    extra = f" and {len(items) - 8} more" if len(items) > 8 else ""
    return f"Connected to {label} with the {how}. Protect has {len(items)} camera(s): {shown}{extra}."


def _camera_list(payload):
    rows = payload
    if isinstance(payload, dict):
        for key in ("data", "cameras", "items"):
            if isinstance(payload.get(key), list):
                rows = payload[key]
                break
        else:
            rows = []
    if not isinstance(rows, list):
        return []
    names = []
    for row in rows:
        if isinstance(row, dict):
            names.append(str(row.get("name") or row.get("id") or "camera"))
        elif row:
            names.append(str(row))
    return names


def _auth_failure(detail):
    return any(code in detail for code in ("401", "403", "404"))


def _refused(base, username, api_error, login_error, api_key=""):
    parts = []
    if api_error:
        length = f", {len(api_key)} characters saved" if api_key else ""
        parts.append(f"rejected the saved API key ({api_error}{length})")
    if login_error:
        who = username or "the local user"
        parts.append(f"rejected {who} ({login_error})")
    reason = " and ".join(parts) or "rejected the saved login"
    return (
        f"{base} {reason}. "
        "The recorder answered that those saved secrets are wrong. "
        "A blank box keeps the old secret, so type the new local password and the full API key again. "
        "Create the key on this recorder under Settings, Control Plane, Integrations. "
        "A UI.com sign-in is a different password."
    )


def _http_failure(error, secrets):
    detail = ""
    try:
        payload = json.loads(error.read().decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError, OSError):
        payload = None
    if isinstance(payload, dict):
        nested = payload.get("error")
        if isinstance(nested, dict):
            detail = str(nested.get("message") or "")
        else:
            detail = str(payload.get("message") or "")
    text = f"HTTP {error.code}"
    if 300 <= error.code < 400:
        text += " (redirect refused)"
    if detail:
        text = f"{text} {detail}"
    for secret in secrets:
        text = _redact(text, secret)
    return text


def _describe(error):
    reason = getattr(error, "reason", None)
    if isinstance(reason, PinMismatchError):
        return str(reason)
    return str(error)


def _redact(text, secret):
    if secret and secret in text:
        return text.replace(secret, "••••")
    return text

# ---------------------------------------------------------------- adopt third-party ONVIF cameras
# Protect's own discovery (WS-Discovery) can list only one camera per computer MAC address, so extra
# Browser2ONVIF cameras that share this Mac's network card never show up. Protect's local API can adopt
# an ONVIF camera directly by "ip:port", which skips discovery altogether. This needs a LOCAL UniFi user
# (a login session plus CSRF token); an integration API key is read-only and cannot adopt.

ADOPT_PATH = "/proxy/protect/api/third-party-cameras/adopt"
BOOTSTRAP_PATH = "/proxy/protect/api/bootstrap"
NEEDS_LOCAL_LOGIN = (
    "Local UniFi username and password are required to adopt cameras (API keys are read-only for adoption). "
    "Add them in UniFi settings and try again."
)
_HOST_KEYS = ("host", "connectionHost", "ip", "ipAddress", "lastKnownHost", "lastKnownIp")


def _redact_all(text, secrets):
    for secret in secrets or ():
        text = _redact(text, secret)
    return text


def _post_json(url, payload, context, session=None, secrets=()):
    """POST JSON with the session cookie and CSRF token. Returns (status, data, error); status 0 = no answer."""
    headers = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "Browser2ONVIF"}
    if session:
        headers["Cookie"] = session["cookie"]
        if session.get("csrf"):
            headers["X-CSRF-Token"] = session["csrf"]
    request = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")

    def keep_csrf(message_headers):
        fresh = message_headers.get("X-Updated-CSRF-Token") if message_headers else ""
        if session is not None and fresh:
            session["csrf"] = fresh

    try:
        with context.open(request, timeout=15) as response:
            body = response.read(2_000_000)
            keep_csrf(response.headers)
            status = getattr(response, "status", None) or response.getcode()
    except urllib.error.HTTPError as error:
        keep_csrf(error.headers)
        try:
            data = json.loads(error.read().decode("utf-8"))
        except (UnicodeError, ValueError, OSError):
            data = None
        return error.code, data if isinstance(data, dict) else None, _http_failure(error, list(secrets))
    except Exception as error:
        return 0, None, _redact_all(_describe(error), secrets)
    try:
        data = json.loads(body.decode("utf-8")) if body else None
    except (UnicodeError, ValueError):
        data = None
    return status, data if isinstance(data, dict) else None, ""


def _host_only(value):
    """'192.168.1.50:8101' or a URL -> '192.168.1.50' (lowercase)."""
    text = str(value or "").strip().lower()
    if "://" in text:
        text = urllib.parse.urlsplit(text).netloc
    if text.startswith("["):
        return text[1:].split("]", 1)[0]
    return text.split(":", 1)[0] if text.count(":") <= 1 else text


def _adopted_hosts(bootstrap):
    """Addresses of the cameras Protect already has, as 'ip' and (when Protect shows one) 'ip:port'."""
    rows = bootstrap.get("cameras") if isinstance(bootstrap, dict) else None
    found = set()
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("isAdopted") is False:
            continue  # discovered but never adopted: not "already in Protect"
        info = row.get("thirdPartyCameraInfo")
        port = str(info.get("port") or "").strip() if isinstance(info, dict) else ""
        for key in _HOST_KEYS:
            value = row.get(key)
            if isinstance(value, str) and value.strip():
                text = value.strip().lower()
                found.add(_host_only(text))
                if "://" not in text and text.count(":") == 1:
                    found.add(text)
                elif port and "://" not in text and ":" not in text:
                    found.add(f"{text}:{port}")
    return found


def _already_in(adopted, camera_host, shared=False):
    key = str(camera_host).strip().lower()
    if key in adopted:
        return True
    # A bare address only proves the camera is there when no other camera shares that address.
    return not shared and _host_only(key) in adopted and not any(
        item.startswith(_host_only(key) + ":") for item in adopted)


def _label(target):
    return str(target.get("name") or target.get("host") or "camera")


def _adopt_failure(status, name, camera_host, error):
    if status == 0:
        return f"Could not reach UniFi Protect to adopt {name}. {error}".strip()
    if status == 400:
        return (f"Protect could not talk to {name} at {camera_host}. Check that the camera is running and that "
                f"the ONVIF user name and password in Browser2ONVIF settings are right. {error}").strip()
    if status == 401:
        return f"UniFi signed us out while adopting {name}. Try again. {error}".strip()
    if status == 403:
        return (f"Protect refused to adopt {name}. Either it rejected the ONVIF user name and password, or the "
                f"UniFi user is not a local admin with Protect access. {error}").strip()
    if status == 404:
        return (f"This Protect version has no direct adopt option. In Protect, open Devices, then choose "
                f"Third-Party Cameras and add {camera_host}. {error}").strip()
    if status == 409:
        return f"Protect says {name} is already adopted or its address is in use. {error}".strip()
    if status >= 500:
        return f"UniFi Protect had an internal error while adopting {name}. Try again in a minute. {error}".strip()
    return f"Protect answered {status} while adopting {name}. {error}".strip()


def _adopt_one(base, context, session, adopted, target):
    name = _label(target)
    camera_host = str(target.get("host") or "").strip()
    camera_pass = str(target.get("password") or "")
    if not re.fullmatch(r"[^\s:/]+:\d{1,5}|\[[0-9A-Fa-f:]+\]:\d{1,5}", camera_host):
        return {"name": name, "host": camera_host, "ok": False, "already_adopted": False,
                "message": f"{name} needs an address and ONVIF port such as 192.168.1.50:8101."}
    if _already_in(adopted, camera_host, bool(target.get("shared_ip"))):
        return {"name": name, "host": camera_host, "ok": True, "already_adopted": True,
                "message": f"{name} is already in UniFi Protect."}
    payload = {"host": camera_host, "username": str(target.get("username") or ""), "password": camera_pass}
    status, _data, error = _post_json(base + ADOPT_PATH, payload, context, session, secrets=(camera_pass,))
    if status in (200, 201, 204):
        adopted.add(camera_host.lower())
        return {"name": name, "host": camera_host, "ok": True, "already_adopted": False,
                "message": f"Adopted {name} in UniFi Protect."}
    message = _redact(_adopt_failure(status, name, camera_host, error), camera_pass)
    return {"name": name, "host": camera_host, "ok": False, "already_adopted": False, "message": message}


def _adopt_session(host, username, password):
    """Validate, pin-check and sign in. Returns (base, context, session, adopted_hosts, error)."""
    try:
        base = _base(host)
    except ValueError as error:
        return "", None, None, set(), str(error)
    if not base:
        return "", None, None, set(), "Enter the UniFi console address first, for example 192.168.1.1."
    username = (username or "").strip()
    password = (password or "").strip()
    if not (username and password):
        return base, None, None, set(), NEEDS_LOCAL_LOGIN
    context = _opener(base)
    session, login_error = _login(base, username, password, context)
    if session is None:
        if _PIN_MARK in login_error:
            return base, context, None, set(), f"UniFi console did not answer at {base}. {login_error}"
        return base, context, None, set(), f"Could not sign in to UniFi as {username}: {login_error}"
    bootstrap, _ignored = _get_json(base + BOOTSTRAP_PATH, context, session=session)
    # Not being able to read the camera list is not fatal: adopting still works, we just cannot pre-check.
    return base, context, session, _adopted_hosts(bootstrap), ""


def adopt_camera(host, username, password, camera_host, camera_user, camera_pass, camera_name=""):
    """Adopt one ONVIF camera by 'ip:port'. Returns {ok, already_adopted, message}."""
    base, context, session, adopted, error = _adopt_session(host, username, password)
    if error:
        return {"ok": False, "already_adopted": False, "needs_login": error == NEEDS_LOCAL_LOGIN or not base,
                "message": error}
    result = _adopt_one(base, context, session, adopted, {
        "name": camera_name, "host": camera_host, "username": camera_user, "password": camera_pass})
    return {"ok": result["ok"], "already_adopted": result["already_adopted"], "message": result["message"]}


def adopt_many(host, username, password, targets):
    """Adopt several cameras with ONE sign-in and ONE camera-list read.

    targets: [{"name", "host": "ip:onvif_port", "username", "password"}]. Returns a summary dict."""
    base, context, session, adopted, error = _adopt_session(host, username, password)
    if error:
        return {"ok": False, "adopted": 0, "already_adopted": 0, "failed": 0, "results": [], "message": error,
                "needs_login": error == NEEDS_LOCAL_LOGIN or not base}
    results = [_adopt_one(base, context, session, adopted, target) for target in targets]
    new = sum(1 for r in results if r["ok"] and not r["already_adopted"])
    already = sum(1 for r in results if r["already_adopted"])
    failed = sum(1 for r in results if not r["ok"])
    parts = [f"Adopted {new}", f"already in Protect {already}", f"failed {failed}"]
    message = ", ".join(parts) + "."
    if failed:
        message += " " + " ".join(r["message"] for r in results if not r["ok"])
    return {"ok": failed == 0 and bool(results), "adopted": new, "already_adopted": already, "failed": failed,
            "results": results, "message": message}


# Read-only adoption status: which of our running cameras Protect already has, so each card's Adopt button can
# say "In Protect", "In Protect · Offline" or "Needs Adoption". Protect 7.x keeps a third-party camera's IP in
# "host" (sometimes "connectionHost") and its ONVIF port in thirdPartyCameraInfo.port; discovered cameras that
# were never adopted are listed too, with isAdopted false.

CAMERAS_PATH = "/proxy/protect/api/cameras"
ADOPTION_STATES = ("adopted", "adopted_offline", "pending", "not_adopted", "unknown")


def _protect_port(row):
    """ONVIF port of a Protect camera row (thirdPartyCameraInfo.port, else the port in host), or ''."""
    info = row.get("thirdPartyCameraInfo")
    port = info.get("port") if isinstance(info, dict) else None
    if port not in (None, ""):
        return str(port).strip()
    for key in ("host", "connectionHost"):
        text = str(row.get(key) or "").strip()
        if "://" not in text and text.count(":") == 1:
            return text.split(":", 1)[1]
    return ""


def _row_ip(row):
    for key in _HOST_KEYS:
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return _host_only(value)
    return ""


def _row_state(row):
    """adopted / adopted_offline / pending for one Protect camera row."""
    if row.get("isAdopted") is True and not row.get("isAdoptedByOther"):
        state = str(row.get("state") or "").upper()
        connected = row.get("isConnected")
        if state == "CONNECTED" or connected is True or (not state and connected is None):
            return "adopted"
        return "adopted_offline"
    return "pending"


def _rows(payload):
    if isinstance(payload, dict):
        payload = payload.get("cameras")
    return [row for row in payload if isinstance(row, dict)] if isinstance(payload, list) else []


def match_adoption(rows, targets):
    """Match our cameras to Protect camera rows by IP and ONVIF port.

    targets: [{"id", "host": "ip:port", "shared_ip"}]. A Protect row with no port only matches a camera that has
    its IP to itself. When several rows match, an adopted one wins over a merely discovered one."""
    rank = {"adopted": 3, "adopted_offline": 2, "pending": 1}
    parsed = []
    for target in targets:
        text = str(target.get("host") or "").strip().lower()
        ip, _sep, port = text.rpartition(":") if text.count(":") == 1 else (text, "", "")
        parsed.append((target, ip, port))
    ip_counts = {}
    for _t, ip, _p in parsed:
        ip_counts[ip] = ip_counts.get(ip, 0) + 1
    result = {}
    for target, ip, port in parsed:
        best = None
        for row in _rows(rows):
            if not ip or _row_ip(row) != ip:
                continue
            row_port = _protect_port(row)
            if row_port:
                if row_port != port:
                    continue
            elif target.get("shared_ip") or ip_counts[ip] > 1:
                continue
            state = _row_state(row)
            if best is None or rank[state] > rank[best[0]]:
                best = (state, row)
        if best is None:
            result[target["id"]] = {"state": "not_adopted", "protect_name": "", "protect_id": ""}
        else:
            result[target["id"]] = {"state": best[0], "protect_name": str(best[1].get("name") or ""),
                                    "protect_id": str(best[1].get("id") or "")}
    return result


def _status_failure(targets, reason):
    return {"ok": False, "reason": reason, "adopted": 0, "total": len(targets), "at": time.time(),
            "cameras": {t["id"]: {"state": "unknown", "protect_name": "", "protect_id": "", "reason": reason}
                        for t in targets}}


def get_adoption_status(host, username, password, targets):
    """Ask Protect which of targets it has. Read-only. Returns {ok, reason, cameras: {id: {state, ...}}, adopted, total}.

    'adopted' counts cameras that are in Protect (online or offline). Any failure marks every camera 'unknown'."""
    targets = [t for t in targets or [] if isinstance(t, dict) and t.get("id")]
    try:
        base = _base(host)
    except ValueError as error:
        return _status_failure(targets, str(error))
    if not base:
        return _status_failure(targets, "No UniFi console is set up. Add one on the NVRs tab to see adoption status.")
    username = (username or "").strip()
    password = (password or "").strip()
    if not (username and password):
        return _status_failure(targets, "Adoption status needs the local UniFi username and password on the NVRs tab.")
    context = _opener(base)
    session, login_error = _login(base, username, password, context)
    if session is None:
        if _PIN_MARK in login_error:
            return _status_failure(targets, f"UniFi console did not answer at {base}. {login_error}")
        return _status_failure(targets, _redact(f"Could not sign in to UniFi as {username}: {login_error}", password))
    payload, error = _get_json(base + CAMERAS_PATH, context, session=session)
    if not _rows(payload):
        boot, boot_error = _get_json(base + BOOTSTRAP_PATH, context, session=session)
        if boot is None and payload is None:
            return _status_failure(targets, f"Could not read the camera list from UniFi Protect. {error or boot_error}".strip())
        payload = boot if _rows(boot) else payload
    cameras = match_adoption(_rows(payload), targets)
    adopted = sum(1 for item in cameras.values() if item["state"] in ("adopted", "adopted_offline"))
    return {"ok": True, "reason": "", "cameras": cameras, "adopted": adopted, "total": len(targets), "at": time.time()}
