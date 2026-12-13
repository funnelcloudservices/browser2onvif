"""Per-camera overlays: a clock, a date, or an image / logo burned into the camera's video.

Each camera may carry an "overlays" list in cameras.json (missing = no overlays, so older configs are unchanged).
Frames reach this module as JPEG bytes (Chrome screenshots, the ScreenCaptureKit helper or ffmpeg gdigrab);
OverlayCompositor decodes the frame, alpha-blends the cached overlay bitmaps and re-encodes it.

Costs are kept low on purpose:
  * overlay bitmaps are cached per (overlay, frame size, rendered text / image mtime, style), so a logo is decoded and
    resized once and a clock is only re-drawn when the text it shows changes (once a minute or once a second);
  * a repeated source frame (screen sources repeat the last picture) with unchanged overlay text reuses the last
    composited JPEG instead of decoding and encoding again;
  * cameras without enabled overlays never touch Pillow at all.

Pillow is bundled with the macOS app (Contents/Resources/pylib), the Windows build and the Docker image. Without it
overlays are skipped (the stream keeps running) and the UI says why.
"""

import io
import math
import os
import re
import secrets
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
# macOS app: Pillow 11.3.0 for CPython 3.9-3.14 merged into one folder by build_app.sh (the per-version
# _imaging.cpython-3XX-darwin.so files sit side by side). Put it first so the bundled build always wins.
_PYLIB = os.path.join(HERE, "pylib")
if os.path.isdir(_PYLIB) and _PYLIB not in sys.path:
    sys.path.insert(0, _PYLIB)

try:
    from PIL import Image, ImageDraw, ImageFont
    PIL_ERROR = ""
except Exception as _error:  # noqa: BLE001 - any import failure just disables overlays
    Image = ImageDraw = ImageFont = None
    PIL_ERROR = f"{type(_error).__name__}: {_error} [Python {sys.version_info[0]}.{sys.version_info[1]}]"

OVERLAY_TYPES = ("clock", "date", "datetime", "image")
TEXT_TYPES = ("clock", "date", "datetime")
POSITIONS = ("top-left", "top-center", "top-right", "middle-left", "center", "middle-right",
             "bottom-left", "bottom-center", "bottom-right")
DATE_FORMATS = ("short", "numeric", "iso", "weekday")
TIME_FORMATS = ("12h", "24h")
MAX_OVERLAYS = 8
TEXT_SIZE = (14, 120, 32)        # min, max, default font size in px at 720p (scaled with the frame height)
IMAGE_SIZE = (3, 60, 15)         # min, max, default image width in % of the frame width
OFFSET_LIMIT = 1000              # px at 720p
OPACITY_MIN = 0.05
REFERENCE_HEIGHT = 720
ASSET_DIR_NAME = "overlays"
ASSET_MAX_BYTES = 5 * 1024 * 1024
ASSET_MAX_PIXELS = 4096 * 4096
ASSET_EXTENSIONS = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
                    ".webp": "image/webp"}
ASSET_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}\.(png|jpg|jpeg|gif|webp)$")
OUTPUT_JPEG_QUALITY = 88
PILL_ALPHA = 0.45
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
HEX_COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")


def available():
    """(ok, reason): whether overlays can be drawn in this build."""
    if Image is None:
        return False, "Overlays need the Pillow image library, which is missing from this build (" + PIL_ERROR + ")."
    return True, ""


