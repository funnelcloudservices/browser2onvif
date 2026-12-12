"""File-backed secrets for the Linux runtime (Docker / headless Linux), where there is no macOS Keychain or
Windows Credential Manager.

secrets.json lives in the data folder (B2O_DATA_DIR, /data in Docker), which is created 0700. The file is always
written atomically (temp file created 0600 with O_EXCL, fsync, rename) and re-checked to be 0600. It is not
encrypted at rest: a key would have to sit in the same volume, so file permissions and the volume are the
protection. Secrets are never logged and never returned in error messages.

Same contract as unifi.save_secret / load_secret: set_secret -> (ok, message), get_secret -> str ('' when none).
"""
import json
import os
import re
import threading
import uuid

import platform_compat

FILE_NAME = "secrets.json"
_ACCOUNT = re.compile(r"[A-Za-z0-9._-]{1,64}")
_LOCK = threading.Lock()


def path():
    folder = platform_compat.support_dir_path()
    os.makedirs(folder, mode=0o700, exist_ok=True)
    return os.path.join(folder, FILE_NAME)


def _load(target):
    try:
        with open(target, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}


def _write(target, data):
    temp = f"{target}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    os.chmod(target, 0o600)


def set_secret(account, secret):
    """Store or replace one secret; an empty secret deletes it. Returns (ok, message)."""
    if not _ACCOUNT.fullmatch(str(account or "")):
        return False, "Secret account name is not valid."
    try:
        with _LOCK:
            target = path()
            data = _load(target)
            if secret:
                data[account] = str(secret)
            else:
                data.pop(account, None)
            _write(target, data)
            if _load(target).get(account, "") != (str(secret) if secret else ""):
                return False, "The secrets file did not keep the new secret. Check that the data folder is writable."
    except OSError as error:
        return False, f"The secrets file could not be written ({type(error).__name__}). Check that the data folder is writable."
    return True, ""


def get_secret(account):
    if not _ACCOUNT.fullmatch(str(account or "")):
        return ""
    with _LOCK:
        return _load(path()).get(account, "")


def delete_secret(account):
    return set_secret(account, "")[0]
