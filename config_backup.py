"""Configuration export / import and automatic backups of cameras.json.

- Export: a versioned JSON file (format, schema_version, app_version, exported_at) with the cameras and the global
  settings that make sense on another machine. Secrets stored in cameras.json (today only the alerts webhook
  address) are left out unless the user asks for them. Keychain / Credential Manager items, secrets.json, Chrome
  profiles, signing material and machine-only flags (the "*_saved" markers, open at login, ONVIF login) are never
  part of it.
- Import: read_import() validates every camera with the app's own camera validation (bad entries are skipped with a
  reason), plan_import() builds a preview (added / replaced / removed / unchanged, settings changed, address and
  port conflicts) and the new configuration, without touching anything. The caller applies it after a confirm.
- Backups: write_backup() copies the current cameras.json next to it as cameras.backup-YYYYMMDD-HHMMSS.json (0600),
  skips a copy identical to the newest one, and keeps the newest MAX_BACKUPS.

Nothing here touches the network or a running camera."""
import copy
import datetime
import hashlib
import ipaddress
import json
import os
import re
import uuid

import alerts
import nvr_integrations
import unifi
import updater

SCHEMA_VERSION = 1
FORMAT = "browser2onvif-config"
MAX_BACKUPS = 10
MAX_CAMERAS = 100
MAX_FILE_BYTES = 2_000_000
MODES = ("merge", "replace")

# Global settings that travel with an export (values only; their secrets stay in the Keychain / Credential Manager).
SETTINGS_KEYS = ("start_on_open", "auto_check_updates", "include_prereleases", "update_feed_url", "unifi_host",
                 "unifi_username", "blueiris_host", "blueiris_username", "blueiris_https", "blueiris_verify_tls")
BOOL_KEYS = ("start_on_open", "auto_check_updates", "include_prereleases", "blueiris_https", "blueiris_verify_tls")
ALERT_KEYS = ("enabled", "storm_count", "storm_minutes")
SECRET_ALERT_KEYS = ("webhook_url",)
LABELS = {"start_on_open": "Start cameras when the app opens", "auto_check_updates": "Check for updates automatically",
          "include_prereleases": "Include test builds in update checks", "update_feed_url": "Update feed URL",
          "unifi_host": "UniFi Protect console", "unifi_username": "UniFi Protect username",
          "blueiris_host": "Blue Iris server", "blueiris_username": "Blue Iris username", "blueiris_https": "Blue Iris HTTPS",
          "blueiris_verify_tls": "Blue Iris certificate check", "alerts.enabled": "Offline alerts",
          "alerts.storm_count": "Alert refresh count", "alerts.storm_minutes": "Alert refresh window (minutes)",
          "alerts.webhook_url": "Alert webhook address"}
NOT_INCLUDED = ("Passwords and API keys (they stay in the Keychain / Credential Manager or secrets.json)",
                "Chrome profiles (website sign-ins)", "Open at login, ONVIF login and other settings of this computer",
                "Overlay image files (overlays refer to them by name)")
BACKUP_RE = re.compile(r"cameras\.backup-(\d{8})-(\d{6})(?:-(\d{1,2}))?\.json")
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
HIDDEN = "(hidden)"


def _name(entry):
    value = entry.get("name") if isinstance(entry, dict) else None
    return _CONTROL.sub("", str(value))[:100] if isinstance(value, str) and value.strip() else "(no name)"


def _now(now):
    return now if isinstance(now, datetime.datetime) else datetime.datetime.now().astimezone()