# ---------------------------------------------------------------- config ----
def _clamp_int(value, low, high, default):
    try:
        number = int(round(float(value)))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _opacity(value):
    """0.05-1.0; accepts a fraction (0.8) or a percentage (80)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 1.0
    if number != number:   # NaN
        return 1.0
    if number > 1.0:
        number /= 100.0
    return round(max(OPACITY_MIN, min(1.0, number)), 3)


def valid_asset_name(name):
    name = str(name or "")
    return bool(ASSET_NAME.match(name)) and ".." not in name and "/" not in name and "\\" not in name


def normalize_overlay(item, index=0):
    """One overlay dict with every field present and in range. Unknown keys are dropped. Never raises."""
    if not isinstance(item, dict):
        item = {}
    kind = item.get("type") if item.get("type") in OVERLAY_TYPES else "clock"
    raw_id = str(item.get("id") or "")
    overlay = {
        "id": raw_id if re.fullmatch(r"[A-Za-z0-9_-]{1,32}", raw_id) else f"ov{index + 1}{secrets.token_hex(3)}",
        "enabled": bool(item.get("enabled", True)),
        "type": kind,
        "position": item.get("position") if item.get("position") in POSITIONS else
        ("top-left" if kind == "image" else "bottom-right"),
        "offset_x": _clamp_int(item.get("offset_x", 24), -OFFSET_LIMIT, OFFSET_LIMIT, 24),
        "offset_y": _clamp_int(item.get("offset_y", 24), -OFFSET_LIMIT, OFFSET_LIMIT, 24),
        "opacity": _opacity(item.get("opacity", 1.0)),
    }
    if kind == "image":
        low, high, default = IMAGE_SIZE
        overlay["size"] = _clamp_int(item.get("size", default), low, high, default)
        asset = str(item.get("asset") or "")
        overlay["asset"] = asset if valid_asset_name(asset) else ""
    else:
        low, high, default = TEXT_SIZE
        overlay["size"] = _clamp_int(item.get("size", default), low, high, default)
        overlay["time_format"] = item.get("time_format") if item.get("time_format") in TIME_FORMATS else "12h"
        overlay["show_seconds"] = bool(item.get("show_seconds", False))
        overlay["date_format"] = item.get("date_format") if item.get("date_format") in DATE_FORMATS else "short"
        color = str(item.get("text_color") or "#FFFFFF")
        overlay["text_color"] = color.upper() if HEX_COLOR.match(color) else "#FFFFFF"
        overlay["bg_pill"] = bool(item.get("bg_pill", True))
    return overlay


def normalize_overlays(value):
    """Lenient: whatever is in cameras.json -> a clean list (bad entries fixed up, at most MAX_OVERLAYS)."""
    if not isinstance(value, list):
        return []
    result, seen = [], set()
    for index, item in enumerate(value[:MAX_OVERLAYS]):
        overlay = normalize_overlay(item, index)
        while overlay["id"] in seen:
            overlay["id"] = f"ov{index + 1}{secrets.token_hex(3)}"
        seen.add(overlay["id"])
        result.append(overlay)
    return result


def clean_overlays(value, base_dir=None):
    """Strict: the overlays list from an add / edit request. Raises ValueError with a message for the user."""
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise ValueError("Overlays must be a list.")
    if len(value) > MAX_OVERLAYS:
        raise ValueError(f"A camera can have at most {MAX_OVERLAYS} overlays.")
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("Each overlay must be an object.")
        if item.get("type") not in OVERLAY_TYPES:
            raise ValueError("Overlay type must be clock, date, datetime, or image.")
        if "position" in item and item["position"] not in POSITIONS:
            raise ValueError("Pick one of the nine overlay positions.")
    cleaned = normalize_overlays(value)
    for overlay in cleaned:
        if overlay["type"] != "image":
            continue
        if not overlay["asset"]:
            raise ValueError("Pick or upload an image for the image overlay.")
        if not os.path.isfile(asset_path(overlay["asset"], base_dir)):
            raise ValueError("That overlay image is no longer available; upload it again.")
    return cleaned


def summary(value):
    """Diagnostics: counts and types only (never file names)."""
    items = normalize_overlays(value)
    return {"count": len(items), "enabled": sum(1 for o in items if o["enabled"]),
            "types": sorted({o["type"] for o in items})}


# ---------------------------------------------------------------- assets ----
def assets_dir(base_dir=None):
    if base_dir is None:
        import app_core
        base_dir = app_core.support_dir()
    folder = os.path.join(base_dir, ASSET_DIR_NAME)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    return folder


def asset_path(name, base_dir=None):
    if not valid_asset_name(name):
        raise ValueError("Bad overlay image name.")
    folder = assets_dir(base_dir)
    path = os.path.realpath(os.path.join(folder, name))
    if os.path.dirname(path) != os.path.realpath(folder):
        raise ValueError("Bad overlay image name.")
    return path


def sniff_image(data):
    """The extension for PNG / JPEG / GIF / WebP magic bytes, else ''."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ""


