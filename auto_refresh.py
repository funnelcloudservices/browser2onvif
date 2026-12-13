"""Per-camera auto-refresh watchdog: pure decision logic (no browser, no sockets, injectable clock).

camera.py feeds it events (fresh frame, renderer crash, reload done) and asks evaluate() what to do.
First draft from aiserver (qwen2.5-coder:14b); reviewed and corrected.
"""
import hashlib
import time
from io import BytesIO

try:
    from PIL import Image
except Exception:  # noqa: BLE001 - no Pillow: frames are compared by hash instead
    Image = None

# Constants
KEYS = ("auto_refresh_crash", "auto_refresh_frozen", "auto_refresh_frozen_minutes", "auto_refresh_timed", "auto_refresh_timed_minutes")
DEFAULTS = {
    "auto_refresh_crash": True,
    "auto_refresh_frozen": False,
    "auto_refresh_frozen_minutes": 10,
    "auto_refresh_timed": False,
    "auto_refresh_timed_minutes": 60
}
MIN_MINUTES = 1
MAX_MINUTES = 1440
BACKOFF_SCHEDULE = (10, 30, 60, 300)  # seconds; the last value repeats
BACKOFF_RESET_AFTER = 120.0  # seconds of healthy frames after an attempt that forget earlier attempts
FROZEN_SAMPLE_SECONDS = 3.0
PROBE_AFTER = 20.0  # seconds without a fresh screenshot before the camera should probe the page
STALL_RELOAD_AFTER = 120.0  # seconds without a fresh screenshot although the page still answers
THUMB_SIZE = (64, 36)
CELL_DELTA = 6

# Reasons
REASON_CRASH = "page crashed"
REASON_HUNG = "page not responding"
REASON_NO_PICTURE = "no picture for 2 minutes"
REASON_FROZEN = "picture frozen"
REASON_TIMED = "timed refresh"

FLAG_KEYS = ("auto_refresh_crash", "auto_refresh_frozen", "auto_refresh_timed")
MINUTE_KEYS = ("auto_refresh_frozen_minutes", "auto_refresh_timed_minutes")


