#!/usr/bin/env python3
"""Generate assets/AppIcon.ico (multi-size Windows icon) from assets/AppIcon.png.

    python3 scripts/generate_win_icon.py [--src assets/AppIcon.png] [--out assets/AppIcon.ico]

Sizes: 16, 20, 24, 32, 40, 48, 64, 128, 256 (PNG-compressed 256 entry, as Windows expects). Needs Pillow.
"""
import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)


def generate(src, out):
    from PIL import Image
    image = Image.open(src).convert("RGBA")
    side = max(image.size)
    if image.size[0] != image.size[1]:   # pad to a square so the icon is never stretched
        square = Image.new("RGBA", (side, side), (0, 0, 0, 0))
        square.paste(image, ((side - image.size[0]) // 2, (side - image.size[1]) // 2))
        image = square
    if side < 256:
        image = image.resize((256, 256), Image.LANCZOS)
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    image.save(out, format="ICO", sizes=[(s, s) for s in SIZES])
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--src", default=os.path.join(ROOT, "assets", "AppIcon.png"))
    parser.add_argument("--out", default=os.path.join(ROOT, "assets", "AppIcon.ico"))
    args = parser.parse_args(argv)
    if not os.path.isfile(args.src):
        print(f"generate_win_icon.py: missing {args.src}", file=sys.stderr)
        return 1
    print(generate(args.src, args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
