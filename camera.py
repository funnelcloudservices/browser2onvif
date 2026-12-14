"""One camera source published as an ONVIF camera.

Sources: a webpage rendered by Chrome (default, unchanged), or a Mac app window / display captured by
the native ScreenCaptureKit helper `b2o-screencap`. Every source feeds the same JPEG -> ffmpeg ->
RTSP/ONVIF pipeline.
"""

import base64
import functools
import json
import os
import platform
import shutil
import signal
import struct
import sys
import subprocess
import threading
import time
import urllib.parse
import zlib

import auto_refresh
import audio
import camera_windows
import cdp
import crop
import page_actions
import netutil
import onvif_server
import overlays
import platform_compat
import process_guard
import rtsp_server

WIDTH = 1280
HEIGHT = 720
FPS = 10  # webpage cameras (unchanged)
SCREENSHOT_TIMEOUT = 0.3  # seconds to wait for Chrome's screenshot reply before moving on
# Headless Chromium in Docker renders on the CPU (SwiftShader), so one screenshot can take well over a second.
DOCKER_SCREENSHOT_TIMEOUT = 2.0
FIRST_FRAME_TIMEOUT = 5.0  # the first screenshot waits longer: Chrome may still be laying out the page
WINDOW_POLL_SECONDS = 0.5  # how often a visible Chrome window's size is checked
SCREENSHOT_STALE_AFTER = 15.0  # give up on an unanswered screenshot request and ask again
MAX_URL_LENGTH = 2048

SOURCE_TYPES = ("webpage", "window", "display")
SCREEN_FPS_DEFAULT = 15
SCREEN_FPS_MIN = 5
SCREEN_FPS_MAX = 30
SCREEN_JPEG_QUALITY = "0.75"
MAX_FRAME_BYTES = 16 * 1024 * 1024
HELPER_NAME = "b2o-screencap"
_SHUTDOWN_LOCK = threading.Lock()
HELPER_EXIT = {
    2: "the capture helper rejected its options",
    3: "the window or display is not available (closed, minimized away, or unplugged)",
    4: "Screen Recording permission is not granted. Allow Browser2ONVIF in System Settings > Privacy & Security > Screen Recording, then reopen the app",
    5: "Mac window and display cameras need macOS 12.3 or later",
    6: "screen capture failed",
}


PERMISSION_POLL_SECONDS = 10   # how often an offline camera re-checks Screen Recording permission


class CapturePermissionDenied(RuntimeError):
    """macOS Screen Recording is not granted. Retrying cannot help until the user allows it."""