# ---- export ---------------------------------------------------------------------------------------------------
def export_config(config, include_secrets=False, app_version="", now=None):
    """The export document. Never includes Keychain items, profiles or machine-only flags."""
    config = config if isinstance(config, dict) else {}
    settings = {key: copy.deepcopy(config[key]) for key in SETTINGS_KEYS if key in config}
    saved = config.get("alerts")
    if isinstance(saved, dict):
        section = {key: saved[key] for key in ALERT_KEYS if key in saved}
        if include_secrets and saved.get("webhook_url"):
            section["webhook_url"] = saved["webhook_url"]
        if section:
            settings["alerts"] = section
    moment = _now(now).astimezone(datetime.timezone.utc).replace(microsecond=0)
    cameras = [copy.deepcopy(item) for item in config.get("cameras", []) if isinstance(item, dict)]
    return {"format": FORMAT, "schema_version": SCHEMA_VERSION, "app_version": str(app_version or ""),
            "exported_at": moment.strftime("%Y-%m-%dT%H:%M:%SZ"), "includes_secrets": bool(include_secrets),
            "not_included": list(NOT_INCLUDED), "cameras": cameras, "settings": settings}


def export_filename(now=None):
    return _now(now).strftime("browser2onvif-config-%Y%m%d-%H%M%S.json")


# ---- import: validation -----------------------------------------------------------------------------------------
def _clean_text(value, limit, label):
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text.")
    text = value.strip()
    if len(text) > limit or _CONTROL.search(text):
        raise ValueError(f"{label} is too long or has control characters.")
    return text


def clean_settings(raw):
    """(values, skipped): each setting validated on its own with the same checks as the Settings page."""
    values, skipped = {}, []
    raw = raw if isinstance(raw, dict) else {}
    for key in SETTINGS_KEYS:
        if key not in raw:
            continue
        value = raw[key]
        try:
            if key in BOOL_KEYS:
                if not isinstance(value, bool):
                    raise ValueError("must be true or false")
            elif key == "update_feed_url":
                value = updater.clean_settings({"update_feed_url": _clean_text(value, 500, "The feed URL")})["update_feed_url"]
            elif key == "unifi_host":
                value = _clean_text(value, 255, "The console address")
                if value:
                    unifi._base(value)
            elif key == "blueiris_host":
                value = _clean_text(value, 255, "The server address")
                if value:
                    nvr_integrations.parse_host(value, bool(raw.get("blueiris_https")))
            else:
                value = _clean_text(value, 100, "The username")
        except (ValueError, TypeError, AttributeError) as error:
            skipped.append({"key": key, "label": LABELS.get(key, key), "reason": str(error) or "invalid value"})
            continue
        values[key] = value
    section = raw.get("alerts")
    if isinstance(section, dict):
        cleaned = {}
        for key in ALERT_KEYS + SECRET_ALERT_KEYS:
            if key not in section or (key == "webhook_url" and not section[key]):
                continue
            try:
                cleaned.update(alerts.clean_settings({key: section[key]}))
            except (ValueError, TypeError) as error:
                skipped.append({"key": "alerts." + key, "label": LABELS.get("alerts." + key, key), "reason": str(error)})
        if cleaned:
            values["alerts"] = cleaned
    elif section is not None:
        skipped.append({"key": "alerts", "label": "Offline alerts", "reason": "must be an object"})
    return values, skipped


def _clean_ip(value):
    try:
        address = ipaddress.IPv4Address(str(value).strip())
    except (ipaddress.AddressValueError, ValueError):
        return None
    if address.is_loopback or address.is_unspecified or address.is_multicast or address.is_link_local:
        return None
    return str(address)


