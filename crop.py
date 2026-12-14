"""Per-camera crop and zoom for webpage cameras (opt-in; cameras without it are untouched).

Done in the browser, the cheapest and most robust place: Chrome renders just the wanted region and the screenshot
IS the cropped picture, so the encoder, the overlays, the snapshots and the frozen-picture check all see the
cropped output unchanged, on macOS, Windows and Docker alike (every webpage camera captures through DevTools).

Saved per camera as spec["crop"] (only when the user saved one):
    {"mode": "rect" | "selector", "x": .., "y": .., "w": .., "h": .., "zoom": 1.0, "selector": "#map"}
* x, y, w, h are FRACTIONS (0..1) of the page viewport: x / y the top-left corner, w / h the size. Fractions
  keep working when the stream resolution or a visible window's size changes, and they are what a drag
  rectangle on a preview picture gives directly.
* zoom (1.0 - 4.0) is a page scale, like a browser's Ctrl-plus: the page is laid out in a viewport 1/zoom as large
  and drawn zoom times bigger. The fractions refer to that zoomed view.
* mode "selector": the first element matching the CSS selector is the region. Its box is looked up again after
  every load / auto-refresh and every few seconds; when the element is missing the last region found is kept, and
  before the first hit x, y, w, h (default: the whole page) is used.
All of this is pure bookkeeping: no I/O, and the tracker takes its clock as an argument, so tests use a fake one.
"""
import json
import math
import time

MODES = ("rect", "selector")
MIN_ZOOM, MAX_ZOOM = 1.0, 4.0
MIN_FRACTION = 0.01            # a region must be at least 1 % of the viewport in each direction
MAX_SELECTOR = 200
MAX_OUT = (4096, 2160)         # Chrome is never asked for a bigger picture than the largest stream
MAX_SCALE = 8.0
FOUND_EVERY = 10.0             # seconds between selector / scroll look-ups while things are fine
MISSING_EVERY = 2.0            # ... while the element has not been found (page still loading)
CHANGE_TOLERANCE = 0.002       # a region that moved less than this is not a change
FULL = (0.0, 0.0, 1.0, 1.0)

# [innerWidth, innerHeight, scrollX, scrollY]: where the page is scrolled (clips are in document coordinates)
SCROLL_EXPRESSION = "[window.innerWidth, window.innerHeight, window.scrollX, window.scrollY]"


def _number(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        try:
            if isinstance(value, str) and value.strip():
                value = float(value)
            else:
                raise ValueError
        except ValueError:
            raise ValueError(f"Crop {label} must be a number.") from None
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(f"Crop {label} must be a number.")
    return value


def clean_crop(value):
    """The validated crop entry, or None when there is none (null / {} / {"enabled": false}).

    Raises ValueError with a friendly message for anything outside the documented ranges."""
    if value is None or value is False or value == {}:
        return None
    if not isinstance(value, dict):
        raise ValueError("Crop settings must be an object.")
    if value.get("enabled") is False:
        return None
    mode = value.get("mode") or "rect"
    if mode not in MODES:
        raise ValueError("Crop mode must be 'rect' or 'selector'.")
    x = _number(value.get("x", 0.0), "x")
    y = _number(value.get("y", 0.0), "y")
    w = _number(value.get("w", 1.0), "width")
    h = _number(value.get("h", 1.0), "height")
    zoom = _number(value.get("zoom", 1.0), "zoom")
    if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
        raise ValueError("Crop x and y must be between 0 and 1 (a fraction of the page).")
    if w < MIN_FRACTION or h < MIN_FRACTION or w > 1.0001 or h > 1.0001:
        raise ValueError("Crop width and height must be between 0.01 and 1 (1 % to 100 % of the page).")
    if x + w > 1.0001 or y + h > 1.0001:
        raise ValueError("The crop region must stay inside the page (x + width and y + height at most 1).")
    if not MIN_ZOOM <= zoom <= MAX_ZOOM:
        raise ValueError(f"Zoom must be between {MIN_ZOOM:g} and {MAX_ZOOM:g}.")
    result = {"mode": mode, "x": round(x, 4), "y": round(y, 4),
              "w": round(min(w, 1.0 - x), 4), "h": round(min(h, 1.0 - y), 4), "zoom": round(zoom, 2)}
    if mode == "selector":
        selector = str(value.get("selector") or "").strip()
        if not selector:
            raise ValueError("Enter a CSS selector, or switch the crop to a rectangle.")
        if len(selector) > MAX_SELECTOR:
            raise ValueError(f"The CSS selector can be at most {MAX_SELECTOR} characters.")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in selector):
            raise ValueError("The CSS selector cannot contain line breaks or control characters.")
        result["selector"] = selector
    return result


