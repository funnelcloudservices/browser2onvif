#!/usr/bin/env python3
"""Generate the Finder background for the Browser2ONVIF .dmg installer.

Writes two PNGs that build_dmg.sh merges into one Retina-aware TIFF on the Mac:
  assets/dmg_background.png      660x400   (1x, Finder window size in points)
  assets/dmg_background@2x.png  1320x800   (2x, Retina)

Everything is drawn at 4x and downsampled with Lanczos, so the 1x and 2x images
are both crisply antialiased. The PNGs carry no text/EXIF/time/ICC metadata.

Usage:  python3 scripts/generate_dmg_bg.py [--out-dir assets]
Needs:  Pillow (pip install pillow). Only needed to regenerate the art; the
        generated PNGs are committed, so build_dmg.sh does not need Python.
"""
from __future__ import annotations

import argparse
import hashlib
import math
import os
import sys

try:
    from PIL import Image, ImageDraw, ImageFilter, ImageFont
except ImportError:  # pragma: no cover
    sys.exit("generate_dmg_bg.py needs Pillow: python3 -m pip install pillow")

# Logical canvas (points) and Finder icon slots; keep in sync with build_dmg.sh.
WIDTH, HEIGHT = 660, 400
APP_SLOT = (175, 215)
APPS_SLOT = (485, 215)
ICON_SIZE = 110
SUPERSAMPLE = 4  # draw at 4x, downsample to 2x and 1x

# Ocean Slate Teal palette.
BG_TOP = (0x0F, 0x17, 0x2A)      # #0f172a
BG_BOTTOM = (0x13, 0x22, 0x38)   # #132238
TEAL = (0x0E, 0xA5, 0xA4)        # #0ea5a4
TEAL_LIGHT = (0x2D, 0xD4, 0xBF)  # #2dd4bf
TEXT = (0xE2, 0xE8, 0xF0)        # slate-200
MUTED = (0x94, 0xA3, 0xB8)       # slate-400

TITLE = "Browser2ONVIF"
FOOTER = "Drag Browser2ONVIF to Applications to install"

# Fonts tried in order (macOS first, then common Linux fonts). Bold/regular lists.
BOLD_FONTS = [
    "/System/Library/Fonts/SFNS.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/Library/Fonts/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/usr/share/fonts/truetype/sand-box/google/Inter/Inter-VariableFont_opsz,wght.ttf",
    "/usr/share/fonts/truetype/inter/Inter-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]
REGULAR_FONTS = [
    "/System/Library/Fonts/SFNS.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/Library/Fonts/Arial.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/usr/share/fonts/truetype/sand-box/google/Inter/Inter-VariableFont_opsz,wght.ttf",
    "/usr/share/fonts/truetype/inter/Inter-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]


def load_font(candidates: list[str], size: int, weight: int) -> ImageFont.ImageFont:
    for path in candidates:
        if not os.path.exists(path):
            continue
        try:
            font = ImageFont.truetype(path, size)
        except OSError:
            continue
        # Variable fonts (SF, Inter): pick the weight axis when there is one.
        try:
            axes = font.get_variation_axes()
            values = []
            for axis in axes:
                name = axis.get("name", b"")
                name = name.decode() if isinstance(name, bytes) else str(name)
                if name.lower() in ("weight", "wght"):
                    values.append(max(axis["minimum"], min(axis["maximum"], weight)))
                else:
                    values.append(axis.get("default", axis["minimum"]))
            if values:
                font.set_variation_by_axes(values)
        except (OSError, AttributeError, KeyError, ValueError):
            pass
        return font
    return ImageFont.load_default(size=size)


def lerp(a: tuple[int, ...], b: tuple[int, ...], t: float) -> tuple[int, ...]:
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))