def read_import(data, clean_camera):
    """Validate an export (or a raw cameras.json / backup). clean_camera(entry, camera_id) -> spec or ValueError.

    Raises ValueError only when the whole file is unusable; bad cameras / settings are skipped with a reason."""
    if not isinstance(data, dict):
        raise ValueError("This is not a Browser2ONVIF configuration file (expected a JSON object).")
    if "format" in data:
        if data.get("format") != FORMAT:
            raise ValueError("This is not a Browser2ONVIF configuration file.")
        version = data.get("schema_version")
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            raise ValueError("The file has no valid schema_version.")
        if version > SCHEMA_VERSION:
            raise ValueError(f"The file was made by a newer Browser2ONVIF (schema {version}). Update the app first.")
        source, raw_settings, cameras = "export", data.get("settings"), data.get("cameras")
        if raw_settings is not None and not isinstance(raw_settings, dict):
            raise ValueError("The file's settings must be an object.")
    elif isinstance(data.get("cameras"), list):
        source, cameras = "backup", data.get("cameras")
        raw_settings = {key: data[key] for key in SETTINGS_KEYS + ("alerts",) if key in data}
    else:
        raise ValueError("This is not a Browser2ONVIF configuration file (no cameras list).")
    if not isinstance(cameras, list):
        raise ValueError("The file's cameras must be a list.")
    if len(cameras) > MAX_CAMERAS:
        raise ValueError(f"The file has {len(cameras)} cameras; at most {MAX_CAMERAS} can be imported.")
    result, skipped, warnings, seen = [], [], [], set()
    for index, entry in enumerate(cameras, 1):
        label = _name(entry)
        if not isinstance(entry, dict):
            skipped.append({"index": index, "name": label, "reason": "not a camera entry"})
            continue
        camera_id = entry.get("id")
        if camera_id is None:
            camera_id = str(uuid.uuid4())
            warnings.append(f"{label}: had no id and gets a new one (it is added, never matched to an existing camera).")
        elif not isinstance(camera_id, str) or not _UUID.fullmatch(camera_id):
            skipped.append({"index": index, "name": label, "reason": "the id is not valid"})
            continue
        camera_id = camera_id.lower()
        if camera_id in seen:
            skipped.append({"index": index, "name": label, "reason": "the same id appears twice in the file"})
            continue
        try:
            spec = clean_camera(dict(entry), camera_id)
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            skipped.append({"index": index, "name": label, "reason": str(error) or "invalid camera entry"})
            continue
        if entry.get("assigned_ip") not in (None, ""):
            address = _clean_ip(entry["assigned_ip"])
            if address:
                spec["assigned_ip"] = address
            else:
                warnings.append(f"{label}: the pinned address is not a usable IPv4 address and is left out.")
        seen.add(camera_id)
        result.append(spec)
    settings, settings_skipped = clean_settings(raw_settings)
    return {"source": source, "cameras": result, "skipped": skipped, "settings": settings,
            "settings_skipped": settings_skipped, "warnings": warnings,
            "includes_secrets": bool(settings.get("alerts", {}).get("webhook_url")),
            "app_version": str(data.get("app_version") or "")[:40] if source == "export" else "",
            "exported_at": str(data.get("exported_at") or "")[:40] if source == "export" else ""}


# ---- import: preview / plan --------------------------------------------------------------------------------------
def _changed_keys(old, new):
    return sorted(key for key in set(old) | set(new) if old.get(key) != new.get(key))


def _shown(key, value):
    if key.endswith("webhook_url"):
        return HIDDEN if value else ""
    return value


def fingerprint(*parts):
    digest = hashlib.sha256()
    for part in parts:
        digest.update(json.dumps(part, sort_keys=True, default=str).encode())
        digest.update(b"\x00")
    return digest.hexdigest()[:32]


