"""Opt-in offline alerts: one JSON POST to a webhook (Home Assistant webhook friendly) when a camera goes offline,
comes back, loses its dedicated address or keeps auto-refreshing.

Design rules:
- Off unless the user turns it on AND saves a webhook address. Nothing is written to cameras.json until they save.
- A poller (AlertManager.check, every few seconds) watches each camera runtime. It never touches a camera, so a
  failure here cannot affect streaming; every exception is caught and logged.
- Network I/O happens on one background worker thread (or the HTTP handler thread for "Send test alert"): short
  timeout, one retry. The webhook address is never written to the log.
- Flap protection: at most one alert per camera per event type every 5 minutes, and "back online" is sent only when
  the matching "offline" alert really went out.
"""

import datetime
import json
import queue
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from urllib.parse import urlsplit

DEBOUNCE_SECONDS = 300        # per camera and event type
POLL_SECONDS = 5
TIMEOUT = 5                   # seconds per attempt
RETRY_WAIT = 2                # seconds before the one retry
DEFAULT_STORM_COUNT = 3       # auto-refreshes ...
DEFAULT_STORM_MINUTES = 30    # ... inside this many minutes
EVENTS = ("camera_offline", "camera_online", "address_lost", "refresh_storm", "test")
URL_LIMIT = 500


# ---------------------------------------------------------------- settings (config["alerts"], written only on save)
def _check_url(value):
    url = str(value or "").strip()
    if not url:
        return ""
    parts = urlsplit(url)
    if (parts.scheme not in ("http", "https") or not parts.hostname or len(url) > URL_LIMIT
            or any(ch.isspace() or ord(ch) < 32 for ch in url)):
        raise ValueError("The webhook address must start with http:// or https:// and have no spaces.")
    try:
        parts.port
    except ValueError:
        raise ValueError("The webhook address has an invalid port.") from None
    return url


def _check_int(value, low, high, label):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"{label} must be a whole number.")
    try:
        number = int(str(value).strip())
    except ValueError:
        raise ValueError(f"{label} must be a whole number.") from None
    if not low <= number <= high:
        raise ValueError(f"{label} must be between {low} and {high}.")
    return number


def clean_settings(body):
    """Validate a save request. Only the keys present in body are returned (raises ValueError first)."""
    if not isinstance(body, dict):
        raise ValueError("Alert settings must be an object.")
    values = {}
    if "enabled" in body:
        if not isinstance(body["enabled"], bool):
            raise ValueError("Enabled must be true or false.")
        values["enabled"] = body["enabled"]
    if "webhook_url" in body:
        values["webhook_url"] = _check_url(body["webhook_url"])
    if "storm_count" in body:
        values["storm_count"] = _check_int(body["storm_count"], 2, 50, "The refresh count")
    if "storm_minutes" in body:
        values["storm_minutes"] = _check_int(body["storm_minutes"], 1, 1440, "The refresh window (minutes)")
    return values


def settings_from_config(config):
    """The effective settings with defaults. Read only: config is never changed."""
    saved = (config or {}).get("alerts")
    saved = saved if isinstance(saved, dict) else {}
    try:
        count = _check_int(saved.get("storm_count", DEFAULT_STORM_COUNT), 2, 50, "")
        minutes = _check_int(saved.get("storm_minutes", DEFAULT_STORM_MINUTES), 1, 1440, "")
    except ValueError:
        count, minutes = DEFAULT_STORM_COUNT, DEFAULT_STORM_MINUTES
    return {"enabled": bool(saved.get("enabled")), "webhook_url": str(saved.get("webhook_url") or ""),
            "storm_count": count, "storm_minutes": minutes}


def apply_settings(config, values):
    """Merge validated values into config. Keys appear in cameras.json only after the user saves."""
    section = config.get("alerts")
    if not isinstance(section, dict):
        section = {}
        config["alerts"] = section
    section.update(values)


# ---------------------------------------------------------------- payload and delivery
def build_payload(event, camera_name, camera_id, reason, version, host, now):
    """now: an aware datetime. timestamp is ISO 8601 with the UTC offset."""
    return {"event": event, "camera": camera_name, "camera_id": camera_id, "reason": reason,
            "timestamp": now.isoformat(timespec="seconds"), "app_version": version, "host": host}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None   # a webhook answers directly; never follow it somewhere else