def _whole_minutes(value):
    """A whole number of minutes in range (int, whole float or digit string), else None. bool is not a number here."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
        value = int(value) if value.isdigit() else None
    elif isinstance(value, float):
        value = int(value) if value.is_integer() else None
    elif not isinstance(value, int):
        value = None
    if value is None or not MIN_MINUTES <= value <= MAX_MINUTES:
        return None
    return value


def settings_from_spec(spec):
    """All five settings for a saved camera entry; anything missing or invalid falls back to the defaults. Never mutates spec."""
    result = dict(DEFAULTS)
    if not isinstance(spec, dict):
        return result
    for key in FLAG_KEYS:
        if isinstance(spec.get(key), bool):
            result[key] = spec[key]
    for key in MINUTE_KEYS:
        minutes = _whole_minutes(spec.get(key))
        if minutes is not None:
            result[key] = minutes
    return result

def clean_settings(body):
    if not isinstance(body, dict):
        return {}
    result = {}
    for key in KEYS:
        if key in body:
            value = body[key]
            if key in FLAG_KEYS:
                result[key] = bool(value)
            else:
                minutes = _whole_minutes(value)
                if minutes is None:
                    label = "Frozen-picture" if key == "auto_refresh_frozen_minutes" else "Timed-refresh"
                    raise ValueError(f"{label} minutes must be a whole number from {MIN_MINUTES} to {MAX_MINUTES}.")
                result[key] = minutes
    return result

def describe(settings):
    parts = []
    if settings["auto_refresh_crash"]:
        parts.append("crash recovery on")
    if settings["auto_refresh_frozen"]:
        parts.append(f"frozen picture after {settings['auto_refresh_frozen_minutes']} min")
    if settings["auto_refresh_timed"]:
        parts.append(f"timed every {settings['auto_refresh_timed_minutes']} min")
    return ", ".join(parts) if parts else "off"

def frame_signature(jpeg_bytes):
    if not jpeg_bytes:
        return b""
    if Image:
        try:
            img = Image.open(BytesIO(jpeg_bytes))
            img.draft("L", THUMB_SIZE)
            img = img.convert("L").resize(THUMB_SIZE)
            return b"T" + img.tobytes()
        except Exception:
            pass
    return b"H" + hashlib.blake2b(jpeg_bytes, digest_size=8).digest()

def signatures_differ(a, b):
    if not a or not b:
        return False
    if a[:1] == b"T" and b[:1] == b"T" and len(a) == len(b):
        return any(abs(x - y) >= CELL_DELTA for x, y in zip(a[1:], b[1:]))
    return a != b

class Backoff:
    def __init__(self, schedule=BACKOFF_SCHEDULE, reset_after=BACKOFF_RESET_AFTER):
        self.schedule = schedule
        self.reset_after = reset_after
        self.attempts = 0
        self.next_allowed = 0.0
        self.last_attempt = None

    def ready(self, now):
        return now >= self.next_allowed

    def record_attempt(self, now):
        self.attempts += 1
        self.last_attempt = now
        self.next_allowed = now + self.schedule[min(self.attempts - 1, len(self.schedule) - 1)]
        return self.next_allowed - now

    def note_healthy(self, now):
        """Frames keep flowing: after reset_after seconds with no new attempt the escalation starts over."""
        if self.attempts and self.last_attempt is not None and now - self.last_attempt >= self.reset_after:
            self.attempts = 0
            self.next_allowed = 0.0
            self.last_attempt = None

    def reset(self):
        self.attempts = 0
        self.next_allowed = 0.0
        self.last_attempt = None

class FrozenDetector:
    def __init__(self, minutes):
        self.minutes = minutes
        self.last_signature = None
        self.last_change = None

    def observe(self, signature, now):
        if not signature:
            return
        if self.last_signature is None or signatures_differ(self.last_signature, signature):
            self.last_signature = signature
            self.last_change = now

    def frozen_for(self, now):
        if self.last_change is None:
            return 0
        return now - self.last_change

    def is_frozen(self, now):
        return self.last_change is not None and self.frozen_for(now) >= self.minutes * 60

    def reset(self, now=None):
        self.last_signature = None
        self.last_change = now

    def set_minutes(self, m):
        self.minutes = m

class Watchdog:
    def __init__(self, settings, clock=time.monotonic):
        self.settings = dict(settings)
        self.backoff = Backoff()
        self.detector = FrozenDetector(settings["auto_refresh_frozen_minutes"])
        self.crash_flag = False
        self.last_frame_at = None
        self.started_at = clock()
        self.last_sample_at = None
        self.last_probe_at = None
        self.refresh_count = 0
        self.last_reason = ""
        self.last_refresh_wall = 0.0

    def configure(self, settings):
        self.settings = dict(settings)
        self.detector.set_minutes(settings["auto_refresh_frozen_minutes"])

    def note_frame(self, now):
        self.last_frame_at = now
        self.backoff.note_healthy(now)

    def want_sample(self, now):
        return self.settings["auto_refresh_frozen"] and (self.last_sample_at is None or now - self.last_sample_at >= FROZEN_SAMPLE_SECONDS)

    def note_sample(self, signature, now):
        self.last_sample_at = now
        self.detector.observe(signature, now)

    def note_crash(self):
        self.crash_flag = True

    def mark_started(self, now):
        """The page was (re)loaded: restart every timer. Counts nothing."""
        self.started_at = now
        self.last_frame_at = None
        self.crash_flag = False
        self.last_probe_at = None
        self.last_sample_at = None
        self.detector.reset(now)

    def mark_reloaded(self, reason, now, wall=None):
        """An automatic refresh happened: count it, remember why and when, restart the timers."""
        self.refresh_count += 1
        self.last_reason = reason
        self.last_refresh_wall = wall if wall is not None else time.time()
        self.mark_started(now)

    def evaluate(self, now):
        if self.settings["auto_refresh_crash"] and self.crash_flag:
            if self.backoff.ready(now):
                return (REASON_CRASH, "reload")
            return None
        if self.settings["auto_refresh_crash"]:
            idle = now - (self.last_frame_at if self.last_frame_at is not None else self.started_at)
            if idle >= STALL_RELOAD_AFTER and self.backoff.ready(now):
                return (REASON_NO_PICTURE, "reload")
            if idle >= PROBE_AFTER and self.backoff.ready(now) and (
                    self.last_probe_at is None or now - self.last_probe_at >= PROBE_AFTER):
                return (REASON_HUNG, "probe")
        if self.settings["auto_refresh_frozen"] and self.detector.is_frozen(now) and self.last_frame_at is not None:
            return (f"{REASON_FROZEN} for {self.settings['auto_refresh_frozen_minutes']} min", "reload")
        if self.settings["auto_refresh_timed"] and now - self.started_at >= self.settings["auto_refresh_timed_minutes"] * 60:
            return (f"{REASON_TIMED} (every {self.settings['auto_refresh_timed_minutes']} min)", "reload")
        return None

    def note_probe(self, now):
        """The camera probed the page (it answered): do not probe again for PROBE_AFTER seconds."""
        self.last_probe_at = now

    def record_attempt(self, now):
        return self.backoff.record_attempt(now)

    def status(self):
        return {"count": self.refresh_count, "last_reason": self.last_reason,
                "last_at": self.last_refresh_wall or None}