def plan_import(current, parsed, mode="merge", ports=None):
    """Preview + new configuration. Nothing is changed: current is only read.

    merge:   cameras in the file are added (new id) or replace the camera with the same id; the others stay.
    replace: the camera list becomes the file's list; cameras not in the file are removed.
    Settings in the file replace the current ones key by key in both modes; settings not in the file (and the ones
    never exported) stay. ports(index) -> (onvif, rtsp) when ports follow the list position (Docker)."""
    if mode not in MODES:
        raise ValueError("Choose Merge or Replace.")
    current = current if isinstance(current, dict) else {}
    old_list = [item for item in current.get("cameras", []) if isinstance(item, dict)]
    old_by_id = {item.get("id"): item for item in old_list}
    imported = []
    for spec in parsed["cameras"]:
        spec = copy.deepcopy(spec)
        previous = old_by_id.get(spec["id"])
        if previous and previous.get("assigned_ip") and "assigned_ip" not in spec:
            spec["assigned_ip"] = previous["assigned_ip"]   # same rule as editing: a pinned address is kept
        imported.append(spec)
    imported_ids = {spec["id"] for spec in imported}
    if mode == "merge":
        by_id = {spec["id"]: spec for spec in imported}
        new_list = [by_id.get(item.get("id"), copy.deepcopy(item)) for item in old_list]
        new_list += [spec for spec in imported if spec["id"] not in old_by_id]
    else:
        new_list = imported

    conflicts, warnings = [], list(parsed.get("warnings", []))
    # Pinned addresses: cameras kept from this computer claim theirs first, then the file's in order. A clash drops
    # the imported pin (reported); nothing on the network changes until the camera is started.
    claimed = {}
    ordered = sorted(range(len(new_list)), key=lambda i: (new_list[i]["id"] in imported_ids, i))
    for index in ordered:
        spec = new_list[index]
        address = spec.get("assigned_ip")
        if not address:
            continue
        other = claimed.get(address)
        if other is None:
            claimed[address] = spec
            continue
        spec.pop("assigned_ip", None)
        conflicts.append({"type": "address", "camera": spec.get("name", ""), "id": spec["id"], "address": address,
                          "other": other.get("name", ""),
                          "message": f"{spec.get('name', '')}: the pinned address {address} is already used by "
                                     f"{other.get('name', '')}. The pin is not imported; this camera gets a free "
                                     "address when it starts. Nothing on the network is changed now."})
    if ports:
        old_index = {item.get("id"): i for i, item in enumerate(old_list)}
        for i, spec in enumerate(new_list):
            j = old_index.get(spec["id"])
            if j is not None and j != i:
                (old_onvif, old_rtsp), (new_onvif, new_rtsp) = ports(j), ports(i)
                conflicts.append({"type": "ports", "camera": spec.get("name", ""), "id": spec["id"],
                                  "message": f"{spec.get('name', '')}: ports move from ONVIF {old_onvif} / RTSP {old_rtsp} "
                                             f"to ONVIF {new_onvif} / RTSP {new_rtsp} (ports follow the list order "
                                             "here). Update your NVR if it uses them."})

    new_ids = {spec["id"] for spec in new_list}
    added, replaced, unchanged = [], [], []
    for spec in new_list:
        if spec["id"] not in imported_ids:
            continue
        previous = old_by_id.get(spec["id"])
        if previous is None:
            added.append({"id": spec["id"], "name": spec.get("name", "")})
        else:
            keys = _changed_keys(previous, spec)
            (replaced if keys else unchanged).append({"id": spec["id"], "name": spec.get("name", ""), "changes": keys})
    removed = [{"id": item.get("id"), "name": item.get("name", "")} for item in old_list if item.get("id") not in new_ids]

    config = copy.deepcopy(current)
    config["cameras"] = new_list
    settings_changed = []
    for key, value in parsed["settings"].items():
        if key == "alerts":
            continue
        if current.get(key) != value:
            settings_changed.append({"key": key, "label": LABELS.get(key, key), "old": current.get(key), "new": value})
            config[key] = value
    wanted = parsed["settings"].get("alerts")
    if wanted:
        section = dict(current.get("alerts")) if isinstance(current.get("alerts"), dict) else {}
        for key, value in wanted.items():
            if section.get(key) != value:
                settings_changed.append({"key": "alerts." + key, "label": LABELS.get("alerts." + key, key),
                                         "old": _shown(key, section.get(key)), "new": _shown(key, value)})
                section[key] = value
        if section.get("enabled") and not section.get("webhook_url"):
            section["enabled"] = False
            warnings.append("Offline alerts stay off: the file has no webhook address and none is saved here.")
        config["alerts"] = section
    return {"mode": mode, "added": added, "replaced": replaced, "unchanged": unchanged, "removed": removed,
            "settings_changed": settings_changed, "conflicts": conflicts, "warnings": warnings,
            "skipped": list(parsed.get("skipped", [])), "settings_skipped": list(parsed.get("settings_skipped", [])),
            "config": config, "fingerprint": fingerprint(current, config, mode)}