def http_post(url, body, timeout=TIMEOUT):
    """POST JSON. Returns (ok, message). Never raises and never puts the address in the message."""
    if urlsplit(url).scheme not in ("http", "https"):
        return False, "not an http(s) address"
    request = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": "Browser2ONVIF"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout) as response:
            return 200 <= response.status < 300, f"HTTP {response.status}"
    except urllib.error.HTTPError as error:
        return False, f"HTTP {error.code}"
    except Exception as error:   # DNS, refused, timeout, TLS ...
        return False, type(error).__name__


class AlertManager:
    def __init__(self, get_runtimes, get_settings, log, post=http_post, clock=time.monotonic, now=None, version="",
                 host="", submit=None, wait=None):
        """get_runtimes: callable -> {camera id: CameraRuntime}. get_settings: callable -> settings_from_config() dict.
        clock: monotonic seconds. now: aware datetime factory. submit(fn): run fn off the main thread.
        wait(seconds): the pause before the retry. All state is ready before the first check()."""
        self.get_runtimes = get_runtimes
        self.get_settings = get_settings
        self.log = log
        self.post = post
        self.clock = clock
        self.now = now or (lambda: datetime.datetime.now().astimezone())
        self.version = version
        self.host = host
        self.wait = wait or time.sleep
        self._queue = queue.Queue(maxsize=50)
        self._worker = None
        self._worker_lock = threading.Lock()
        self.submit = submit or self._enqueue
        self._status = {}          # camera id -> "online" | "offline" | "other"
        self._lost = {}            # camera id -> address_lost seen last time
        self._last_sent = {}       # (camera id, event) -> clock() of the last accepted alert
        self._offline_sent = set() # cameras with an offline alert that went out (a "recovered" alert may follow)
        self._refresh_count = {}   # camera id -> last auto-refresh counter
        self._refresh_times = {}   # camera id -> deque of clock() times, one per refresh

    # ---- polling -------------------------------------------------------------------------------
    def run(self, stop_event):
        """Thread body; waits on the stop event, so shutdown is immediate."""
        while not stop_event.wait(POLL_SECONDS):
            try:
                self.check()
            except Exception as error:
                self.log(f"Alert monitor error: {type(error).__name__}")

    def check(self):
        """One pass over every camera. Tests call this directly. Never raises."""
        try:
            runtimes = list(self.get_runtimes().items())
            settings = self.get_settings()
        except Exception as error:   # e.g. the runtime dict changed while it was copied; try again next time
            self.log(f"Alert monitor could not read the cameras: {type(error).__name__}")
            return
        for camera_id, runtime in runtimes:
            try:
                self._check_camera(camera_id, runtime, settings)
            except Exception as error:   # one broken camera must not stop the others
                self.log(f"Alert check for a camera failed: {type(error).__name__}")
        gone = set(self._status) - {camera_id for camera_id, _ in runtimes}
        for camera_id in gone:
            for table in (self._status, self._lost, self._refresh_count, self._refresh_times):
                table.pop(camera_id, None)
            self._offline_sent.discard(camera_id)
            for key in [key for key in self._last_sent if key[0] == camera_id]:
                del self._last_sent[key]

    def _check_camera(self, camera_id, runtime, settings):
        lost = bool(runtime.address_lost)
        if runtime.state == "error" or lost:
            status = "offline"
        elif runtime.state == "running":
            status = "online"
        else:
            status = "other"
        previous, was_lost = self._status.get(camera_id), self._lost.get(camera_id, False)
        self._status[camera_id], self._lost[camera_id] = status, lost
        detail = str(getattr(runtime, "detail", "") or "")[:200]

        if status == "offline" and previous != "offline":
            code = "address_lost" if lost else "permission_missing" if "Screen Recording" in detail else "capture_failure"
            self._emit(camera_id, runtime, "camera_offline", detail or code, code, settings)
        if lost and not was_lost:
            self._emit(camera_id, runtime, "address_lost", detail or "The camera's address disappeared from its network interface",
                       "address_lost", settings)
        if status == "online" and camera_id in self._offline_sent:   # also after a restart through "starting"
            if self._emit(camera_id, runtime, "camera_online", "The camera is streaming again", "recovered", settings):
                self._offline_sent.discard(camera_id)
        if status == "other" and runtime.state == "stopped":
            self._offline_sent.discard(camera_id)   # stopped on purpose: no "recovered" alert later
        self._check_refreshes(camera_id, runtime, settings)

    def _check_refreshes(self, camera_id, runtime, settings):
        info = runtime.auto_refresh_info() or {}
        count = int(info.get("count") or 0)
        last = self._refresh_count.get(camera_id, count)   # first sight: whatever happened before is not new
        self._refresh_count[camera_id] = count
        times = self._refresh_times.setdefault(camera_id, deque())
        now = self.clock()
        if count > last:
            times.extend([now] * (count - last))
        window = settings["storm_minutes"] * 60
        while times and now - times[0] > window:
            times.popleft()
        if len(times) >= settings["storm_count"]:
            reason = f"{len(times)} auto-refreshes in {settings['storm_minutes']} minutes"
            if info.get("last_reason"):
                reason += f" (last: {str(info['last_reason'])[:80]})"
            self._emit(camera_id, runtime, "refresh_storm", reason, "refresh_storm", settings)
            times.clear()

    # ---- sending -------------------------------------------------------------------------------
    def _emit(self, camera_id, runtime, event, reason, reason_code, settings):
        """Queue one alert unless alerts are off or the same event went out less than 5 minutes ago. True when queued."""
        if not settings.get("enabled") or not settings.get("webhook_url"):
            return False
        now = self.clock()
        last = self._last_sent.get((camera_id, event))
        if last is not None and now - last < DEBOUNCE_SECONDS:
            return False
        self._last_sent[(camera_id, event)] = now
        if event == "camera_offline":
            self._offline_sent.add(camera_id)
        payload = build_payload(event, runtime.name, camera_id, reason, self.version, self.host, self.now())
        payload["reason_code"] = reason_code
        url = settings["webhook_url"]
        try:
            self.submit(lambda: self._deliver(url, payload))
        except Exception as error:
            self.log(f"Alert {event} for {runtime.name}: could not be queued ({type(error).__name__})")
        return True

    def _deliver(self, url, payload):
        ok, message = self._post_with_retry(url, payload)
        word = "sent" if ok else "failed"
        self.log(f"Alert {payload['event']} for {payload['camera']}: {word} ({message})")

    def _post_with_retry(self, url, payload):
        body = json.dumps(payload).encode("utf-8")
        ok, message = False, "not sent"
        for attempt in range(2):   # one try and one retry
            try:
                ok, message = self.post(url, body, TIMEOUT)
            except Exception as error:   # a post function must never break the worker
                ok, message = False, type(error).__name__
            if ok:
                break
            if attempt == 0:
                try:
                    self.wait(RETRY_WAIT)
                except Exception:
                    pass
        return bool(ok), str(message)

    def send_test(self, url=None):
        """Synchronous 'Send test alert' (called from an HTTP handler thread). Returns (ok, message)."""
        url = _check_url(url) if url else self.get_settings().get("webhook_url", "")
        if not url:
            return False, "Add a webhook address first."
        payload = build_payload("test", "Test alert", "test", "This is a test alert from Browser2ONVIF.",
                                self.version, self.host, self.now())
        payload["reason_code"] = "test"
        ok, message = self._post_with_retry(url, payload)
        self.log(f"Test alert {'sent' if ok else 'failed'} ({message})")
        return ok, message

    # ---- worker thread -------------------------------------------------------------------------
    def _enqueue(self, job):
        with self._worker_lock:
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._work, name="alert-sender", daemon=True)
                self._worker.start()
        try:
            self._queue.put_nowait(job)
        except queue.Full:
            self.log("Alert queue is full; an alert was dropped.")

    def _work(self):
        while True:
            job = self._queue.get()
            try:
                job()
            except Exception as error:
                self.log(f"Alert sender error: {type(error).__name__}")