def validate_page_url(value):
    """Return a safe http(s) URL for a webpage camera, or raise ValueError.

    Accepts a bare host ("example.com/live") and prefixes https://. Rejects every other
    scheme (file:, chrome:, javascript:, data: ...), anything that could be read as a
    Chrome command-line switch, and control characters.
    """
    text = str(value or "").strip()
    if not text:
        raise ValueError("Enter the web page address.")
    if len(text) > MAX_URL_LENGTH:
        raise ValueError("That web page address is too long.")
    if text.startswith("-"):
        raise ValueError("A web page address cannot start with a dash.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ValueError("A web page address cannot contain control characters.")
    if "://" not in text:
        text = "https://" + text
    try:
        parts = urllib.parse.urlsplit(text)
        parts.port  # noqa: B018 - raises ValueError for a bad port
    except ValueError:
        raise ValueError("That is not a valid web page address.") from None
    if parts.scheme.lower() not in ("http", "https"):
        raise ValueError("Only http:// and https:// web pages can be used.")
    if not parts.hostname:
        raise ValueError("That web page address has no host name.")
    return text


def source_type(spec):
    """Cameras saved before screen capture existed have no source_type: they are webpages."""
    value = spec.get("source_type") or "webpage"
    return value if value in SOURCE_TYPES else "webpage"


def screen_fps(spec):
    try:
        value = int(spec.get("fps") or SCREEN_FPS_DEFAULT)
    except (TypeError, ValueError):
        value = SCREEN_FPS_DEFAULT
    return max(SCREEN_FPS_MIN, min(SCREEN_FPS_MAX, value))


# ---- per-camera stream settings (resolution, frame rate, fit) --------------------------------
# cameras.json entries written before these existed have no width/height/fps/fit: they keep the old fixed
# 1280x720 stream (10 fps webpage, 15 fps screen sources) because every reader falls back to the defaults.
MIN_WIDTH, MAX_WIDTH = 320, 4096
MIN_HEIGHT, MAX_HEIGHT = 240, 2160
WEB_FPS_MIN, WEB_FPS_MAX = 1, 30
FIT_MODES = ("fit", "stretch", "fill")   # fill: scale up and trim the edges instead of adding bars (webpage cameras)
DEFAULT_FIT = "fit"
BASE_BITRATE_KBPS = 2500  # the bitrate of the original 1280x720 stream; larger streams scale up from it
# H.264 levels (name, level_idc, max macroblocks per frame, max macroblocks per second), smallest first.
H264_LEVELS = (
    ("3.1", 31, 3600, 108000),
    ("4.0", 40, 8192, 245760),
    ("4.2", 42, 8704, 522240),
    ("5.0", 50, 22080, 589824),
    ("5.1", 51, 36864, 983040),
    ("5.2", 52, 36864, 2073600),
)


def even_dimension(value):
    """H.264 yuv420p needs even width and height."""
    value = int(value)
    return value - value % 2


def fps_limits(kind):
    return (WEB_FPS_MIN, WEB_FPS_MAX) if kind == "webpage" else (SCREEN_FPS_MIN, SCREEN_FPS_MAX)


def clean_resolution(body):
    """(width, height) from an API body, rounded down to even numbers, or None when the body sets neither.

    Raises ValueError for non-numbers or sizes outside 320x240 .. 4096x2160."""
    raw_width, raw_height = body.get("width"), body.get("height")
    if raw_width in (None, "") and raw_height in (None, ""):
        return None
    try:
        if isinstance(raw_width, bool) or isinstance(raw_height, bool):
            raise ValueError
        width, height = int(float(raw_width)), int(float(raw_height))
    except (TypeError, ValueError):
        raise ValueError("Width and height must be whole numbers.") from None
    if not MIN_WIDTH <= width <= MAX_WIDTH:
        raise ValueError(f"Width must be between {MIN_WIDTH} and {MAX_WIDTH}.")
    if not MIN_HEIGHT <= height <= MAX_HEIGHT:
        raise ValueError(f"Height must be between {MIN_HEIGHT} and {MAX_HEIGHT}.")
    return even_dimension(width), even_dimension(height)


def clean_fps(body, kind):
    """The validated frame rate from an API body, or None when a webpage body does not set one."""
    low, high = fps_limits(kind)
    raw = body.get("fps")
    if raw in (None, "") and kind == "webpage":
        return None
    try:
        if isinstance(raw, bool):
            raise ValueError
        value = int(raw or SCREEN_FPS_DEFAULT)
    except (TypeError, ValueError):
        raise ValueError("Frame rate must be a number.") from None
    if not low <= value <= high:
        raise ValueError(f"Frame rate must be between {low} and {high}.")
    return value


def clean_fit(body):
    """"fit" / "stretch" from an API body, or None when it is not set."""
    raw = body.get("fit")
    if raw in (None, ""):
        return None
    if raw not in FIT_MODES:
        raise ValueError("Fit must be 'fit' (keep the aspect ratio), 'stretch' or 'fill' (trim the edges).")
    return raw


def stream_size(spec):
    """The camera's configured (width, height); the original 1280x720 when the entry has none (or garbage)."""
    try:
        width, height = int(spec.get("width")), int(spec.get("height"))
    except (TypeError, ValueError):
        return WIDTH, HEIGHT
    if not (MIN_WIDTH <= width <= MAX_WIDTH and MIN_HEIGHT <= height <= MAX_HEIGHT):
        return WIDTH, HEIGHT
    return even_dimension(width), even_dimension(height)


def stream_fps(spec):
    """Capture / encode frame rate: webpages default to 10, screen sources to 15 (as before)."""
    if source_type(spec) != "webpage":
        return screen_fps(spec)
    try:
        value = int(spec.get("fps") or FPS)
    except (TypeError, ValueError):
        value = FPS
    return max(WEB_FPS_MIN, min(WEB_FPS_MAX, value))


def stream_fit(spec):
    return spec.get("fit") if spec.get("fit") in FIT_MODES else DEFAULT_FIT


def h264_level(width, height, fps):
    """(name, level_idc) of the smallest H.264 level that can carry width x height at fps."""
    blocks = ((width + 15) // 16) * ((height + 15) // 16)
    for name, idc, max_frame, max_rate in H264_LEVELS:
        if blocks <= max_frame and blocks * fps <= max_rate:
            return name, idc
    return H264_LEVELS[-1][0], H264_LEVELS[-1][1]


def stream_bitrate_kbps(width, height):
    """2500 kbps for 1280x720 (unchanged); bigger frames get more, on a gentler-than-linear curve."""
    kbps = BASE_BITRATE_KBPS * ((width * height) / float(WIDTH * HEIGHT)) ** 0.75
    return int(max(800, min(20000, round(kbps / 100.0) * 100)))


def fit_filter(width, height, fit):
    """The ffmpeg video filter that turns any input frame size into exactly width x height."""
    if fit == "stretch":
        return f"scale={width}:{height}"
    if fit == "fill":
        return f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height}"
    return (f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black")


def screencap_path():
    """The bundled ScreenCaptureKit helper (Contents/Resources/b2o-screencap), or None.

    Windows: ffmpeg itself captures displays (ddagrab / gdigrab) and windows (gdigrab), so it is the helper.
    """
    if platform_compat.is_windows() and not os.environ.get("BROWSER2ONVIF_SCREENCAP"):
        return ffmpeg_path()
    override = os.environ.get("BROWSER2ONVIF_SCREENCAP")
    here = os.path.dirname(os.path.abspath(__file__))
    for candidate in (override, os.path.join(here, HELPER_NAME), os.path.join(here, "macos_shell", HELPER_NAME)):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def screencap_supported():
    """(ok, reason). ScreenCaptureKit needs macOS 12.3+; a test override skips the OS check."""
    if platform_compat.linux_runtime():
        return False, DOCKER_SCREEN_MESSAGE
    if os.environ.get("BROWSER2ONVIF_SCREENCAP"):
        return True, ""
    if platform_compat.is_windows():
        return (True, "") if ffmpeg_path() else (False, "The bundled ffmpeg.exe is missing, so window and display capture is not available.")
    if sys.platform != "darwin":
        return False, "Mac window and display cameras only work on macOS."
    try:
        parts = [int(x) for x in (platform.mac_ver()[0] or "0").split(".")[:2]]
    except ValueError:
        parts = [0]
    while len(parts) < 2:
        parts.append(0)
    if tuple(parts) < (12, 3):
        return False, HELPER_EXIT[5] + "."
    return True, ""


DOCKER_SCREEN_MESSAGE = ("Docker and headless Linux capture webpages only. App Window and Display cameras need the "
                         "macOS or Windows app.")


def screencap_command(helper, spec, fps):
    kind = source_type(spec)
    width, height = stream_size(spec)
    common = ["--fps", str(fps), "--width", str(width), "--height", str(height),
              "--quality", SCREEN_JPEG_QUALITY, "--exit-on-stdin-eof"]
    if kind == "display":
        return [helper, "--capture-display", str(int(spec.get("display_id") or 0))] + common
    command = [helper, "--capture-window", str(int(spec.get("window_id") or 0))]
    app = str(spec.get("bundle_id") or spec.get("app_name") or "")
    title = str(spec.get("window_title") or "")
    if app:
        command += ["--app", app]
    if title:
        command += ["--title", title]
    return command + common + ["--no-cursor"]

# Headless cameras: nobody can click a dialog, and an open alert() / confirm() / prompt() stops the page from drawing
# (and from answering CDP at all), so these become no-ops before any page script runs.
NO_DIALOGS = """
(() => {
  try {
    window.alert = () => undefined;
    window.confirm = () => false;
    window.prompt = () => null;
  } catch (_) {}
})();
"""

SHIELD = """
(() => {
  const id = 'browser2onvif-shield';
  if (document.getElementById(id)) return;
  const cover = document.createElement('div');
  cover.id = id;
  cover.style.cssText = 'position:fixed;inset:0;z-index:2147483647;background:transparent;cursor:default;';
  (document.documentElement || document.body).appendChild(cover);
})();
"""


def ffmpeg_path():
    override = os.environ.get("BROWSER2ONVIF_FFMPEG")
    here = os.path.dirname(os.path.abspath(__file__))
    if platform_compat.is_windows():
        import platform_win
        return platform_win.ffmpeg_path(here)
    if platform_compat.linux_runtime():   # Docker / headless Linux: the distribution ffmpeg
        for candidate in (override, "/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg", shutil.which("ffmpeg")):
            if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        return None
    support = os.path.expanduser("~/Library/Application Support/Browser2ONVIF/ffmpeg")
    candidates = [
        override,
        os.path.join(here, "ffmpeg"),
        os.path.join(here, "vendor", "ffmpeg"),
        support,
        "/opt/homebrew/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
    ]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


@functools.lru_cache(maxsize=4)
def encoder_names(binary):
    """Video encoders this ffmpeg build offers. Looked up once per binary."""
    try:
        output = subprocess.run(
            [binary, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=15,
            **platform_compat.popen_kwargs(),
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    names = set()
    for line in output.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].startswith("V"):
            names.add(parts[1])
    return frozenset(names)


_HW_ENCODER_BROKEN = threading.Event()
_DDAGRAB_BROKEN = threading.Event()   # Windows: Desktop Duplication failed once, use gdigrab


SOFTWARE_ENCODERS = ("libx264", "libopenh264")   # libx264 only exists in GPL ffmpeg builds; the LGPL builds we ship carry OpenH264


def software_encoder(available):
    """The software H.264 encoder this ffmpeg offers: libx264 (GPL builds, development) else OpenH264 (LGPL builds)."""
    for name in SOFTWARE_ENCODERS:
        if name in available:
            return name
    return "libx264"   # nothing listed: keep the historic name so the failure message stays familiar


def pick_encoder(binary):
    """Apple's hardware H.264 encoder when ffmpeg has it (and it has not failed), else a software encoder."""
    forced = os.environ.get("BROWSER2ONVIF_ENCODER", "")
    available = encoder_names(binary)
    if platform_compat.is_windows():   # NVENC -> QuickSync -> AMF -> libx264, each probed once
        import platform_win
        return platform_win.pick_encoder(binary, available, forced)
    if platform_compat.linux_runtime():   # VA-API -> NVENC -> libx264 / libopenh264, each probed once
        return linux_pick_encoder(binary, available, forced)
    if forced in SOFTWARE_ENCODERS + ("h264_videotoolbox",) and forced in available:
        return forced
    if "h264_videotoolbox" in available and not _HW_ENCODER_BROKEN.is_set() and sys.platform == "darwin":
        return "h264_videotoolbox"
    return software_encoder(available)


# ---------------------------------------------------------------- Linux / Docker hardware encoders
LINUX_HW_ENCODERS = ("h264_vaapi", "h264_nvenc")
_LINUX_HW_BROKEN = set()


def vaapi_device():
    return (os.environ.get("B2O_VAAPI_DEVICE") or "").strip() or "/dev/dri/renderD128"


def linux_hw_present(encoder):
    """Is the GPU device for this encoder visible inside the container? (cheap check before probing)"""
    if encoder == "h264_vaapi":
        device = vaapi_device()
        return os.path.exists(device) and os.access(device, os.R_OK | os.W_OK)
    if encoder == "h264_nvenc":
        return os.path.exists("/dev/nvidiactl") or os.path.exists("/proc/driver/nvidia/version")
    return False


def linux_probe_command(binary, encoder):
    """A half-second synthetic encode that only succeeds when the GPU encoder really works."""
    command = [binary, "-hide_banner", "-loglevel", "error"]
    if encoder == "h264_vaapi":
        command += ["-vaapi_device", vaapi_device()]
    command += ["-f", "lavfi", "-i", "color=c=black:s=640x360:r=10", "-frames:v", "5"]
    if encoder == "h264_vaapi":
        command += ["-vf", "format=nv12,hwupload"]
    else:
        command += ["-pix_fmt", "yuv420p"]
    return command + ["-c:v", encoder, "-f", "null", "-"]


@functools.lru_cache(maxsize=8)
def linux_probe_encoder(binary, encoder):
    try:
        result = subprocess.run(linux_probe_command(binary, encoder), stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def linux_pick_encoder(binary, available, forced="", prober=None, present=None):
    """h264_vaapi (Intel / AMD /dev/dri) -> h264_nvenc (NVIDIA) -> libx264 / libopenh264.

    A GPU encoder is used only when ffmpeg lists it, its device is visible and a short test encode works, so a
    container without a GPU falls back to software H.264 without ever failing a camera. B2O_HWACCEL=none skips
    the GPU, BROWSER2ONVIF_ENCODER forces one encoder.
    """
    prober = prober or linux_probe_encoder
    present = present or linux_hw_present
    if forced and forced in available and forced in LINUX_HW_ENCODERS + SOFTWARE_ENCODERS:
        return forced
    if (os.environ.get("B2O_HWACCEL") or "").strip().lower() not in ("none", "off", "0", "false", "software"):
        for encoder in LINUX_HW_ENCODERS:
            if (encoder in available and encoder not in _LINUX_HW_BROKEN and present(encoder)
                    and prober(binary, encoder)):
                return encoder
    return software_encoder(available)


def linux_encoder_args(encoder, fps, bitrate="2500k"):
    """Low-latency, B-frame-free H.264 for the Linux GPU encoders; SPS/PPS repeated on every keyframe."""
    gop = str(fps)
    repeat = ["-bsf:v", "dump_extra=freq=keyframe"]
    if encoder == "h264_vaapi":
        return ["-c:v", "h264_vaapi", "-profile:v", "constrained_baseline", "-bf", "0", "-g", gop,
                "-b:v", bitrate, "-maxrate", bitrate] + repeat
    import platform_win   # NVENC flags are identical on Windows and Linux
    return platform_win.encoder_args("h264_nvenc", fps, bitrate)


def jpeg_size(data):
    """(width, height) from a JPEG's SOF marker, or None. Reads only the header segments."""
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None
    index = 2
    limit = len(data)
    while index + 9 < limit:
        if data[index] != 0xFF:
            index += 1
            continue
        marker = data[index + 1]
        if marker == 0xFF:
            index += 1
            continue
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            index += 2
            continue
        length = struct.unpack(">H", data[index + 2 : index + 4])[0]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height, width = struct.unpack(">HH", data[index + 5 : index + 9])
            return width, height
        index += 2 + length
    return None


def camera_mac(spec_id):
    """A unique local MAC so Protect lists each webpage as its own camera."""
    hex_id = spec_id.replace("-", "")
    hex_id = (hex_id + "000000000000")[:12]
    octets = [int(hex_id[index : index + 2], 16) for index in range(0, 12, 2)]
    octets[0] = (octets[0] | 0x02) & 0xFE
    return ":".join(f"{part:02X}" for part in octets)


LINUX_CHROME_CANDIDATES = ("/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome",
                           "/usr/bin/google-chrome-stable")


def chrome_path():
    if platform_compat.is_windows():   # Chrome, Edge or Chromium in Program Files / LOCALAPPDATA
        import platform_win
        return platform_win.chrome_path()
    if platform_compat.linux_runtime():   # Docker / headless Linux: B2O_CHROME_PATH, then the usual packages
        override = (os.environ.get("B2O_CHROME_PATH") or "").strip()
        names = [override, *LINUX_CHROME_CANDIDATES,
                 *(shutil.which(name) for name in ("chromium", "chromium-browser", "google-chrome"))]
        for candidate in names:
            if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        return None
    candidates = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
    ]
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


def chrome_forced_headless():
    """Docker and headless Linux have no screen, so every webpage camera renders headless there."""
    return platform_compat.linux_runtime()


def chrome_platform_args():
    """Extra Chromium switches for the Linux runtime. In Docker, Chromium's own sandbox cannot start without extra
    kernel privileges, so the container itself (non-root user, no capabilities) is the sandbox; /dev/shm is small."""
    args = []
    if platform_compat.is_docker():
        args += ["--no-sandbox", "--disable-dev-shm-usage"]
    if platform_compat.linux_runtime():
        args += ["--disable-background-networking", "--mute-audio"]
    return args


class BrowserGone(RuntimeError):
    """The page's browser is gone (process quit, DevTools connection closed, tab closed). With crash recovery on,
    the capture loop relaunches just the browser and the stream keeps serving its last frame meanwhile."""


class CameraRuntime:
    def __init__(self, spec, log):
        self.spec = spec
        self.log = log
        self.name = spec["name"]
        self.source_type = source_type(spec)
        self.url = spec.get("url", "")
        self.url_error = ""
        if self.source_type == "webpage":
            try:
                self.url = validate_page_url(self.url)
            except ValueError as error:  # e.g. a hand-edited cameras.json
                self.url_error = str(error)
        self.encoder = ""
        self.h264_bytes = 0
        self.apply_spec(spec)
        self.serial = spec["id"].split("-")[0]
        self.endpoint = f"urn:uuid:{spec['id']}"
        self.state = "stopped"
        self.detail = ""
        self.advertised_ip = ""
        self.onvif_port = 0
        self.rtsp_port = 0
        self.cdp_port = 0
        self.prefix = 24
        self.mac = "00:00:00:00:00:00"
        self.rtsp_url = ""
        self.device_xaddr = ""
        self.media_xaddr = ""
        self.latest_jpeg = b""
        self.latest_output = b""   # the newest frame as sent to the encoder (overlays drawn); snapshots use it
        self.raw_jpeg = b""        # the same frame before overlays (shares latest_output's bytes when none are on)
        self.overlays = overlays.OverlayCompositor.from_spec(spec, log=log)
        self.owns_alias = False
        self.alias_iface = ""
        self._stop = threading.Event()
        self._thread = None
        self._chrome = None
        self._ffmpeg = None
        self._cdp = None
        self._helper = None
        self.onvif = None
        self._primary_ip = None
        self.address_lost = False           # the dedicated IP vanished from its interface (alias_watchdog.py)
        self._lost_saved = None             # (state, detail) to restore when the address returns
        self._net_lock = threading.RLock()  # open / close of the servers vs. the address watchdog
        self.rtsp = None
        self._audio = None          # AudioPipeline while this camera's audio is captured
        self._audio_sink = None     # (pulse env, module id) for Docker / headless Linux
        self.audio_on = False       # audio is advertised (ONVIF + RTSP SDP) for this run
        self.audio_detail = ""      # why audio is off / failing, shown in the camera list
        self.frames = 0
        self._next_frame = 0.0
        # Window-follow state for visible Chrome windows (see _poll_window).
        self._window_id = None
        self._window_delta = (0, 0)
        self._window_seen = None
        self._window_candidate = None
        self._viewport = (self.width, self.height)

    def apply_spec(self, spec):
        """(Re)read the stream settings from the camera's saved entry. Called before a (re)start only."""
        self.spec = spec
        self.source_type = source_type(spec)
        self.width, self.height = stream_size(spec)
        self.fps = stream_fps(spec)
        self.fit = stream_fit(spec)
        self.bitrate_kbps = stream_bitrate_kbps(self.width, self.height)
        self.level_name, self.level_idc = h264_level(self.width, self.height, self.fps)
        self.resolution_text = f"{self.width}x{self.height} @ {self.fps} fps"
        self.latest_jpeg = b""  # a frame of the old size must never reach the new encoder
        self.overlays = overlays.OverlayCompositor.from_spec(spec, log=self.log)   # an edited overlay set applies on restart
        self._viewport = (self.width, self.height)
        self.audio_wanted = audio.enabled(spec)
        self.audio_gain = audio.gain_db(spec)
        self.name = spec.get("name", getattr(self, "name", ""))
        settings = auto_refresh.settings_from_spec(spec)   # defaults for entries saved before auto-refresh existed
        if self.__dict__.get("_watchdog") is None:
            self._watchdog = auto_refresh.Watchdog(settings)
        else:
            self._watchdog.configure(settings)   # keeps the refresh count across restarts
        if self.source_type == "webpage":
            try:
                self.url = validate_page_url(spec.get("url", ""))
                self.url_error = ""
            except ValueError as error:
                self.url, self.url_error = spec.get("url", ""), str(error)
        # A headless / Docker webpage has one fixed Chrome viewport (width x height), so its frames already match
        # the stream and ffmpeg needs no scaler. A visible Chrome window can be dragged to any size (the viewport
        # follows it), and window / display sources arrive in whatever size the source has: both always scale.
        headed = self.source_type == "webpage" and not (spec.get("headless") or chrome_forced_headless())
        self._follows_window = headed
        self._needs_scale = self.source_type != "webpage" or headed
        self._configure_crop(spec)
        self._configure_actions(spec)
        self._needs_scale = self._needs_scale or self._crop.active   # a cropped frame is never the stream's size

    zoom = 1.0                 # page scale of the saved crop (1 = none); read by _apply_viewport
    _want_full = False         # the "pick region" preview asked for one uncropped screenshot
    _viewport_dirty = False    # an edited zoom is waiting for the capture loop to apply it
    full_jpeg, full_jpeg_at = b"", 0.0

    @property
    def _crop(self):
        """This camera's crop tracker (inactive until a crop is saved; created on first use)."""
        tracker = self.__dict__.get("_crop_tracker")
        if tracker is None:
            tracker = self.__dict__["_crop_tracker"] = crop.CropTracker()
        return tracker

    @property
    def _actions(self):
        """This camera's page-action runner (no steps until some are saved; created on first use)."""
        runner = self.__dict__.get("_actions_runner")
        if runner is None:
            runner = self.__dict__["_actions_runner"] = page_actions.ActionRun(log=lambda message: self.log(f"{self.name}: {message}"))
        return runner

    def _configure_actions(self, spec):
        """Opt-in "after page load" steps (page_actions.py). Only webpage cameras have them; a bad entry means none."""
        steps = page_actions.safe_actions(spec.get("actions")) if self.source_type == "webpage" else None
        self._actions.configure(steps)

    def apply_actions(self, spec):
        """Take edited page actions on a running camera: the new list runs at once, on the page as it is now."""
        self.spec = spec
        self._configure_actions(spec)
        if self._cdp is not None:
            self._actions.start()
            self._crop.reload()
        self.log(f"{self.name}: page actions updated ({page_actions.describe(self._actions.steps)}).")

    def _run_actions(self):
        """One small step of the page-action run (never more than one bounded DevTools round trip)."""
        runner = self._actions
        if not runner.active:
            return
        runner.advance(lambda method, params, timeout: self._cdp_call(method, params, timeout=timeout))
        if not runner.active:
            self._crop.reload()   # the layout is final now: a selector crop looks its element up again at once

    def _configure_crop(self, spec):
        """Opt-in per-camera crop / zoom (crop.py). Only webpage cameras have one; a bad saved entry means no crop."""
        wanted = crop.safe_crop(spec.get("crop")) if self.source_type == "webpage" else None
        self._crop.configure(wanted, (self.width, self.height), self.fit)
        self.zoom = self._crop.zoom
        self._want_full = False
        self.full_jpeg, self.full_jpeg_at = b"", 0.0

    def can_apply_crop(self, spec):
        """True when an edited crop / zoom can take effect on the running camera without restarting it: the encoder
        already scales (so a differently sized frame is fine), or the new setting does not change the frame size."""
        wanted = crop.safe_crop(spec.get("crop")) if self.source_type == "webpage" else None
        return self.source_type == "webpage" and (self._needs_scale or not crop.is_active(wanted))

    def apply_crop(self, spec):
        """Take an edited crop / zoom on a running camera. The capture loop applies it on its next turn."""
        self.spec = spec
        self._configure_crop(spec)
        self._viewport_dirty = True
        self.log(f"{self.name}: crop / zoom updated ({self.crop_text()}).")

    def crop_text(self):
        tracker = self._crop
        if not tracker.active:
            return "off"
        x, y, w, h = tracker.current_rect()
        what = f"selector {tracker.selector}" if tracker.selector else f"region {x:.0%},{y:.0%} {w:.0%}x{h:.0%}"
        return f"{what}, zoom {tracker.zoom:g}, {self.fit}"

    def request_full_frame(self, wait=2.5):
        """The whole page (no crop) for the 'pick region' preview: the capture loop takes one uncropped screenshot
        on its next turn. Returns the JPEG or b"" when the camera did not deliver one in time. The stream is not touched."""
        if not self._crop.active:
            return self.raw_jpeg or self.latest_jpeg
        started = time.monotonic()
        self._want_full = True
        while time.monotonic() - started < wait and not self._stop.is_set():
            if self.full_jpeg_at >= started:
                return self.full_jpeg
            time.sleep(0.05)
        return self.full_jpeg if self.full_jpeg_at >= started - 5.0 else b""

    @property
    def watchdog(self):
        """This camera's auto-refresh watchdog (created from the saved entry on first use)."""
        if self.__dict__.get("_watchdog") is None:
            self._watchdog = auto_refresh.Watchdog(auto_refresh.settings_from_spec(getattr(self, "spec", None)))
        return self._watchdog

    def apply_auto_refresh(self, spec):
        """Take edited auto-refresh settings on a running camera without restarting it."""
        self.spec = spec
        self.watchdog.configure(auto_refresh.settings_from_spec(spec))
        self.log(f"{self.name}: auto-refresh settings updated ({auto_refresh.describe(self.watchdog.settings)}).")

    def auto_refresh_info(self):
        """Settings plus what the watchdog has done so far (shown on the camera card)."""
        info = dict(self.watchdog.settings)
        info.update(self.watchdog.status())
        info["supported"] = self.source_type == "webpage"
        return info

    def start(self, discovery, advertised_ip, owns_alias, iface):
        if self._thread and self._thread.is_alive():
            if not self._stop.is_set():
                return   # already running
            # The previous run is still shutting down; clearing _stop now would revive it next to the new one
            # (two runs, one set of ports: "Address already in use"). Give it time to finish first.
            self._thread.join(timeout=10)
            if self._thread.is_alive():
                self.state = "error"
                self.detail = f"{self.name} is still stopping; press Start again in a few seconds."
                self.log(self.detail)
                return
        self._stop.clear()
        self.address_lost = False
        self._lost_saved = None
        self.owns_alias = owns_alias
        self.alias_iface = iface
        self.advertised_ip = advertised_ip
        self.state = "starting"
        self.detail = "Starting"
        self._thread = threading.Thread(target=self._run, args=(discovery,), name=f"cam-{self.name}", daemon=True)
        self._thread.start()

    def is_alive(self):
        """True while a run's thread exists (also in the "error" state, where capture keeps retrying)."""
        return bool(self._thread is not None and self._thread.is_alive())

    def stop(self, discovery, release_alias=True):
        self._stop.set()
        self._shutdown_processes()
        if self._thread is not None:
            self._thread.join(timeout=5)
            if self._thread.is_alive():   # keep it: start() waits for it instead of running a second copy
                self.log(f"{self.name} is taking a while to stop.")
            else:
                self._thread = None
        if release_alias:
            self._release_alias()
        else:
            self.owns_alias = False
        self.state = "stopped"
        self.detail = "Stopped"

    def _run(self, discovery):
        try:
            binary = ffmpeg_path()
            if self.url_error:
                raise RuntimeError(self.url_error)
            if not binary:
                raise RuntimeError("The bundled ffmpeg binary is missing.")
            if self.source_type == "webpage":
                browser = chrome_path()
                if not browser:
                    raise RuntimeError("Google Chrome or Microsoft Edge is not installed." if platform_compat.is_windows()
                                       else ("Chromium is not installed (set B2O_CHROME_PATH)." if platform_compat.linux_runtime()
                                             else "Google Chrome is not installed."))
            else:
                supported, reason = screencap_supported()
                if not supported:
                    raise RuntimeError(reason)
                browser = screencap_path()
                if not browser:
                    raise RuntimeError("The screen capture helper (b2o-screencap) is missing from the app.")
            iface, primary = netutil.primary_interface()
            self.mac = camera_mac(self.spec["id"]) if self.owns_alias else netutil.mac_address(iface)
            mask = netutil.subnet_mask(iface)
            self.prefix = netutil.prefix_length(mask)
            if not self.advertised_ip:
                self.advertised_ip = primary
            if not self.advertised_ip:
                raise RuntimeError(f"This {platform_compat.host_label()} does not have an IPv4 address.")
            if not self.onvif_port:
                self.onvif_port = netutil.free_port(8100)
            if not self.rtsp_port:
                self.rtsp_port = netutil.free_port(8600)
            if not self.cdp_port and self.source_type == "webpage":
                self.cdp_port = netutil.free_port(9300)
            self.rtsp_url = f"rtsp://{self.advertised_ip}:{self.rtsp_port}/live"
            self.device_xaddr = f"http://{self.advertised_ip}:{self.onvif_port}/onvif/device_service"
            self.media_xaddr = f"http://{self.advertised_ip}:{self.onvif_port}/onvif/media_service"

            self._primary_ip = primary
            self._serve(discovery)

            announced = False
            failures = 0
            started_at = None
            while not self._stop.is_set():
                try:
                    self._start_capture(binary, browser)
                    mode = "dedicated IP" if self.owns_alias else "shared IP"
                    if self.address_lost:   # the watchdog took the camera offline: stay offline until the address is back
                        self._lost_saved = ("running", f"{self.advertised_ip} ({mode})")
                    else:
                        self.state = "running"
                        self.detail = f"{self.advertised_ip} ({mode})"
                    if not announced:
                        self.log(f"{self.name} is on the network at {self.detail}.")
                        announced = True
                    else:
                        self.log(f"{self.name} capture is running again.")
                    started_at = time.monotonic()
                    self._capture_loop()
                    break
                except CapturePermissionDenied as error:
                    if self._stop.is_set():
                        break
                    started_at = None
                    if not self._go_offline_for_permission(discovery, error):
                        break
                    failures = 0
                except Exception as error:
                    if self._stop.is_set():
                        break
                    # Only forgive earlier failures after 30 seconds of steady capture.
                    if started_at is not None and time.monotonic() - started_at >= 30:
                        failures = 0
                    started_at = None
                    failures += 1
                    wait = 5 if failures < 5 else 30
                    if not self.address_lost:
                        self.state = "error"
                        self.detail = str(error)
                    self.log(f"{self.name} capture stopped: {error}. Starting it again in {wait} seconds.")
                    self._shutdown_capture()
                    if self._stop.wait(wait):
                        break
        except Exception as error:
            if not self._stop.is_set():
                self.state = "error"
                self.detail = str(error)
                self.log(f"{self.name} stopped: {error}")
        finally:
            try:
                discovery.remove(self)
            except Exception:
                pass
            self._shutdown_processes()
            if self.state != "error":
                self.state = "stopped"
                self.detail = "Stopped"

    @property
    def stop_requested(self):
        return self._stop.is_set()

    def go_offline_for_address(self, discovery, detail):
        """The dedicated address vanished from the interface (macOS can drop aliases on a network refresh).
        Protect cannot reach it, so go quiet the same way as for a missing Screen Recording permission: close RTSP
        and ONVIF and send a WS-Discovery Bye. Capture keeps running; resume_after_address_lost() reopens the
        servers. Returns True when the camera was taken offline by this call."""
        with self._net_lock:
            if self._stop.is_set() or self.address_lost:
                return False
            self.address_lost = True
            self._lost_saved = (self.state, self.detail)
            self._unserve(discovery)
            self.state = "error"
            self.detail = detail
            return True

    def set_address_detail(self, detail):
        with self._net_lock:
            if self.address_lost and not self._stop.is_set():
                self.detail = detail

    def resume_after_address_lost(self, discovery):
        """The address is back: reopen RTSP / ONVIF / discovery and restore the state. True when back online."""
        with self._net_lock:
            if self._stop.is_set() or not self.address_lost:
                return False
            try:
                self._serve(discovery)
            except Exception as error:   # keep it offline; the watchdog tries again on its next pass
                self._unserve(discovery)
                self.detail = f"Address is back, but the camera could not reopen: {error}"
                self.log(f"{self.name}: could not reopen after the address came back: {error}")
                return False
            state, detail = self._lost_saved or ("running", f"{self.advertised_ip} (dedicated IP)")
            self.address_lost = False
            self._lost_saved = None
            self.state, self.detail = state, detail
            return True

    def _serve(self, discovery):
        """Open this camera's discovery entry, RTSP server and ONVIF server."""
        error = discovery.start(self._primary_ip)
        if error:
            self.log(error)
        self.rtsp = rtsp_server.RtspServer(self.rtsp_port, self.advertised_ip, self.log)
        self.rtsp.fps = self.fps
        self.rtsp.level_idc = self.level_idc
        self.rtsp.should_stop = self._stop.is_set
        self.audio_on, self.audio_detail = False, ""
        if self.audio_wanted:   # optional per-camera audio (audio.py); off = SDP / ONVIF exactly as before
            ok, reason = audio.supported(self.source_type, screencap_path() if sys.platform == "darwin" else None)
            if ok:
                self.audio_on = True
            else:
                self.audio_detail = reason
                self.log(f"{self.name}: audio is off ({reason}). Video is not affected.")
        self.rtsp.audio = self.audio_on
        self._listen(self.rtsp.start, self.rtsp_port)
        self.onvif = onvif_server.OnvifServer(self, self.log)
        self._listen(lambda: self.onvif.start(should_stop=self._stop.is_set), self.onvif_port)
        discovery.add(self)
        self.log(f"{self.name}: ONVIF {self.device_xaddr}")
        self.log(f"{self.name}: RTSP {self.rtsp_url}")

    def _unserve(self, discovery):
        """Close the servers and say goodbye on the network, so NVRs see a clean, steady 'offline'."""
        try:
            discovery.remove(self)
        except Exception:
            pass
        self._stop_servers()

    def _stop_servers(self):
        # stop() and the capture thread's own cleanup can both get here; take each server once.
        with _SHUTDOWN_LOCK:
            rtsp, self.rtsp = self.rtsp, None
            onvif, self.onvif = self.onvif, None
        if rtsp is not None:
            rtsp.stop()
        if onvif is not None:
            onvif.stop()

    def _go_offline_for_permission(self, discovery, error):
        """Screen Recording is missing. Keeping the servers up makes Protect connect, get no video and drop the
        camera over and over (hundreds of connect/disconnect events an hour). Go quiet instead, then come back
        by itself as soon as the permission is granted."""
        self._shutdown_capture()
        self._unserve(discovery)
        self.state = "error"
        self.detail = f"{error}. The camera is offline until then and starts again by itself."
        self.log(f"{self.name} capture stopped: {error}. Taking the camera offline so Protect stops reconnecting; "
                 "it comes back by itself once Screen Recording is allowed.")
        if not self._wait_for_permission():
            return False
        if not self.address_lost:   # while the address is gone the watchdog reopens the servers instead
            self._serve(discovery)
        self.log(f"{self.name}: Screen Recording is allowed now; starting capture.")
        return True

    def _permission_granted(self):
        helper = screencap_path()
        if not helper:
            return False
        try:
            result = subprocess.run([helper, "--check-permission"], capture_output=True, timeout=10,
                                    **platform_compat.popen_kwargs())
            return bool(json.loads(result.stdout.decode("utf-8", "replace") or "{}").get("granted"))
        except (OSError, ValueError, subprocess.SubprocessError):
            return False

    def _wait_for_permission(self):
        """Poll until Screen Recording is granted. False when the camera is stopped first."""
        while not self._stop.wait(PERMISSION_POLL_SECONDS):
            if self._permission_granted():
                return True
        return False

    def _listen(self, start, port):
        """Bind one of this camera's servers (they retry briefly themselves). If the port stays taken, name the holder."""
        try:
            start()
        except OSError as error:
            if not process_guard.is_addr_in_use(error):
                raise
            holder = process_guard.port_holder(port, self.advertised_ip)
            raise RuntimeError(process_guard.address_in_use_message(port, self.advertised_ip, holder)) from error

    def _cdp_call(self, method, params=None, timeout=2):
        return self._cdp_wait(self._cdp.send(method, params), timeout)

    def _cdp_wait(self, request_ids, timeout):
        """Wait for the reply to one of request_ids (an int or a set). Other messages are dropped."""
        wanted = request_ids if isinstance(request_ids, (set, frozenset)) else {request_ids}
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self._stop.is_set():
            message = self._cdp.recv_json()
            if not message:
                continue
            method = message.get("method")
            if method == "Page.javascriptDialogOpening":
                self._dismiss_dialog(message.get("params") or {})
            elif method == "Page.loadEventFired":
                self._actions.note_load()
            elif method == "Inspector.targetCrashed":
                self._note_page_crash()
            elif method == "Inspector.detached":
                reason = str((message.get("params") or {}).get("reason") or "")
                if reason == "target_closed":
                    raise BrowserGone("The page's tab was closed.")
                if "gone" in reason.lower() or "crash" in reason.lower():
                    self._note_page_crash()
            elif message.get("id") in wanted:
                return message
        return None

    def _note_page_crash(self):
        if not self.watchdog.crash_flag:
            self.log(f"{self.name}: the page's renderer crashed (Aw, Snap).")
        self.watchdog.note_crash()

    def _dismiss_dialog(self, params):
        """alert() / confirm() / prompt() / beforeunload stop the page from drawing, so Chrome never answers
        Page.captureScreenshot and the camera freezes. Nobody can click them in a camera window: dismiss them."""
        kind = params.get("type") or "dialog"
        self.log(f"{self.name}: the page opened a {kind} dialog; dismissing it so capture can continue.")
        self._cdp.send("Page.handleJavaScriptDialog", {"accept": kind == "beforeunload"})

    def _screenshot_timeout(self, period):
        if not self.latest_jpeg:
            return max(period, FIRST_FRAME_TIMEOUT)
        base = DOCKER_SCREENSHOT_TIMEOUT if platform_compat.is_docker() else SCREENSHOT_TIMEOUT
        return max(period, base)

    def _start_capture(self, binary, browser):
        if self.source_type != "webpage":
            return self._start_screen_capture(binary, browser)
        self._ffmpeg = self._start_ffmpeg(binary)
        threading.Thread(target=self._read_h264, name=f"h264-{self.name}", daemon=True).start()
        threading.Thread(target=self._read_ffmpeg_log, name=f"fflog-{self.name}", daemon=True).start()
        self._browser_path = browser
        self._launch_browser(browser)
        self._start_audio(binary)   # optional; no-op unless this camera has audio on and it is supported here

    def _launch_browser(self, browser):
        """Start the page's browser, attach over DevTools and load the page. Also the in-place relaunch after a crash
        (ffmpeg and the RTSP / ONVIF servers keep running); the window comes back where camera_windows saved it."""
        self._chrome = self._start_chrome(browser)
        self._cdp = cdp.CdpSocket(cdp.page_websocket(self.cdp_port))
        self._cdp.send("Page.enable")
        self._cdp.send("Inspector.enable")   # Inspector.targetCrashed: the renderer died ("Aw, Snap")
        headless = bool(self.spec.get("headless") or chrome_forced_headless())
        if headless:
            # The page has not loaded yet (Chrome started on about:blank): no-op its dialogs, then open it.
            self._cdp_call("Page.addScriptToEvaluateOnNewDocument", {"source": NO_DIALOGS})
            self._cdp.send("Page.navigate", {"url": self.url})
        else:
            # A dialog the page opened before we attached: dismiss it (later ones are dismissed in _cdp_wait).
            self._cdp.send("Page.handleJavaScriptDialog", {"accept": False})
        if self.spec.get("view_only") and not self.spec.get("headless"):
            self._cdp.send("Page.addScriptToEvaluateOnNewDocument", {"source": SHIELD})
            self._cdp.send("Runtime.evaluate", {"expression": SHIELD})
        # The page is laid out at the camera's configured width x height (an emulated viewport), so a visible window
        # that is bigger or smaller than that never shows through as grey and never changes the page's layout size
        # on its own. A visible window is also sized so its viewport is exactly width x height, and is followed
        # when the user drags it (see _poll_window); ffmpeg fits every frame into the stream size.
        self._viewport = (self.width, self.height)
        self._window_id = self._window_seen = self._window_candidate = None
        if self._follows_window:
            self._prepare_window()
        self._apply_viewport(*self._viewport, wait=True)
        self.watchdog.mark_started(time.monotonic())
        self._actions.start()   # first load or a relaunch: the page actions run once the page has loaded
        self._crop.reload()

    # ---- optional audio (see audio.py). Any failure here is logged and video carries on. ----
    def _start_audio(self, binary):
        if not self.audio_on or self._audio is not None:
            return
        try:
            env = None
            if platform_compat.linux_runtime():
                if self._audio_sink is None:
                    raise RuntimeError("the PulseAudio sink for this camera is not ready")
                env = self._audio_sink[0]
                capture = audio.pulse_capture_command(audio.sink_name(self.spec["id"]))
            elif sys.platform == "darwin":
                helper, first_pid = screencap_path(), self._chrome.pid

                def capture(helper=helper, first_pid=first_pid):   # auto-refresh may relaunch Chrome: follow it
                    chrome = self._chrome
                    return audio.mac_capture_command(helper, chrome.pid if chrome is not None else first_pid)
            else:
                raise RuntimeError(audio.WINDOWS_MESSAGE)
            def on_frame(frame):
                rtsp = self.rtsp   # whichever RTSP server is up now
                if rtsp is not None:
                    rtsp.feed_audio(frame)

            self._audio = audio.AudioPipeline(self.name, capture, audio.encoder_command(binary, self.audio_gain),
                                              on_frame, self.log, env=env, popen_kwargs=platform_compat.popen_kwargs())
            self._audio.start()
            self.audio_detail = ""
        except Exception as error:
            self._audio = None
            self.audio_detail = str(error)
            self.log(f"{self.name}: audio could not start ({error}); video keeps streaming.")

    def _prepare_audio_sink(self):
        """Docker / headless Linux: this camera's Chromium plays into its own null sink. Returns env for Chromium."""
        if not (self.audio_on and platform_compat.linux_runtime()):
            return None
        try:
            env = audio.ensure_pulse(os.path.join(_support_dir(), "audio"), self.log)
            sink = audio.sink_name(self.spec["id"])
            if self._audio_sink is None:
                self._audio_sink = (env, audio.create_sink(env, sink))
            chrome_env = dict(env)
            chrome_env["PULSE_SINK"] = sink
            return chrome_env
        except Exception as error:
            self.audio_detail = str(error)
            self.log(f"{self.name}: audio could not start ({error}); video keeps streaming.")
            return None

    def _stop_audio(self):
        pipeline, self._audio = self._audio, None
        if pipeline is not None:
            pipeline.stop()
        sink, self._audio_sink = self._audio_sink, None
        if sink is not None:
            audio.remove_sink(sink[0], sink[1])

    @property
    def audio_state(self):
        """'off' (not wanted), 'unavailable', 'starting', 'running' or 'error' for the camera list."""
        if not self.audio_wanted:
            return "off"
        if not self.audio_on:
            return "unavailable" if self.audio_detail else "off"
        pipeline = self._audio
        if pipeline is None:
            return "error" if self.audio_detail else "starting"
        return {"running": "running" if pipeline.frames else "starting", "error": "error"}.get(pipeline.state, "starting")

    # ---- visible Chrome window: exact viewport + follow the user's resizing ----
    def _apply_viewport(self, width, height, wait=False):
        params = crop.viewport_params(int(width), int(height), getattr(self, "zoom", 1.0))   # zoom 1: width x height, scale 1
        if wait:
            self._cdp_call("Emulation.setDeviceMetricsOverride", params)
        else:
            self._cdp.send("Emulation.setDeviceMetricsOverride", params)

    def _prepare_window(self):
        """Measure the window chrome (title bar, borders) and size the window so its viewport is width x height."""
        try:
            reply = self._cdp_call("Runtime.evaluate", {
                "expression": "[window.outerWidth - window.innerWidth, window.outerHeight - window.innerHeight]",
                "returnByValue": True}) or {}
            delta = ((reply.get("result") or {}).get("result") or {}).get("value") or [0, 0]
            dx, dy = max(0, int(delta[0])), max(0, int(delta[1]))
            reply = self._cdp_call("Browser.getWindowForTarget") or {}
            window_id = (reply.get("result") or {}).get("windowId")
            if window_id is None:
                self._follows_window = False
                return
            self._window_id = window_id
            self._window_delta = (dx, dy)
            # Put the window back where the user left it (per camera ID, clamped to the screens connected now);
            # a camera that was never moved or resized starts at width x height as before.
            restored = None
            self._window_memory = camera_windows.CameraWindowMemory(_support_dir(), self.spec.get("id"), log=self.log)
            try:
                restored = self._window_memory.restore_bounds(dx, dy, (MIN_WIDTH, MIN_HEIGHT))
            except Exception:
                restored = None
            self._cdp_call("Browser.setWindowBounds", {
                "windowId": window_id,
                "bounds": restored or {"windowState": "normal", "width": self.width + dx, "height": self.height + dy}})
            self._stop.wait(0.3)
            reply = self._cdp_call("Browser.getWindowForTarget") or {}
            bounds = (reply.get("result") or {}).get("bounds") or {}
            if bounds.get("width") and bounds.get("height"):
                self._window_seen = (int(bounds["width"]), int(bounds["height"]))
                if restored:   # the page is laid out at the restored window's size, not the stream size
                    self._viewport = (max(MIN_WIDTH, min(8192, even_dimension(self._window_seen[0] - dx))),
                                      max(MIN_HEIGHT, min(8192, even_dimension(self._window_seen[1] - dy))))
                    self.log(f"{self.name}: restored the window position and size ({self._window_seen[0]}x{self._window_seen[1]}).")
        except Exception as error:  # e.g. an older Chrome without the Browser domain: keep the fixed viewport
            self._follows_window = False
            self.log(f"{self.name}: window resizing will not be followed ({error}).")

    def _check_viewport(self, size):
        """Chrome can drop the emulated viewport while a window is being resized. Frames that keep coming back at
        another size than the viewport we asked for mean it did: ask again (it is harmless when it already holds)."""
        if size is None or size == self._viewport:
            self._viewport_misses = 0
            return
        self._viewport_misses = getattr(self, "_viewport_misses", 0) + 1
        if self._viewport_misses >= 3:
            self._viewport_misses = 0
            self._apply_viewport(*self._viewport)

    def _window_poll_request(self):
        return self._cdp.send("Browser.getWindowForTarget")

    def _handle_window_bounds(self, message):
        """The user dragged the window: lay the page out at the window's new size (never below 320x240) so
        no grey strip appears, and let ffmpeg fit that picture into the fixed stream size. A new size is only
        adopted once two polls agree, so a drag in progress does not thrash the page layout."""
        bounds = ((message or {}).get("result") or {}).get("bounds") or {}
        memory = getattr(self, "_window_memory", None)
        if memory is not None:
            memory.observe(bounds)   # remember where the user put the window (saved once it holds still)
        try:
            size = (int(bounds["width"]), int(bounds["height"]))
        except (KeyError, TypeError, ValueError):
            return
        if self._window_seen is None:
            self._window_seen = size
            return
        if size == self._window_seen:
            self._window_candidate = None
            return
        if size != self._window_candidate:
            self._window_candidate = size
            return
        self._window_seen, self._window_candidate = size, None
        dx, dy = self._window_delta
        viewport = (max(MIN_WIDTH, min(8192, even_dimension(size[0] - dx))),
                    max(MIN_HEIGHT, min(8192, even_dimension(size[1] - dy))))
        if viewport != self._viewport:
            self._viewport = viewport
            self._apply_viewport(*viewport)
            self.log(f"{self.name}: window resized; showing it at {viewport[0]}x{viewport[1]} inside the "
                     f"{self.width}x{self.height} stream.")

    # ---- Mac window / display sources (ScreenCaptureKit helper) ----
    def _start_screen_capture(self, binary, helper):
        self._ffmpeg = self._start_ffmpeg(binary)
        threading.Thread(target=self._read_h264, name=f"h264-{self.name}", daemon=True).start()
        threading.Thread(target=self._read_ffmpeg_log, name=f"fflog-{self.name}", daemon=True).start()
        windows = platform_compat.is_windows() and not os.environ.get("BROWSER2ONVIF_SCREENCAP")
        if windows:
            command = self._windows_capture_command(helper)
        else:
            command = screencap_command(helper, self.spec, self.fps)
        # stdin stays open as a control pipe: closing it (or our death) makes the helper quit.
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            **platform_compat.popen_kwargs(),
        )
        self._helper = process
        reader = self._read_mjpeg_frames if windows else self._read_screen_frames
        threading.Thread(target=reader, args=(process,), name=f"frames-{self.name}", daemon=True).start()
        threading.Thread(target=self._read_helper_log, args=(process,), name=f"caplog-{self.name}", daemon=True).start()

    def _windows_capture_command(self, binary):
        """ffmpeg ddagrab (displays, when available and not failed) or gdigrab -> JPEG frames on stdout."""
        import platform_win
        use_dda = (self.source_type == "display" and not _DDAGRAB_BROKEN.is_set()
                   and platform_win.has_ddagrab(binary))
        self._using_ddagrab = use_dda
        return platform_win.capture_command(binary, self.spec, self.fps, self.width, self.height,
                                            use_ddagrab=use_dda, fit=self.fit)

    def _read_mjpeg_frames(self, process):
        """Windows: ffmpeg writes back-to-back JPEGs (image2pipe); keep the newest complete one."""
        import platform_win
        stream = process.stdout
        pending = b""
        try:
            while not self._stop.is_set():
                chunk = stream.read1(65536) if hasattr(stream, "read1") else stream.read(65536)
                if not chunk:
                    return
                frames, pending = platform_win.split_jpegs(pending + chunk)
                if len(pending) > MAX_FRAME_BYTES:
                    self.log(f"{self.name}: capture sent an oversized frame; restarting it.")
                    _kill_group(process)
                    return
                if frames:
                    self.latest_jpeg = frames[-1]
        except (OSError, ValueError):
            return

    def _read_screen_frames(self, process):
        """Length-prefixed JPEG frames: 4-byte big-endian length, then the JPEG bytes. No temp files."""
        stream = process.stdout
        try:
            while not self._stop.is_set():
                header = stream.read(4)
                if len(header) < 4:
                    return
                (length,) = struct.unpack(">I", header)
                if length == 0 or length > MAX_FRAME_BYTES:
                    self.log(f"{self.name}: capture helper sent a bad frame size ({length}); restarting it.")
                    _kill_group(process)
                    return
                payload = stream.read(length)
                if len(payload) < length:
                    return
                if payload[:2] != b"\xff\xd8":
                    self.log(f"{self.name}: capture helper sent data that is not a JPEG; restarting it.")
                    _kill_group(process)
                    return
                self.latest_jpeg = payload
        except (OSError, ValueError):
            return

    def _read_helper_log(self, process):
        for line in process.stderr:
            text = line.decode("utf-8", "replace").strip()
            if not text:
                continue
            if text.startswith("B2O_MATCHED_WINDOW "):
                try:
                    self.spec["window_id"] = int(text.split()[1])
                except (IndexError, ValueError):
                    pass
                continue
            if text.startswith("b2o-screencap: "):
                text = text[len("b2o-screencap: "):]
            self.log(f"{self.name} capture: {text}")

    def _screen_loop(self):
        period = 1.0 / self.fps
        next_tick = time.monotonic()
        while not self._stop.is_set():
            helper = self._helper
            if helper is not None and helper.poll() is not None:
                code = helper.returncode
                if getattr(self, "_using_ddagrab", False) and not self.latest_jpeg:
                    _DDAGRAB_BROKEN.set()   # Desktop Duplication unavailable (RDP, old GPU): use gdigrab next time
                    raise RuntimeError("Desktop Duplication capture did not start; switching to GDI capture")
                reason = HELPER_EXIT.get(code, f"the capture helper exited (status {code})")
                raise (CapturePermissionDenied if code == 4 else RuntimeError)(reason[0].upper() + reason[1:])
            self._check_encoder()
            # The helper only sends a frame when the picture changes; repeat the last one so
            # the encoder and RTSP clients see a steady frame rate.
            if self.latest_jpeg:
                self.frames += 1
                if self.frames == 1:
                    self.log(f"{self.name}: receiving the {'window' if self.source_type == 'window' else 'display'}.")
                self._write_frame(self._overlay_frame(self.latest_jpeg))
            next_tick += period
            delay = next_tick - time.monotonic()
            if delay > 0:
                if self._stop.wait(delay):
                    break
            else:
                next_tick = time.monotonic()

    def _stop_helper(self):
        helper, self._helper = self._helper, None
        if helper is None:
            return
        if helper.stdin:
            try:
                helper.stdin.close()
            except OSError:
                pass
        _kill_group(helper)

    def _shutdown_capture(self):
        self._stop_audio()
        self._stop_helper()
        self._close_browser_gently()
        if self._cdp is not None:
            self._cdp.close()
            self._cdp = None
        _kill_group(self._chrome)
        self._chrome = None
        if self._ffmpeg is not None and self._ffmpeg.stdin:
            try:
                self._ffmpeg.stdin.close()
            except OSError:
                pass
        _kill_group(self._ffmpeg)
        self._ffmpeg = None

    def _capture_loop(self):
        if self.source_type != "webpage":
            return self._screen_loop()
        while not self._stop.is_set():
            try:
                return self._webpage_loop()
            except (BrowserGone, cdp.CdpError, OSError) as error:
                if self._stop.is_set():
                    return
                if not self.watchdog.settings.get("auto_refresh_crash") or not getattr(self, "_browser_path", None):
                    raise   # crash recovery is off: the run loop restarts the whole capture, as it always did
                self._recover_browser(str(error) or type(error).__name__)

    def _hold_last_frame(self, seconds):
        """Keep the stream alive on its last picture (overlays, clock included) while the browser is away."""
        end = time.monotonic() + seconds
        period = 1.0 / max(1, self.fps)
        while not self._stop.is_set() and time.monotonic() < end:
            self._check_encoder()
            if self.latest_jpeg:
                self._write_frame(self._overlay_frame(self.latest_jpeg))
            self._stop.wait(period)

    def _shutdown_browser(self):
        memory = getattr(self, "_window_memory", None)
        if memory is not None:
            memory.flush()   # keep the window frame the user left it in for the relaunch
        self._close_browser_gently()
        if self._cdp is not None:
            self._cdp.close()
            self._cdp = None
        _kill_group(self._chrome)
        self._chrome = None

    def _close_browser_gently(self, wait=3.0):
        """Ask Chrome to quit by itself (Browser.close) so it writes the profile's cookies and local storage to disk;
        the signals in _kill_group only follow if it has not exited in a few seconds. A signed-in page stays signed in."""
        process = self._chrome
        if self._cdp is None or process is None or process.poll() is not None:
            return
        try:
            self._cdp.send("Browser.close")
        except Exception:  # noqa: BLE001 - a dead connection just means the signals do the work
            return
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline and process.poll() is None:
            time.sleep(0.1)

    def _recover_browser(self, why):
        """Relaunch only the browser (never ffmpeg or the servers). Attempts follow the back-off schedule
        (now, +10 s, +30 s, +60 s, then every 5 minutes) so a browser that keeps dying never spins."""
        wd = self.watchdog
        saved = (self.state, self.detail)
        self.state, self.detail = "error", f"Browser closed ({why}); relaunching it"
        while not self._stop.is_set():
            now = time.monotonic()
            if not wd.backoff.ready(now):
                self._hold_last_frame(min(1.0, max(0.05, wd.backoff.next_allowed - now)))
                continue
            delay = wd.record_attempt(now)
            self.log(f"{self.name}: auto-refresh: browser gone ({why}). Relaunching it "
                     f"(attempt {wd.backoff.attempts}; the next try, if needed, is {int(delay)}s away).")
            try:
                self._shutdown_browser()
                self._launch_browser(self._browser_path)
            except Exception as error:  # noqa: BLE001 - any launch failure just waits for the next attempt
                if self._stop.is_set():
                    return
                self.log(f"{self.name}: the browser did not come back: {error}")
                self._shutdown_browser()
                continue
            wd.mark_reloaded(f"browser relaunched ({why})", time.monotonic())
            self.state, self.detail = saved
            self.log(f"{self.name}: browser is back; the picture will resume.")
            return

    def _watch_frame(self, now):
        """A fresh screenshot arrived. Sampled for the frozen-picture check from latest_jpeg, which is the page BEFORE
        overlays are drawn (the clock overlay would always look like movement)."""
        self.watchdog.note_frame(now)
        if self.watchdog.want_sample(now):
            self.watchdog.note_sample(auto_refresh.frame_signature(self.latest_jpeg), now)

    def _auto_refresh(self, decision):
        """Act on the watchdog's verdict: probe a silent page, then reload it (or relaunch the browser if it
        will not answer a reload). Reloads never touch ffmpeg or the servers, so the stream keeps its last frame."""
        reason, kind = decision
        wd = self.watchdog
        now = time.monotonic()
        if kind == "probe":
            reply = self._cdp_call("Runtime.evaluate", {"expression": "1+1", "returnByValue": True}, timeout=5)
            if reply is not None and "error" not in reply:
                wd.note_probe(now)   # the page answers; frames stall for another reason: look again in a while
                return
            reason = auto_refresh.REASON_HUNG
        suffix = ""
        if reason in (auto_refresh.REASON_CRASH, auto_refresh.REASON_HUNG, auto_refresh.REASON_NO_PICTURE):
            delay = wd.record_attempt(now)
            suffix = f" (if it keeps failing, the next automatic retry waits {int(delay)}s or longer)"
        self.log(f"{self.name}: auto-refresh: {reason}. Reloading the page{suffix}.")
        self._reload_page()
        wd.mark_reloaded(reason, time.monotonic())

    def _reload_page(self):
        for method, params in (("Page.reload", {"ignoreCache": True}), ("Page.navigate", {"url": self.url})):
            reply = self._cdp_call(method, params, timeout=5)
            if reply is not None and "error" not in reply:
                break
        else:
            raise BrowserGone("The page did not answer a reload.")
        self._apply_viewport(*self._viewport)
        self._actions.start()   # a reload starts the page actions again (they run before the crop is looked up)
        self._crop.reload()   # a selector's box is looked up again once the page has loaded

    def _look_up_crop(self):
        """Ask the page where the crop selector is (or how far it is scrolled). Quiet: any failure keeps the last region."""
        tracker = self._crop
        if not tracker.look_due():
            return
        reply = self._cdp_call("Runtime.evaluate", {"expression": tracker.expression(), "returnByValue": True}, timeout=2)
        value = (((reply or {}).get("result") or {}).get("result") or {}).get("value")
        event = tracker.note_result(value)
        if event == "found":
            self.log(f"{self.name}: crop: found {tracker.selector}.")
        elif event == "missing":
            self.log(f"{self.name}: crop: {tracker.selector} is not on the page right now; keeping the last region.")

    def _webpage_loop(self):
        # Screencast reads the page while Chrome is still drawing it, which
        # flashes green bars across the window. A finished screenshot does not.
        period = 1.0 / self.fps
        next_tick = time.monotonic()
        # At most one screenshot request is in flight. A slow reply (CPU rendering in Docker) is still
        # accepted on a later tick instead of being discarded for a newer request id, so capture never
        # falls permanently out of sync; meanwhile the last good frame keeps the stream at a steady rate.
        pending = set()
        pending_since = 0.0
        full_ids = set()   # screenshot requests that asked for the whole page (the "pick region" preview)
        self._crop.reload()
        window_request = None
        window_asked = 0.0
        while not self._stop.is_set():
            if self._chrome and self._chrome.poll() is not None:
                raise BrowserGone("Chrome quit.")
            self._check_encoder()
            now = time.monotonic()
            if pending and now - pending_since > SCREENSHOT_STALE_AFTER:
                # Chrome never answered; ask again but still accept the old reply if it turns up.
                self.log(f"{self.name}: screenshot reply overdue; asking again.")
                pending_since = 0.0
            if getattr(self, "_viewport_dirty", False):   # an edited zoom: lay the page out again
                self._viewport_dirty = False
                self._apply_viewport(*self._viewport)
            if not pending or pending_since == 0.0:
                shot = {"format": "jpeg", "quality": 60, "fromSurface": True, "optimizeForSpeed": True}
                clip = self._crop.clip(self._viewport) if self._crop.active else None
                whole_page = bool(clip) and self._want_full
                if clip and not whole_page:
                    shot["clip"] = clip   # Chrome draws only the cropped region, scaled to the stream's size
                request = self._cdp.send("Page.captureScreenshot", shot)
                pending.add(request)
                if whole_page:
                    self._want_full = False
                    full_ids = {request}
                pending_since = now
                while len(pending) > 4:
                    pending.discard(min(pending))
            if getattr(self, "_follows_window", False) and window_request is None and now - window_asked >= WINDOW_POLL_SECONDS:
                window_request, window_asked = self._window_poll_request(), now
            message = None
            deadline = time.monotonic() + self._screenshot_timeout(period)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                reply = self._cdp_wait(pending | ({window_request} if window_request is not None else set()), remaining)
                if reply is None:
                    break
                if window_request is not None and reply.get("id") == window_request:
                    window_request = None
                    self._handle_window_bounds(reply)
                    continue
                message = reply
                break
            if message:
                pending.clear()
                if message.get("id") in full_ids:   # the uncropped preview: kept aside, never streamed
                    data = ((message.get("result") or {}).get("data"))
                    if data:
                        self.full_jpeg, self.full_jpeg_at = base64.b64decode(data), time.monotonic()
                    full_ids, message = set(), None
            raw = ((message or {}).get("result") or {}).get("data")
            if raw:
                self.latest_jpeg = base64.b64decode(raw)
                if getattr(self, "_follows_window", False) and not self._crop.active:
                    self._check_viewport(jpeg_size(self.latest_jpeg))
                if not self._needs_scale and jpeg_size(self.latest_jpeg) not in (None, (self.width, self.height)):
                    # Unexpected frame size: restart the encoder with the scaler so the stream never changes size.
                    self._needs_scale = True
                    self.latest_jpeg = b""
                    raise RuntimeError("Page size differs from the stream size; restarting the encoder with scaling.")
                # A fresh screenshot arrived. The frozen-picture check looks at it BEFORE overlays are drawn
                # (the clock overlay would always look like movement), and only fresh frames count: a stalled
                # or errored camera never reads as "frozen".
                self._watch_frame(time.monotonic())
            if self.latest_jpeg:
                self.frames += 1
                if self.frames == 1:
                    self.log(f"{self.name}: receiving the page.")
                self._write_frame(self._overlay_frame(self.latest_jpeg))
            if not pending:   # between screenshots, so no reply can be swallowed
                self._run_actions()
                if self._crop.active and not self._actions.active:   # actions first: the crop sees the final layout
                    self._look_up_crop()
            decision = self.watchdog.evaluate(time.monotonic()) if getattr(self, "state", "running") == "running" else None
            if decision:
                self._auto_refresh(decision)
                pending.clear()   # the reload / probe may have swallowed replies to screenshot requests in flight
                pending_since = 0.0
            next_tick += period
            delay = next_tick - time.monotonic()
            if delay > 0:
                if self._stop.wait(delay):
                    break
            else:
                next_tick = time.monotonic()

    def _check_encoder(self):
        """Raise when ffmpeg quit. If the hardware encoder never produced output, fall back to software H.264."""
        if self._ffmpeg and self._ffmpeg.poll() is not None:
            if self.encoder in ("h264_nvenc", "h264_qsv", "h264_amf") and self.h264_bytes == 0:
                import platform_win
                platform_win.mark_encoder_broken(self.encoder)
                self.log(f"{self.name}: {self.encoder} did not start; trying the next encoder.")
            if self.encoder in LINUX_HW_ENCODERS and platform_compat.linux_runtime() and self.h264_bytes == 0:
                _LINUX_HW_BROKEN.add(self.encoder)
                self.log(f"{self.name}: {self.encoder} did not start; switching to software H.264.")
            if self.encoder == "h264_videotoolbox" and self.h264_bytes == 0:
                _HW_ENCODER_BROKEN.set()
                self.log(f"{self.name}: the hardware video encoder did not start; switching to software H.264.")
            raise RuntimeError("Video encoder quit.")

    def _output_size(self):
        """The stream's frame size (overlays are drawn at this size so their placement matches the NVR picture)."""
        return (int(getattr(self, "width", 0) or WIDTH), int(getattr(self, "height", 0) or HEIGHT))

    def _overlay_frame(self, jpeg):
        """Draw this camera's overlays onto a JPEG frame. Any failure streams the plain frame instead."""
        self.raw_jpeg = jpeg   # a reference, not a copy: the Overlays editor previews the clean picture
        compositor = getattr(self, "overlays", None)
        if compositor is None or not compositor.active:
            self.latest_output = jpeg
            return jpeg
        try:
            frame = compositor.process(jpeg, self._output_size())
        except Exception as error:  # noqa: BLE001 - overlays must never take the camera down
            self.log(f"{self.name}: overlays turned off for this run ({type(error).__name__}: {error}).")
            compositor.disabled_reason = str(error) or type(error).__name__
            frame = jpeg
        self.latest_output = frame
        return frame

    def _write_frame(self, payload):
        try:
            view = payload
            while view:
                written = self._ffmpeg.stdin.write(view)
                if not written:
                    raise RuntimeError("Video encoder stopped accepting frames.")
                view = view[written:]
        except (BrokenPipeError, OSError):
            raise RuntimeError("Video encoder stopped accepting frames.")

    def _start_ffmpeg(self, binary):
        self.encoder = pick_encoder(binary)
        self.h264_bytes = 0
        linux_hw = platform_compat.linux_runtime() and self.encoder in LINUX_HW_ENCODERS
        command = [
            binary,
            *(["-vaapi_device", vaapi_device()] if linux_hw and self.encoder == "h264_vaapi" else []),
            "-hide_banner",
            "-nostats",
            "-loglevel",
            "error",
            "-fflags",
            "nobuffer",
            # Frames are self-describing JPEGs: probing 5 s of them first only delayed the first video by ~5 s and made
            # ffmpeg split frames wrongly when a frame's size changed (a dragged window), logging "No JPEG data".
            "-probesize",
            "65536",
            "-analyzeduration",
            "0",
            "-f",
            "image2pipe",
            "-c:v",
            "mjpeg",
            "-framerate",
            str(self.fps),
            "-i",
            "pipe:0",
            "-an",
        ]
        filters = []
        if self._needs_scale:
            filters.append(fit_filter(self.width, self.height, self.fit))
        if linux_hw and self.encoder == "h264_vaapi":
            filters.append("format=nv12,hwupload")
        if filters:
            command += ["-vf", ",".join(filters)]
        bitrate = f"{self.bitrate_kbps}k"
        bufsize = f"{max(1, int(round(self.bitrate_kbps * 0.4)))}k"
        if linux_hw:
            command += linux_encoder_args(self.encoder, self.fps, bitrate)
        elif self.encoder == "h264_videotoolbox":
            command += [
                "-c:v",
                "h264_videotoolbox",
                "-realtime",
                "1",
                "-pix_fmt",
                "yuv420p",
                "-profile:v",
                "baseline",
                "-level",
                self.level_name,
                "-g",
                str(self.fps),
                "-b:v",
                bitrate,
                "-maxrate",
                bitrate,
            ]
        elif self.encoder in ("h264_nvenc", "h264_qsv", "h264_amf"):
            import platform_win
            command += platform_win.encoder_args(self.encoder, self.fps, bitrate, self.level_name)
        elif self.encoder == "libopenh264":
            command += platform_compat.openh264_args(self.fps, bitrate)
        else:
            command += [
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-tune",
                "zerolatency",
                "-pix_fmt",
                "yuv420p",
                "-profile:v",
                "baseline",
                "-level",
                self.level_name,
                "-g",
                str(self.fps),
                "-keyint_min",
                str(self.fps),
                "-sc_threshold",
                "0",
                "-b:v",
                bitrate,
                "-maxrate",
                bitrate,
                "-bufsize",
                bufsize,
                "-x264-params",
                "repeat-headers=1:annexb=1:sliced-threads=0:slices=1",
            ]
        command += ["-flush_packets", "1", "-f", "h264", "pipe:1"]
        self.log(f"{self.name}: encoding with {self.encoder}.")
        return subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            start_new_session=True,
            **platform_compat.popen_kwargs(),
        )

    def _start_chrome(self, browser):
        profile = profile_dir(self.spec["id"])
        os.makedirs(profile, mode=0o700, exist_ok=True)
        _cleanup_stale_profile_chrome(profile, self.log)
        slot = zlib.crc32(self.spec["id"].encode()) % 8  # stable between launches
        command = [
            browser,
            f"--user-data-dir={profile}",
            f"--remote-debugging-port={self.cdp_port}",
            "--remote-debugging-address=127.0.0.1",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-sync",
            "--disable-extensions",
            "--hide-scrollbars",
            "--autoplay-policy=no-user-gesture-required",
            "--disable-features=Translate,MediaRouter,CanvasOopRasterization",
            "--disable-zero-copy",
            "--disable-gpu-memory-buffer-compositor-resources",
            "--password-store=basic",
            "--use-mock-keychain",
            "--force-device-scale-factor=1",
            f"--window-size={self.width},{self.height}",
            f"--window-position={60 + slot * 36},{60 + slot * 36}",
            "--new-window",
        ]
        command += chrome_platform_args()
        chrome_env = self._prepare_audio_sink()   # None unless this camera has audio on (Docker / headless Linux)
        if chrome_env is not None and "--mute-audio" in command:
            command.remove("--mute-audio")   # this camera's sound goes to its own sink, never a speaker
        if self.spec.get("headless") or chrome_forced_headless():
            # Start blank: the page is opened over CDP once the dialog guard is installed (see _start_capture).
            command += ["--headless=new", "--enable-webgl", "--ignore-gpu-blocklist", "--", "about:blank"]
        else:
            command.append(f"--app={self.url}")
        # Docker / headless Linux: keep Chromium's own log next to its profile (no window to look at otherwise).
        chrome_log = subprocess.DEVNULL
        if platform_compat.linux_runtime():
            try:
                chrome_log = open(os.path.join(profile, "chrome.log"), "wb")
            except OSError:
                chrome_log = subprocess.DEVNULL
        try:
            process = subprocess.Popen(
                command,
                stdout=subprocess.DEVNULL,
                stderr=chrome_log,
                start_new_session=True,
                **({"env": chrome_env} if chrome_env is not None else {}),
            )
        finally:
            if chrome_log is not subprocess.DEVNULL:
                chrome_log.close()
        # If the profile is already in use, Chrome hands the request to that
        # instance and exits at once. Do not mistake the old instance's debug
        # port for ours.
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(
                    "Chrome exited immediately after launch (profile may be in use by another instance)."
                )
            time.sleep(0.2)
        return process

    def _read_h264(self):
        stream = self._ffmpeg.stdout if self._ffmpeg else None
        while stream is not None and not self._stop.is_set():
            chunk = stream.read1(65536) if hasattr(stream, "read1") else stream.read(65536)
            if not chunk:
                break
            self.h264_bytes += len(chunk)
            rtsp = self.rtsp
            if rtsp is not None:
                rtsp.feed(chunk)

    def _read_ffmpeg_log(self):
        stream = self._ffmpeg.stderr if self._ffmpeg else None
        if stream is None:
            return
        window_start = time.monotonic()
        logged = 0
        for line in stream:
            text = line.decode("utf-8", "replace").strip()
            if not text:
                continue
            now = time.monotonic()
            if now - window_start >= 60:
                window_start, logged = now, 0
            logged += 1
            if logged <= 20:  # a failing encoder can print thousands of lines a minute
                self.log(f"{self.name} encoder: {text[:300]}")
            elif logged == 21:
                self.log(f"{self.name} encoder: more messages suppressed for a minute.")

    def _shutdown_processes(self):
        memory = getattr(self, "_window_memory", None)
        if memory is not None:
            memory.flush()   # save a window position that has not settled yet, before Chrome goes away
        self._shutdown_capture()
        self._stop_servers()

    def _release_alias(self):
        if self.owns_alias and self.alias_iface and self.advertised_ip:
            ok, message = netutil.remove_alias(self.alias_iface, self.advertised_ip)
            if not ok:
                self.log(f"Could not remove {self.advertised_ip}: {message}")
            self.owns_alias = False


def _support_dir():
    path = platform_compat.support_dir_path()
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def _kill_group(process):
    if process is None or process.poll() is not None:
        return
    if not hasattr(os, "killpg"):   # Windows: end the whole process tree (Chrome renderers, ffmpeg)
        import platform_win
        if not platform_win.kill_tree(process.pid):
            try:
                process.kill()
            except OSError:
                pass
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            process.terminate()
        except OSError:
            return
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            process.kill()


def _profiles_root():
    return os.path.join(_support_dir(), "profiles")


# ---- saved logins: one Chrome profile per camera --------------------------------------------------------------
# <support dir>/profiles/<camera id> holds the camera's cookies and local storage. It lives in the user's data folder
# (macOS ~/Library/Application Support/Browser2ONVIF, Windows %APPDATA%, Docker the /data volume), never inside the
# app bundle, so restarts, auto-refresh relaunches and app upgrades keep it; only deleting the camera removes it.
# The "login window" opens this same profile in a normal, visible Chrome so the user can sign in once. Passwords are
# typed into that window only: nothing here (or in cameras.json) ever sees or stores them.
def profile_dir(camera_id):
    return os.path.join(_profiles_root(), str(camera_id))


def login_window_supported():
    """(available, reason). Needs a visible browser: not in Docker / headless Linux."""
    if platform_compat.linux_runtime():
        return False, ("There is no screen in Docker / headless Linux, so a login window cannot open here. "
                       "See 'Signing in on Docker' in the README.")
    if not chrome_path():
        return False, "Google Chrome was not found."
    return True, ""


def login_window_command(browser, profile, url):
    """Chrome opened for a person: its own address bar and no DevTools port. The same cookie-store switches as the
    camera's own Chrome (--password-store=basic, --use-mock-keychain), so what is saved here is readable there."""
    return [browser, f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check", "--disable-sync",
            "--password-store=basic", "--use-mock-keychain", "--new-window", url]


def launch_login_window(spec, log=None):
    """Start the visible login browser on the camera's profile. Returns the process. Raises RuntimeError."""
    supported, reason = login_window_supported()
    if not supported:
        raise RuntimeError(reason)
    url = validate_page_url(spec.get("url", ""))
    profile = profile_dir(spec["id"])
    os.makedirs(profile, mode=0o700, exist_ok=True)
    _cleanup_stale_profile_chrome(profile, log)
    process = subprocess.Popen(login_window_command(chrome_path(), profile, url), stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, start_new_session=True, **platform_compat.popen_kwargs())
    deadline = time.monotonic() + 1.2
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("Chrome exited right after it opened (is this camera's profile in use by another window?).")
        time.sleep(0.1)
    return process


def _profile_chrome_pids(profile_dir=None):
    """PIDs of Chrome processes started by Browser2ONVIF (never the user's own Chrome).

    A process matches only if its command line has --user-data-dir= pointing
    inside Browser2ONVIF/profiles (or exactly at profile_dir when given).
    """
    root = _profiles_root().rstrip("/") + "/"
    rows = _process_rows()
    if rows is None:
        return []
    if platform_compat.is_windows():
        root = _profiles_root().rstrip("\\") + "\\"
        profile_dir = profile_dir.rstrip("\\") if profile_dir else profile_dir
    pids = []
    for pid, command in rows:
        command = command.replace('--user-data-dir="', "--user-data-dir=")
        if pid == os.getpid():
            continue
        needle = "--user-data-dir=" + (profile_dir.rstrip("/") if profile_dir else root)
        index = command.find(needle)
        if index < 0:
            continue
        if profile_dir:
            end = index + len(needle)
            if end < len(command) and command[end] not in " /\\\"":
                continue
        pids.append(pid)
    return pids


def _process_rows():
    """[(pid, command line)] of running processes, or None when they cannot be listed."""
    if platform_compat.is_windows():
        import platform_win
        return platform_win.process_list()
    try:
        output = subprocess.run(
            ["ps", "-axo", "pid=,command="], capture_output=True, text=True, timeout=10
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    rows = []
    for line in output.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        rows.append((int(parts[0]), parts[1]))
    return rows


def _terminate_pids(pids):
    for sig, wait in ((signal.SIGTERM, 3.0), (getattr(signal, "SIGKILL", signal.SIGTERM), 1.0)):
        alive = []
        for pid in pids:
            try:
                os.kill(pid, sig)
                alive.append(pid)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        if not alive:
            return
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            alive = [pid for pid in alive if _pid_alive(pid)]
            if not alive:
                return
            time.sleep(0.1)
        pids = alive


def _pid_alive(pid):
    if platform_compat.is_windows():   # os.kill(pid, 0) would TerminateProcess on Windows
        import platform_win
        return platform_win.pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _cleanup_stale_profile_chrome(profile_dir, log=None):
    """End any Chrome still holding this camera's profile, then clear its lock files."""
    pids = set(_profile_chrome_pids(profile_dir))
    lock = os.path.join(profile_dir, "SingletonLock")
    try:
        target = os.readlink(lock)  # "<host>-<pid>"
        holder = int(target.rsplit("-", 1)[1])
        if _pid_alive(holder) and holder in set(_profile_chrome_pids(profile_dir)):
            pids.add(holder)
    except (OSError, ValueError, IndexError):
        pass
    if pids:
        if log:
            log(f"Ending leftover Chrome using this camera's profile (PID {', '.join(map(str, sorted(pids)))}).")
        _terminate_pids(sorted(pids))
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        path = os.path.join(profile_dir, name)
        try:
            if os.path.lexists(path):
                os.unlink(path)
        except OSError:
            pass


def kill_orphan_profile_chrome(log=None):
    """End every Chrome started by Browser2ONVIF. Leaves other Chrome windows alone."""
    pids = _profile_chrome_pids()
    if pids:
        if log:
            log(f"Ending {len(pids)} leftover Browser2ONVIF Chrome process(es).")
        _terminate_pids(sorted(pids))
    root = _profiles_root()
    try:
        entries = os.listdir(root)
    except OSError:
        return
    for entry in entries:
        for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
            path = os.path.join(root, entry, name)
            try:
                if os.path.lexists(path):
                    os.unlink(path)
            except OSError:
                pass


def _helper_pids():
    """PIDs of b2o-screencap capture processes (matched by the helper's own file name only)."""
    if platform_compat.is_windows():   # our ffmpeg capture processes carry the b2o-screencap marker
        import platform_win
        return [pid for pid, command in platform_win.process_list()
                if pid != os.getpid() and "comment=" + platform_win.CAPTURE_MARKER in command]
    try:
        output = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    pids = []
    for line in output.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        pid, command = int(parts[0]), parts[1]
        argv0 = command.split(" --", 1)[0]
        if pid != os.getpid() and os.path.basename(argv0) == HELPER_NAME and " --capture-" in command:
            pids.append(pid)
    return pids


def kill_orphan_capture_helpers(log=None):
    """End capture helpers left by a crashed run. (They also quit by themselves when orphaned.)"""
    pids = _helper_pids()
    if pids:
        if log:
            log(f"Ending {len(pids)} leftover screen capture helper(s).")
        _terminate_pids(sorted(pids))


def kill_orphan_encoders(log=None):
    """End ffmpeg encoders left by an earlier run (its engine crashed, was killed, or was replaced by an update).
    Matched by our encoder's exact pipe arguments, so a user's own ffmpeg jobs are never touched."""
    rows = process_guard.list_processes()
    engines = [pid for pid, _ppid, command in rows if process_guard.is_engine_command(command)]
    pids = process_guard.find_orphan_encoders(rows, os.getpid(), engines + [os.getpid()])
    if pids:
        if log:
            log(f"Ending {len(pids)} leftover ffmpeg encoder(s) from an earlier run (PID {', '.join(map(str, pids))}).")
        _terminate_pids(pids)
    return pids


def kill_stale_engines(log=None):
    """End other Browser2ONVIF engines (an old version that survived Update Now, or one whose window died).
    Call only while holding the instance lock. They are asked to quit (SIGTERM cleans up) before being killed."""
    pids = process_guard.find_stale_engines(process_guard.list_processes())
    if pids:
        if log:
            log(f"Ending {len(pids)} leftover Browser2ONVIF engine(s) from an earlier run (PID {', '.join(map(str, pids))}).")
        if platform_compat.is_windows():
            import platform_win
            for pid in pids:
                platform_win.kill_tree(pid)
        else:
            _terminate_pids(pids)
    return pids