def preview_view(plan):
    """The plan without the full new configuration (what the UI shows)."""
    return {key: value for key, value in plan.items() if key != "config"}


# ---- backups ---------------------------------------------------------------------------------------------------
def backup_name(now=None):
    return _now(now).strftime("cameras.backup-%Y%m%d-%H%M%S.json")


def _sort_key(name):
    match = BACKUP_RE.fullmatch(name)
    return (match.group(1), match.group(2), int(match.group(3) or 1)) if match else ("", "", 0)


def _backup_files(folder):
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    found = [name for name in names if BACKUP_RE.fullmatch(name) and os.path.isfile(os.path.join(folder, name))
             and not os.path.islink(os.path.join(folder, name))]
    return sorted(found, key=_sort_key, reverse=True)


def _write_private(path, data):
    temp = f"{path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    os.chmod(path, 0o600)


def write_backup(config_path, now=None, keep=MAX_BACKUPS):
    """Copy the current cameras.json next to it. Returns (name, created): the new name, or the newest existing backup
    when it is identical (created False), or (None, False) when there is no cameras.json yet."""
    try:
        with open(config_path, "rb") as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
    except FileNotFoundError:
        return None, False
    folder = os.path.dirname(os.path.abspath(config_path))
    existing = _backup_files(folder)
    if existing:
        try:
            with open(os.path.join(folder, existing[0]), "rb") as handle:
                if handle.read(MAX_FILE_BYTES + 1) == data:
                    return existing[0], False
        except OSError:
            pass
    name = backup_name(now)
    for counter in range(2, 100):
        if not os.path.exists(os.path.join(folder, name)):
            break
        name = backup_name(now)[:-len(".json")] + f"-{counter}.json"
    _write_private(os.path.join(folder, name), data)
    rotate(folder, keep)
    return name, True


def rotate(folder, keep=MAX_BACKUPS):
    """Delete all but the newest 'keep' backups (only files named like a backup). Returns the deleted names."""
    deleted = []
    for name in _backup_files(folder)[keep:]:
        try:
            os.unlink(os.path.join(folder, name))
            deleted.append(name)
        except OSError:
            pass
    return deleted


def list_backups(folder):
    """Newest first: name, created (local time text), size, camera count and the first few camera names."""
    items = []
    for name in _backup_files(folder):
        match = BACKUP_RE.fullmatch(name)
        stamp = datetime.datetime.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S")
        path = os.path.join(folder, name)
        info = {"name": name, "created": stamp.strftime("%Y-%m-%d %H:%M:%S"), "size": 0, "cameras": None, "camera_names": []}
        try:
            info["size"] = os.path.getsize(path)
            data = read_backup(folder, name)
            cams = [item for item in data.get("cameras", []) if isinstance(item, dict)]
            info["cameras"] = len(cams)
            info["camera_names"] = [_name(item) for item in cams[:6]]
        except (OSError, ValueError):
            info["error"] = "unreadable"
        items.append(info)
    return items


def read_backup(folder, name):
    """Load one backup by its file name (no paths, no links). Raises ValueError / FileNotFoundError."""
    if not isinstance(name, str) or not BACKUP_RE.fullmatch(name):
        raise ValueError("That is not a backup file name.")
    root = os.path.realpath(folder)
    path = os.path.join(root, name)
    if os.path.islink(path) or os.path.dirname(os.path.realpath(path)) != root:
        raise ValueError("That is not a backup file name.")
    if not os.path.isfile(path):
        raise FileNotFoundError("That backup no longer exists.")
    if os.path.getsize(path) > MAX_FILE_BYTES:
        raise ValueError("The backup is too large.")
    with open(path, encoding="utf-8") as handle:
        try:
            data = json.load(handle)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ValueError("The backup is not valid JSON.") from None
    if not isinstance(data, dict):
        raise ValueError("The backup is not a configuration.")
    return data