def safe_crop(value):
    """clean_crop for a hand-edited cameras.json entry: a bad one means no crop, never a crash."""
    try:
        return clean_crop(value)
    except ValueError:
        return None


def region(crop):
    return (crop["x"], crop["y"], crop["w"], crop["h"]) if crop else FULL


def zoom_of(crop):
    return float(crop["zoom"]) if crop else 1.0


def is_active(crop):
    """True when the picture differs from the plain page: a selector, a smaller region or a zoom."""
    if not crop:
        return False
    return crop.get("mode") == "selector" or region(crop) != FULL or zoom_of(crop) != 1.0


def selector_expression(selector):
    """JavaScript for Runtime.evaluate: null when nothing matches (or the selector is invalid), else
    [left, top, width, height, innerWidth, innerHeight, scrollX, scrollY] of the first match."""
    return ("(function(){try{var e=document.querySelector(" + json.dumps(str(selector)) + ");if(!e)return null;"
            "var r=e.getBoundingClientRect();return [r.left,r.top,r.width,r.height,window.innerWidth,"
            "window.innerHeight,window.scrollX,window.scrollY];}catch(x){return null;}})()")


def rect_from_box(box):
    """(x, y, w, h) fractions of the viewport for a selector_expression() result, or None when the element is not
    usably visible (hidden, off screen, tiny, or garbage values)."""
    if not isinstance(box, (list, tuple)):
        return None
    try:
        left, top, width, height, vw, vh = (float(box[i]) for i in range(6))
    except (TypeError, ValueError, IndexError):
        return None
    if not all(math.isfinite(v) for v in (left, top, width, height, vw, vh)) or vw <= 0 or vh <= 0 or width < 2 or height < 2:
        return None
    x0, y0 = max(0.0, left), max(0.0, top)
    x1, y1 = min(vw, left + width), min(vh, top + height)    # only the part that is on screen
    w, h = (x1 - x0) / vw, (y1 - y0) / vh
    if w < MIN_FRACTION or h < MIN_FRACTION:
        return None
    return (round(x0 / vw, 4), round(y0 / vh, 4), round(w, 4), round(h, 4))


def layout_size(width, height, zoom):
    """The page's layout viewport (CSS px) when the stream is width x height at this zoom."""
    return max(1, int(round(width / zoom))), max(1, int(round(height / zoom)))


def viewport_params(width, height, zoom=1.0):
    """Parameters for Emulation.setDeviceMetricsOverride. Zoom 1 is exactly what the app always sent."""
    zoom = float(zoom or 1.0)
    lw, lh = layout_size(width, height, zoom)
    return {"width": lw, "height": lh, "deviceScaleFactor": zoom if zoom != 1.0 else 1, "mobile": False}


def fit_region(rect, view_size, out_size, fit):
    """"fill" crops the region (around its centre) to the stream's aspect ratio so no bars are needed; "fit" and
    "stretch" keep the region as chosen (ffmpeg adds bars / stretches). view_size: the layout viewport in px."""
    if fit != "fill":
        return rect
    x, y, w, h = rect
    vw, vh = view_size
    pw, ph = w * vw, h * vh
    aspect = out_size[0] / float(out_size[1])
    if pw <= 0 or ph <= 0:
        return rect
    if pw / ph > aspect:                       # too wide: trim the sides
        new_w = ph * aspect
        return (x + (pw - new_w) / 2.0 / vw, y, new_w / vw, h)
    new_h = pw / aspect                        # too tall: trim top and bottom
    return (x, y + (ph - new_h) / 2.0 / vh, w, new_h / vh)


