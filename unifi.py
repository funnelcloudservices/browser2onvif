"""Talk to a local UniFi console. Secrets stay in the macOS Keychain."""

import hashlib
import http.client
import json
import os
import re
import ssl
import subprocess
import tempfile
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
            csrf = response.headers.get("X-CSRF-Token") or response.headers.get("x-csrf-token") or ""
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