def render(scale: int) -> Image.Image:
    """Draw the background at WIDTH*scale x HEIGHT*scale."""
    w, h = WIDTH * scale, HEIGHT * scale
    s = lambda v: round(v * scale)  # noqa: E731  points -> pixels

    # 1. Subtle diagonal gradient #0f172a -> #132238.
    # Rotate an oversized square gradient and centre-crop it, so no corner is ever empty.
    side = math.ceil(math.hypot(w, h)) + 4
    grad = Image.linear_gradient("L").resize((side, side), Image.BICUBIC).rotate(-35, resample=Image.BICUBIC)
    left, top = (side - w) // 2, (side - h) // 2
    grad = grad.crop((left, top, left + w, top + h))
    img = Image.composite(Image.new("RGB", (w, h), BG_BOTTOM), Image.new("RGB", (w, h), BG_TOP), grad)

    # 2. Very soft teal glow behind the arrow / header.
    glow = Image.new("L", (w, h), 0)
    gd = ImageDraw.Draw(glow)
    gd.ellipse((s(170), s(90), s(490), s(330)), fill=40)
    gd.ellipse((s(230), s(-120), s(430), s(80)), fill=26)
    glow = glow.filter(ImageFilter.GaussianBlur(s(70)))
    img = Image.composite(Image.new("RGB", (w, h), TEAL), img, glow)

    draw = ImageDraw.Draw(img, "RGBA")

    # 3. Faint plates behind the two icon slots (icon + Finder label area).
    for cx, cy in (APP_SLOT, APPS_SLOT):
        half = ICON_SIZE / 2 + 22
        draw.rounded_rectangle(
            (s(cx - half), s(cy - half - 4), s(cx + half), s(cy + half + 22)),
            radius=s(22), fill=(255, 255, 255, 9), outline=(255, 255, 255, 18), width=max(1, s(1)),
        )

    # 4. Header: title + short teal accent bar.
    title_font = load_font(BOLD_FONTS, s(24), 700)
    tb = draw.textbbox((0, 0), TITLE, font=title_font)
    tw = tb[2] - tb[0]
    draw.text((w / 2 - tw / 2 - tb[0], s(42) - tb[1]), TITLE, font=title_font, fill=TEXT)
    bar_w, bar_y = s(36), s(42) + (tb[3] - tb[1]) + s(12)
    draw.rounded_rectangle((w / 2 - bar_w / 2, bar_y, w / 2 + bar_w / 2, bar_y + s(3)), radius=s(1.5), fill=TEAL_LIGHT)

    # 5. Drag arrow centred between the two slots: teal gradient shaft + rounded chevron head.
    mid_x = (APP_SLOT[0] + APPS_SLOT[0]) / 2
    y = APP_SLOT[1]
    x0, x1 = mid_x - 62, mid_x + 62
    thick = 5
    arrow = Image.new("L", (w, h), 0)
    ad = ImageDraw.Draw(arrow)
    ad.line((s(x0), s(y), s(x1 - 3), s(y)), fill=255, width=s(thick))
    r = s(thick / 2)
    ad.ellipse((s(x0) - r, s(y) - r, s(x0) + r, s(y) + r), fill=255)  # round tail cap
    head = 20
    for dy in (-1, 1):
        ad.line((s(x1 - head), s(y + dy * head), s(x1), s(y)), fill=255, width=s(thick))
        hx, hy = s(x1 - head), s(y + dy * head)
        ad.ellipse((hx - r, hy - r, hx + r, hy + r), fill=255)
    ad.ellipse((s(x1) - r, s(y) - r, s(x1) + r, s(y) + r), fill=255)
    # Horizontal teal gradient across the arrow.
    ramp = Image.new("RGB", (w, h))
    rd = ImageDraw.Draw(ramp)
    left, right = s(x0 - 4), s(x1 + 4)
    for px in range(left, right + 1):
        rd.line((px, 0, px, h), fill=lerp(TEAL, TEAL_LIGHT, (px - left) / max(1, right - left)))
    # Soft glow under the arrow, then the arrow itself.
    halo = arrow.filter(ImageFilter.GaussianBlur(s(6))).point(lambda v: v * 45 // 255)
    img = Image.composite(Image.new("RGB", (w, h), TEAL_LIGHT), img, halo)
    img = Image.composite(ramp, img, arrow)

    # 6. Footer hint.
    draw = ImageDraw.Draw(img, "RGBA")
    foot_font = load_font(REGULAR_FONTS, s(13), 500)
    fb = draw.textbbox((0, 0), FOOTER, font=foot_font)
    fw = fb[2] - fb[0]
    draw.text((w / 2 - fw / 2 - fb[0], s(356) - fb[1]), FOOTER, font=foot_font, fill=MUTED)
    return img


def save_clean_png(img: Image.Image, path: str) -> None:
    """Save as plain RGB PNG: no text, EXIF, ICC, time or dpi chunks."""
    clean = Image.new("RGB", img.size)
    clean.paste(img.convert("RGB"))
    clean.info = {}
    clean.save(path, format="PNG", optimize=True)


def main(argv: list[str] | None = None) -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out-dir", default=os.path.join(os.path.dirname(here), "assets"),
                        help="output folder (default: <repo>/assets)")
    args = parser.parse_args(argv)
    os.makedirs(args.out_dir, exist_ok=True)

    master = render(SUPERSAMPLE)
    outputs = {
        "dmg_background@2x.png": master.resize((WIDTH * 2, HEIGHT * 2), Image.LANCZOS),
        "dmg_background.png": master.resize((WIDTH, HEIGHT), Image.LANCZOS),
    }
    for name, img in outputs.items():
        path = os.path.join(args.out_dir, name)
        save_clean_png(img, path)
        with open(path, "rb") as handle:
            digest = hashlib.sha256(handle.read()).hexdigest()
        print(f"wrote {path}  {img.size[0]}x{img.size[1]}  sha256={digest[:16]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