def clip_params(rect, view_size, out_size, zoom=1.0, scroll=(0.0, 0.0)):
    """The "clip" for Page.captureScreenshot. x / y / width / height are CSS px in document coordinates (so the scroll
    offset is added); Chrome returns a picture of width * scale * zoom by height * scale * zoom pixels, so scale
    renders the region at the stream's size, sharply, instead of enlarging a small picture afterwards."""
    x, y, w, h = rect
    vw, vh = view_size
    zoom = float(zoom or 1.0)
    css_w, css_h = w * vw, h * vh
    scale = min(out_size[0] / (css_w * zoom), out_size[1] / (css_h * zoom))
    scale = min(scale, MAX_OUT[0] / (css_w * zoom), MAX_OUT[1] / (css_h * zoom), MAX_SCALE)
    scale = max(0.05, scale)
    return {"x": round(x * vw + scroll[0], 2), "y": round(y * vh + scroll[1], 2),
            "width": round(css_w, 2), "height": round(css_h, 2), "scale": round(scale, 4)}


class CropTracker:
    """Which region to capture right now, and when to look the selector up again."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.crop = None
        self.out_size = (1280, 720)
        self.fit = "fit"
        self.rect = FULL            # the last region found for a selector
        self.found = False          # the selector matched the last time it was looked up
        self.ever_found = False
        self.scroll = (0.0, 0.0)
        self._next_look = 0.0

    def configure(self, crop, out_size, fit):
        self.crop = safe_crop(crop)
        self.out_size = (int(out_size[0]), int(out_size[1]))
        self.fit = fit
        self.rect = region(self.crop)
        self.found = self.ever_found = False
        self.reload()

    @property
    def active(self):
        return is_active(self.crop)

    @property
    def zoom(self):
        return zoom_of(self.crop)

    @property
    def selector(self):
        return (self.crop or {}).get("selector") if (self.crop or {}).get("mode") == "selector" else None

    def reload(self):
        """The page is (re)loading: look again at once and then every 2 s until it is found. The last region stays."""
        self.found = False
        self._next_look = 0.0

    def look_due(self):
        """True when the page should be asked for the selector's box (or, for a rectangle, the scroll position).
        Asking marks the next look: 10 s later after a hit, 2 s after a miss."""
        if not self.active:
            return False
        now = self.clock()
        if now < self._next_look:
            return False
        self._next_look = now + (FOUND_EVERY if self.found or not self.selector else MISSING_EVERY)
        return True

    def expression(self):
        return selector_expression(self.selector) if self.selector else SCROLL_EXPRESSION

    def note_result(self, value):
        """Feed the evaluated expression's value back. Returns "found" / "missing" / "moved" when something worth
        logging happened (a selector found again after a miss, lost, or moved), else None. Never raises."""
        event = None
        try:
            if self.selector:
                rect = rect_from_box(value) if value else None
                if isinstance(value, (list, tuple)) and len(value) >= 8:
                    self.scroll = (float(value[6]), float(value[7]))
                if rect is None:
                    self._next_look = self.clock() + MISSING_EVERY
                    lost, self.found = self.found, False
                    return "missing" if lost else None
                self._next_look = self.clock() + FOUND_EVERY
                moved = any(abs(a - b) > CHANGE_TOLERANCE for a, b in zip(rect, self.rect))
                event = "found" if not self.found else ("moved" if moved else None)
                self.rect, self.found = rect, True
                self.ever_found = True
            elif isinstance(value, (list, tuple)) and len(value) >= 4:
                self.scroll = (float(value[2]), float(value[3]))
        except (TypeError, ValueError):
            return None
        return event

    def current_rect(self):
        return self.rect if self.selector else region(self.crop)

    def clip(self, viewport):
        """The Page.captureScreenshot clip for a stream viewport (width, height), or None when no crop is active."""
        if not self.active:
            return None
        view = layout_size(viewport[0], viewport[1], self.zoom)
        rect = fit_region(self.current_rect(), view, self.out_size, self.fit)
        return clip_params(rect, view, self.out_size, self.zoom, self.scroll)

    def status(self):
        """A short line for the camera detail: what the selector is doing."""
        if not self.selector:
            return ""
        if self.found:
            return "crop: selector found"
        return "crop: selector not found, using the last region" if self.ever_found else "crop: selector not found yet, using the configured region"