def _safe_stem(filename):
    stem = os.path.splitext(os.path.basename(str(filename or "").replace("\\", "/")))[0]
    stem = re.sub(r"[^A-Za-z0-9_-]+", "-", stem).strip("-_").lower()[:40]
    return stem or "overlay"


def save_asset(filename, data, base_dir=None):
    """Validate and store an uploaded image. Returns the asset info dict. Raises ValueError."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ValueError("The image is empty.")
    if len(data) > ASSET_MAX_BYTES:
        raise ValueError(f"Images must be {ASSET_MAX_BYTES // (1024 * 1024)} MB or smaller.")
    ext = sniff_image(bytes(data[:16]))
    if not ext:
        raise ValueError("Upload a PNG, JPEG, GIF, or WebP image.")
    stored, out_ext = bytes(data), ext
    if Image is not None:
        # Decode it for real and store a clean PNG (drops metadata and anything hiding after the image data).
        try:
            with Image.open(io.BytesIO(stored)) as probe:
                probe.verify()
            with Image.open(io.BytesIO(stored)) as picture:
                if picture.width * picture.height > ASSET_MAX_PIXELS:
                    raise ValueError("Images must be at most 4096 x 4096 pixels.")
                picture.seek(0)
                converted = picture.convert("RGBA")
            buffer = io.BytesIO()
            converted.save(buffer, "PNG", optimize=False)
            stored, out_ext = buffer.getvalue(), ".png"
        except ValueError:
            raise
        except Exception:
            raise ValueError("That file is not a readable image.")
    name = f"{_safe_stem(filename)}-{secrets.token_hex(3)}{out_ext}"
    path = asset_path(name, base_dir)
    temp = path + ".part"
    with open(temp, "wb") as handle:
        handle.write(stored)
    os.replace(temp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return asset_info(name, base_dir)


def asset_info(name, base_dir=None):
    path = asset_path(name, base_dir)
    info = {"name": name, "bytes": os.path.getsize(path), "width": 0, "height": 0}
    if Image is not None:
        try:
            with Image.open(path) as picture:
                info["width"], info["height"] = picture.size
        except Exception:
            pass
    return info


def list_assets(base_dir=None):
    folder = assets_dir(base_dir)
    items = []
    for name in sorted(os.listdir(folder)):
        if valid_asset_name(name) and os.path.isfile(os.path.join(folder, name)):
            items.append(asset_info(name, base_dir))
    return items


def read_asset(name, base_dir=None):
    """(bytes, content type). Raises ValueError (bad name) or LookupError (missing)."""
    path = asset_path(name, base_dir)
    if not os.path.isfile(path):
        raise LookupError("No overlay image with that name.")
    with open(path, "rb") as handle:
        data = handle.read()
    return data, ASSET_EXTENSIONS[os.path.splitext(name)[1].lower()]


def delete_asset(name, base_dir=None):
    path = asset_path(name, base_dir)
    if not os.path.isfile(path):
        raise LookupError("No overlay image with that name.")
    os.remove(path)


# ------------------------------------------------------------------ text ----
def overlay_text(overlay, now=None):
    """The string a clock / date overlay shows at 'now' (a time.struct_time; default: local time)."""
    now = now or time.localtime()
    kind = overlay["type"]
    parts = []
    if kind in ("date", "datetime"):
        fmt = overlay.get("date_format", "short")
        if fmt == "numeric":
            parts.append(f"{now.tm_mon:02d}/{now.tm_mday:02d}/{now.tm_year}")
        elif fmt == "iso":
            parts.append(f"{now.tm_year}-{now.tm_mon:02d}-{now.tm_mday:02d}")
        elif fmt == "weekday":
            parts.append(f"{WEEKDAYS[now.tm_wday]}, {MONTHS[now.tm_mon - 1]} {now.tm_mday}")
        else:
            parts.append(f"{MONTHS[now.tm_mon - 1]} {now.tm_mday}, {now.tm_year}")
    if kind in ("clock", "datetime"):
        seconds = f":{now.tm_sec:02d}" if overlay.get("show_seconds") else ""
        if overlay.get("time_format") == "24h":
            parts.append(f"{now.tm_hour:02d}:{now.tm_min:02d}{seconds}")
        else:
            hour = now.tm_hour % 12 or 12
            parts.append(f"{hour}:{now.tm_min:02d}{seconds} {'AM' if now.tm_hour < 12 else 'PM'}")
    return "  ".join(parts)


FONT_CANDIDATES = (
    "/System/Library/Fonts/SFNS.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/Library/Fonts/Arial.ttf",
    os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "segoeui.ttf"),
    os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "arial.ttf"),
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
)
_FONT_CACHE = {}
_FONT_LOCK = threading.Lock()


def _font(px):
    with _FONT_LOCK:
        if px in _FONT_CACHE:
            return _FONT_CACHE[px]
        font = None
        for candidate in FONT_CANDIDATES:
            if os.path.isfile(candidate):
                try:
                    font = ImageFont.truetype(candidate, px)
                    break
                except Exception:
                    continue
        if font is None:
            try:
                font = ImageFont.load_default(size=px)   # Pillow 10.1+ (bundled FreeType font)
            except Exception:
                font = ImageFont.load_default()
        if len(_FONT_CACHE) > 64:
            _FONT_CACHE.clear()
        _FONT_CACHE[px] = font
        return font


def _hex_rgb(value):
    value = value.lstrip("#")
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))


def _with_opacity(layer, opacity):
    if opacity >= 0.999:
        return layer
    alpha = layer.getchannel("A").point([int(round(a * opacity)) for a in range(256)])
    layer.putalpha(alpha)
    return layer


_DIGITS = "0123456789"


def _digit_advance(font):
    """Widest 0-9 advance for this font, cached on the font object (fonts are themselves cached per size)."""
    width = getattr(font, "_b2o_digit_advance", None)
    if width is None:
        width = max(font.getlength(d) for d in _DIGITS)
        try:
            font._b2o_digit_advance = width
        except Exception:
            pass
    return width


def _tabular_runs(text, font):
    """Lay text out with tabular figures: every digit sits centered in a cell as wide as the widest digit, and
    runs of other characters keep their natural advance (and kerning). Returns ([(x, run)], total_advance), so
    the width depends only on the string's shape (a clock's AM/PM stops jittering as the seconds tick)."""
    cell = _digit_advance(font)
    runs, x = [], 0.0
    for run in re.findall(r"[0-9]|[^0-9]+", text):
        advance = font.getlength(run)
        if run in _DIGITS:
            runs.append((x + (cell - advance) / 2.0, run))
            x += cell
        else:
            runs.append((x, run))
            x += advance
    return runs, x


def render_text_layer(overlay, text, scale):
    """RGBA bitmap of the text, with the optional dark rounded pill behind it and opacity applied."""
    px = max(8, int(round(overlay["size"] * scale)))
    font = _font(px)
    pill = overlay.get("bg_pill", True)
    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    stroke = 0 if pill else max(1, px // 16)
    _, top, _, bottom = probe.textbbox((0, 0), text, font=font, stroke_width=stroke)
    runs, advance = _tabular_runs(text, font)
    pad_x = int(round(px * 0.45)) if pill else stroke + 1
    pad_y = int(round(px * 0.22)) if pill else stroke + 1
    width = max(1, int(math.ceil(advance)) + 2 * stroke + 2 * pad_x)
    height = max(1, bottom - top + 2 * pad_y)
    layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    if pill:
        draw.rounded_rectangle((0, 0, width - 1, height - 1), radius=min(height // 2, int(px * 0.5)),
                               fill=(0, 0, 0, int(255 * PILL_ALPHA)))
    x0, y = pad_x + stroke, pad_y - top
    if stroke:   # all outlines first, so one glyph's stroke never covers its neighbour's fill
        outline = (0, 0, 0, 200)
        for x, run in runs:
            draw.text((x0 + x, y), run, font=font, fill=outline, stroke_width=stroke, stroke_fill=outline)
    color = _hex_rgb(overlay["text_color"]) + (255,)
    for x, run in runs:
        draw.text((x0 + x, y), run, font=font, fill=color)
    return _with_opacity(layer, overlay["opacity"])


def render_image_layer(overlay, path, frame_size):
    frame_w, frame_h = frame_size
    with Image.open(path) as picture:
        picture.seek(0)
        source = picture.convert("RGBA")
    width = max(1, int(round(frame_w * overlay["size"] / 100.0)))
    height = max(1, int(round(source.height * width / max(1, source.width))))
    if height > frame_h:   # very tall logos: fit the frame height instead
        height = frame_h
        width = max(1, int(round(source.width * height / max(1, source.height))))
    layer = source.resize((width, height), Image.LANCZOS)
    return _with_opacity(layer, overlay["opacity"])


def place(position, layer_size, frame_size, offset_x, offset_y):
    """Top-left corner for a layer at one of the 9 anchors, clamped so it stays inside the frame when it fits.

    Offsets are margins from the anchored edges (left/top/right/bottom); for centred anchors they shift right / down.
    """
    lw, lh = layer_size
    fw, fh = frame_size
    vertical, _, horizontal = position.partition("-") if position != "center" else ("middle", "", "center")
    if horizontal == "left":
        x = offset_x
    elif horizontal == "right":
        x = fw - lw - offset_x
    else:
        x = (fw - lw) // 2 + offset_x
    if vertical == "top":
        y = offset_y
    elif vertical == "bottom":
        y = fh - lh - offset_y
    else:
        y = (fh - lh) // 2 + offset_y
    x = max(0, min(x, fw - lw)) if lw <= fw else 0
    y = max(0, min(y, fh - lh)) if lh <= fh else 0
    return int(x), int(y)


# ------------------------------------------------------------ compositor ----
class OverlayCompositor:
    """Draws one camera's overlays onto its JPEG frames. Thread-safe enough for one capture thread."""

    def __init__(self, overlays, base_dir=None, log=None, quality=OUTPUT_JPEG_QUALITY):
        self.overlays = [o for o in normalize_overlays(overlays) if o["enabled"]]
        self.base_dir = base_dir
        self.log = log or (lambda text: None)
        self.quality = quality
        self._layers = {}          # cache key -> RGBA layer
        self._last_in = None       # (input bytes, overlay state key) -> composited output
        self._last_out = b""
        self.renders = 0           # layers rendered (tests check the cache with this)
        self.composites = 0
        self.disabled_reason = ""
        ok, reason = available()
        if self.overlays and not ok:
            self.disabled_reason = reason
            self.log(reason + " The camera streams without its overlays.")

    @classmethod
    def from_spec(cls, spec, log=None, base_dir=None):
        return cls(spec.get("overlays") or [], base_dir=base_dir, log=log)

    @property
    def active(self):
        return bool(self.overlays) and not self.disabled_reason

    def _asset_mtime(self, overlay):
        try:
            path = asset_path(overlay["asset"], self.base_dir)
            return path, os.path.getmtime(path)
        except (OSError, ValueError):
            return "", None

    def _layer(self, overlay, frame_size, now):
        scale = frame_size[1] / float(REFERENCE_HEIGHT)
        style = tuple(sorted((k, v) for k, v in overlay.items() if k not in ("id", "position", "offset_x", "offset_y")))
        if overlay["type"] == "image":
            path, mtime = self._asset_mtime(overlay)
            if mtime is None:
                return None
            key = (overlay["id"], frame_size, mtime, style)
        else:
            text = overlay_text(overlay, now)
            key = (overlay["id"], frame_size, text, style)
        layer = self._layers.get(key)
        if layer is None:
            if len(self._layers) > 4 * max(1, len(self.overlays)):
                self._layers.clear()   # drop the bitmaps for clock texts that are no longer shown
            try:
                if overlay["type"] == "image":
                    layer = render_image_layer(overlay, path, frame_size)
                else:
                    layer = render_text_layer(overlay, text, scale)
            except Exception as error:  # noqa: BLE001 - a broken asset must not stop the stream
                self.log(f"Overlay skipped ({type(error).__name__}): {error}")
                layer = False
            self._layers[key] = layer
            self.renders += 1
        return layer or None

    def state_key(self, frame_size, now=None):
        now = now or time.localtime()
        parts = []
        for overlay in self.overlays:
            if overlay["type"] == "image":
                parts.append(self._asset_mtime(overlay)[1])
            else:
                parts.append(overlay_text(overlay, now))
        return (frame_size, tuple(parts))

    def compose_image(self, frame, now=None):
        """Blend the overlays onto a PIL RGB image in place and return it."""
        size = frame.size
        scale = size[1] / float(REFERENCE_HEIGHT)
        for overlay in self.overlays:
            layer = self._layer(overlay, size, now)
            if layer is None:
                continue
            if layer.width > size[0] or layer.height > size[1]:
                layer = layer.crop((0, 0, min(layer.width, size[0]), min(layer.height, size[1])))
            x, y = place(overlay["position"], layer.size, size,
                         int(round(overlay["offset_x"] * scale)), int(round(overlay["offset_y"] * scale)))
            frame.paste(layer, (x, y), layer)
        return frame

    def process(self, jpeg, target_size=None, now=None):
        """JPEG in -> JPEG out with the overlays drawn. Returns the input unchanged when inactive.

        target_size: the stream size; a frame of another size is fitted (letterboxed) first so overlay positions
        match the picture the NVR sees.
        """
        if not self.active or not jpeg:
            return jpeg
        now = now or time.localtime()
        with Image.open(io.BytesIO(jpeg)) as source:
            size = source.size
            out_size = tuple(target_size) if target_size else size
            key = (self.state_key(out_size, now), size)
            if self._last_in is not None and self._last_in[0] is jpeg and self._last_in[1] == key:
                return self._last_out
            if out_size != size:
                source.draft("RGB", out_size)   # JPEG DCT scaling: cheap decode of big frames
                picture = source.convert("RGB")
                ratio = min(out_size[0] / picture.width, out_size[1] / picture.height)
                fitted = picture.resize((max(1, int(picture.width * ratio)), max(1, int(picture.height * ratio))),
                                        Image.BILINEAR)
                frame = Image.new("RGB", out_size, (0, 0, 0))
                frame.paste(fitted, ((out_size[0] - fitted.width) // 2, (out_size[1] - fitted.height) // 2))
            else:
                frame = source.convert("RGB")
        self.compose_image(frame, now)
        buffer = io.BytesIO()
        frame.save(buffer, "JPEG", quality=self.quality)
        self._last_in = (jpeg, key)
        self._last_out = buffer.getvalue()
        self.composites += 1
        return self._last_out
