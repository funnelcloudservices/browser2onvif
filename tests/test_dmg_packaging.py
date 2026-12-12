"""Tests for the .dmg packaging: build_dmg.sh and scripts/generate_dmg_bg.py.

Runs on any OS. The macOS-only steps are exercised with tiny stand-in commands
(uname, hdiutil, ditto, plutil, xcrun, osascript, codesign) placed first on PATH,
so the whole script flow is checked without a Mac.

    python3 -m unittest tests/test_dmg_packaging.py
"""
from __future__ import annotations

import os
import re
import stat
import struct
import subprocess
import sys
import tempfile
import textwrap
import unittest
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILD_DMG = os.path.join(ROOT, "build_dmg.sh")
GENERATOR = os.path.join(ROOT, "scripts", "generate_dmg_bg.py")
ASSETS = os.path.join(ROOT, "assets")

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None

PERSONAL_PATTERNS = [
    r"/Users/[A-Za-z]",          # a real home folder path
    r"/home/[A-Za-z]", r"C:\\Users\\[A-Za-z]",   # Linux / Windows home folders
    r"[\w.+-]+@[\w-]+\.(com|net|org|io|me|house|us|dev)\b",  # email / Apple ID
    r"\b(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{10}\b",   # Apple team ID shape
    r"Developer ID Application: [A-Za-z]",                   # a concrete identity
]


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120, **kw)


def png_chunks(path):
    with open(path, "rb") as handle:
        data = handle.read()
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "not a PNG"
    pos, chunks = 8, []
    while pos < len(data):
        length, kind = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + length]
        crc = struct.unpack(">I", data[pos + 8 + length:pos + 12 + length])[0]
        assert zlib.crc32(kind + body) & 0xFFFFFFFF == crc, "bad chunk CRC"
        chunks.append(kind.decode("latin-1"))
        pos += 12 + length
    return chunks, data


class BuildDmgScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(BUILD_DMG, encoding="utf-8") as handle:
            cls.source = handle.read()

    def test_executable(self):
        self.assertTrue(os.stat(BUILD_DMG).st_mode & stat.S_IXUSR, "build_dmg.sh must be chmod +x")

    def test_bash_syntax(self):
        result = run(["bash", "-n", BUILD_DMG])
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_help_documents_all_flags(self):
        for flag in ("--help", "-h"):
            result = run([BUILD_DMG, flag])
            self.assertEqual(result.returncode, 0, result.stderr)
            for option in ("--app", "--skip-app-build", "--version", "--out", "--sign", "--notarize",
                           "--no-finder-layout", "CODESIGN_IDENTITY", "NOTARY_PROFILE"):
                self.assertIn(option, result.stdout, f"--help does not mention {option}")

    def test_strict_mode_and_trap(self):
        self.assertRegex(self.source, r"(?m)^set -euo pipefail$")
        self.assertRegex(self.source, r"(?m)^trap cleanup EXIT$")
        self.assertIn("mktemp -d", self.source)
        self.assertIn("hdiutil detach", self.source)

    def test_uses_native_tools_only(self):
        for tool in ("hdiutil create", "hdiutil attach", "hdiutil convert", "UDRW", "UDZO", "zlib-level=9",
                     "ditto", "ln -s /Applications", "osascript", "shasum -a 256",
                     "xcrun notarytool submit", "xcrun stapler staple",
                     "--options runtime --timestamp", ".VolumeIcon.icns", ".background"):
            self.assertIn(tool, self.source)
        self.assertNotRegex(self.source, r"\bbrew\b|create-dmg|/opt/homebrew|/usr/local/bin")

    def test_no_personal_identifiers(self):
        for pattern in PERSONAL_PATTERNS:
            self.assertIsNone(re.search(pattern, self.source), f"personal-looking text matches {pattern}")

    def test_unknown_flag_fails(self):
        result = run([BUILD_DMG, "--bogus"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown option", result.stderr)

    def test_missing_app_fails_clearly(self):
        result = run([BUILD_DMG, "--app", "/definitely/not/here/Browser2ONVIF.app"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--app path does not exist", result.stderr)

    def test_bad_version_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = make_fake_app(tmp)
            result = run([BUILD_DMG, "--app", app, "--version", "1.0;rm -rf /"])
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("--version may only contain", result.stderr)

    def test_notarize_requires_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = make_fake_app(tmp)
            env = clean_env()
            env["NOTARY_PROFILE"] = "example-profile"
            result = run([BUILD_DMG, "--app", app], env=env)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("needs a Developer ID identity", result.stderr)

    def test_non_macos_fails_clearly(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = make_fake_app(tmp)
            shims = os.path.join(tmp, "bin")
            os.makedirs(shims)
            write_exec(os.path.join(shims, "uname"), "#!/bin/sh\necho Linux\n")
            env = clean_env(path_prefix=shims)
            result = run([BUILD_DMG, "--app", app], env=env)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("needs macOS", result.stderr)


# ---------- simulated macOS run ----------

HDIUTIL_SHIM = textwrap.dedent(r"""
    #!/bin/bash
    # Stand-in for hdiutil: records calls and fakes images with plain folders.
    echo "hdiutil $*" >> "$SHIM_LOG"
    cmd="$1"; shift
    case "$cmd" in
      create)
        src=""; out=""
        while [[ $# -gt 0 ]]; do
          case "$1" in -srcfolder) src="$2"; shift 2 ;; -volname|-fs|-format|-size) shift 2 ;; -*) shift ;; *) out="$1"; shift ;; esac
        done
        echo "$src" > "$out"
        (cd "$src" && find . | sort) > "$SHIM_DIR/staged.txt"
        ls -la "$src" > "$SHIM_DIR/staged_ls.txt"
        ;;
      attach)
        src="$(cat "$1")"
        if [[ -n "${SHIM_ATTACH_NOMOUNT:-}" ]]; then
          printf '/dev/disk9\tGUID_partition_scheme\t\n/dev/disk9s1\tApple_HFS\t/nonexistent/mount\n'; exit 0
        fi
        mkdir -p "$SHIM_MOUNT"; cp -a "$src/." "$SHIM_MOUNT/"
        printf '/dev/disk9          \tGUID_partition_scheme          \t\n/dev/disk9s1        \tApple_HFS                      \t%s\n' "$SHIM_MOUNT"
        ;;
      detach) ;;
      convert)
        out=""
        while [[ $# -gt 0 ]]; do case "$1" in -o) out="$2"; shift 2 ;; *) shift ;; esac; done
        echo "fake compressed image" > "$out"
        ;;
      verify) ;;
      *) echo "unexpected hdiutil $cmd" >&2; exit 2 ;;
    esac
""").lstrip()


def write_exec(path, body):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(body)
    os.chmod(path, 0o755)


def clean_env(path_prefix=None):
    env = {k: v for k, v in os.environ.items() if k not in ("CODESIGN_IDENTITY", "NOTARY_PROFILE")}
    if path_prefix:
        env["PATH"] = path_prefix + os.pathsep + env.get("PATH", "/usr/bin:/bin")
    return env


def make_fake_app(base, version="2.0.0"):
    app = os.path.join(base, "Browser2ONVIF.app")
    os.makedirs(os.path.join(app, "Contents", "MacOS"), exist_ok=True)
    os.makedirs(os.path.join(app, "Contents", "Resources"), exist_ok=True)
    with open(os.path.join(app, "Contents", "Info.plist"), "w", encoding="utf-8") as handle:
        handle.write(f"<plist><dict><key>CFBundleShortVersionString</key><string>{version}</string></dict></plist>")
    with open(os.path.join(app, "Contents", "Resources", "AppIcon.icns"), "wb") as handle:
        handle.write(b"icns\x00\x00\x00\x08")
    write_exec(os.path.join(app, "Contents", "MacOS", "Browser2ONVIF"), "#!/bin/sh\n")
    return app


class SimulatedMacRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = self.tmp.name
        self.app = make_fake_app(os.path.join(base, "src"))
        self.out = os.path.join(base, "out")
        self.shim_dir = os.path.join(base, "shim")
        self.tmpdir = os.path.join(base, "tmp")
        os.makedirs(self.shim_dir)
        os.makedirs(self.tmpdir)
        bin_dir = os.path.join(base, "bin")
        os.makedirs(bin_dir)
        self.log = os.path.join(self.shim_dir, "calls.log")
        open(self.log, "w").close()
        write_exec(os.path.join(bin_dir, "uname"), "#!/bin/sh\necho Darwin\n")
        write_exec(os.path.join(bin_dir, "hdiutil"), HDIUTIL_SHIM)
        write_exec(os.path.join(bin_dir, "ditto"), '#!/bin/sh\necho "ditto $*" >> "$SHIM_LOG"\ncp -a "$1" "$2"\n')
        write_exec(os.path.join(bin_dir, "plutil"),
                   '#!/bin/sh\nsed -n "s#.*<key>$2</key><string>\\([^<]*\\)</string>.*#\\1#p" "$6"\n')
        write_exec(os.path.join(bin_dir, "xcrun"), '#!/bin/sh\necho "xcrun $*" >> "$SHIM_LOG"\nexit 1\n')
        write_exec(os.path.join(bin_dir, "osascript"),
                   '#!/bin/sh\necho "osascript $*" >> "$SHIM_LOG"\ncp "$1" "$SHIM_DIR/layout.applescript"\n'
                   'echo "execution error: Not authorized to send Apple events to Finder. (-1743)" >&2\nexit 1\n')
        write_exec(os.path.join(bin_dir, "codesign"), '#!/bin/sh\necho "codesign $*" >> "$SHIM_LOG"\n')
        write_exec(os.path.join(bin_dir, "file"), '#!/bin/sh\necho "$1: data"\n')
        self.env = clean_env(path_prefix=bin_dir)
        self.env.update(SHIM_LOG=self.log, SHIM_DIR=self.shim_dir,
                        SHIM_MOUNT=os.path.join(base, "Volumes", "Browser2ONVIF"), TMPDIR=self.tmpdir)

    def tearDown(self):
        self.tmp.cleanup()

    def calls(self):
        with open(self.log, encoding="utf-8") as handle:
            return handle.read()

    def leftover_temp(self):
        return [n for n in os.listdir(self.tmpdir) if n.startswith("b2o-dmg.")]

    def test_full_flow_without_finder(self):
        result = run([BUILD_DMG, "--app", self.app, "--out", self.out, "--no-finder-layout"], env=self.env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        dmg = os.path.join(self.out, "Browser2ONVIF-2.0.0-macOS.dmg")
        self.assertTrue(os.path.isfile(dmg))
        with open(dmg + ".sha256", encoding="utf-8") as handle:
            line = handle.read().split()
        self.assertEqual(line[1], "Browser2ONVIF-2.0.0-macOS.dmg")
        self.assertRegex(line[0], r"^[0-9a-f]{64}$")
        calls = self.calls()
        self.assertIn("-format UDRW", calls)
        self.assertIn("-format UDZO -imagekey zlib-level=9", calls)
        self.assertIn("hdiutil detach /dev/disk9", calls)
        self.assertNotIn("osascript", calls)
        self.assertNotIn("codesign", calls)
        with open(os.path.join(self.shim_dir, "staged.txt"), encoding="utf-8") as handle:
            staged = handle.read().split()
        for item in ("./Browser2ONVIF.app", "./Applications", "./.background/dmg_background.png", "./.VolumeIcon.icns"):
            self.assertIn(item, staged)
        with open(os.path.join(self.shim_dir, "staged_ls.txt"), encoding="utf-8") as handle:
            self.assertIn("Applications -> /Applications", handle.read())
        self.assertEqual(self.leftover_temp(), [], "temporary folder was not cleaned up")

    def test_version_flag_and_finder_failure_is_only_a_warning(self):
        result = run([BUILD_DMG, "--app", self.app, "--out", self.out, "--version", "3.1.4-beta"], env=self.env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(os.path.isfile(os.path.join(self.out, "Browser2ONVIF-3.1.4-beta-macOS.dmg")))
        self.assertIn("Finder layout skipped", result.stderr)
        with open(os.path.join(self.shim_dir, "layout.applescript"), encoding="utf-8") as handle:
            script = handle.read()
        self.assertIn("set icon size of viewOptions to 110", script)
        self.assertIn('set position of item "Browser2ONVIF.app" of container window to {175, 215}', script)
        self.assertIn('set position of item "Applications" of container window to {485, 215}', script)
        self.assertIn('background picture of viewOptions to file ".background:dmg_background.png"', script)
        self.assertIn("{200, 120, 860, 548}", script)

    def test_version_falls_back_to_default(self):
        app = make_fake_app(os.path.join(self.tmp.name, "noversion"), version="")
        result = run([BUILD_DMG, "--app", app, "--out", self.out, "--no-finder-layout"], env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(os.path.isfile(os.path.join(self.out, "Browser2ONVIF-1.0.0-macOS.dmg")))

    def test_signing_commands(self):
        env = dict(self.env, CODESIGN_IDENTITY="Developer ID Application: Example (EXAMPLE)")
        result = run([BUILD_DMG, "--app", self.app, "--out", self.out, "--no-finder-layout"], env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertRegex(calls, r"codesign --deep --force --options runtime --timestamp --sign .*Browser2ONVIF\.app")
        self.assertRegex(calls, r"codesign --force --timestamp --sign .*Browser2ONVIF-2\.0\.0-macOS\.dmg")
        # The original app is never signed in place, only the staged copy.
        self.assertNotIn(self.app + "\n", calls)

    def test_failure_after_mount_detaches_and_cleans_up(self):
        env = dict(self.env, SHIM_ATTACH_NOMOUNT="1")
        result = run([BUILD_DMG, "--app", self.app, "--out", self.out, "--no-finder-layout"], env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not find where the image was mounted", result.stderr)
        self.assertIn("hdiutil detach /dev/disk9", self.calls(), "trap did not detach the mounted image")
        self.assertEqual(self.leftover_temp(), [], "temporary folder was not cleaned up")
        self.assertFalse(os.path.exists(os.path.join(self.out, "Browser2ONVIF-2.0.0-macOS.dmg")))


@unittest.skipIf(Image is None, "Pillow not installed")
class BackgroundGeneratorTests(unittest.TestCase):
    EXPECTED = {"dmg_background.png": (660, 400), "dmg_background@2x.png": (1320, 800)}

    def check_png(self, path, size):
        self.assertTrue(os.path.isfile(path), path)
        with Image.open(path) as img:
            img.load()
            self.assertEqual(img.size, size)
            self.assertEqual(img.mode, "RGB")
            # Non-blank: real tonal range, teal accent present, mostly dark background.
            extrema = img.convert("L").getextrema()
            self.assertGreater(extrema[1] - extrema[0], 120, "image looks blank")
            self.assertGreater(len(img.getcolors(maxcolors=1 << 20) or []), 500, "too few colours")
            raw = img.resize((165, 100)).tobytes()
            teal = sum(1 for i in range(0, len(raw), 3) if raw[i + 1] > 140 and raw[i + 2] > 130 and raw[i] < 90)
            self.assertGreater(teal, 5, "teal accent missing")
            corner = img.getpixel((2, 2))
            self.assertLess(max(corner), 60, "background should be dark slate")
            self.assertEqual(dict(img.info), {}, f"unexpected metadata {img.info}")
        chunks, data = png_chunks(path)
        self.assertTrue(set(chunks) <= {"IHDR", "IDAT", "IEND"}, f"extra PNG chunks: {chunks}")
        for needle in (b"/Users/", b"tEXt", b"iTXt", b"eXIf", b"tIME"):
            self.assertNotIn(needle, data)

    def test_generator_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run([sys.executable, GENERATOR, "--out-dir", tmp])
            self.assertEqual(result.returncode, 0, result.stderr)
            for name, size in self.EXPECTED.items():
                self.check_png(os.path.join(tmp, name), size)

    def test_committed_assets(self):
        for name, size in self.EXPECTED.items():
            self.check_png(os.path.join(ASSETS, name), size)

    def test_retina_pair_matches(self):
        with Image.open(os.path.join(ASSETS, "dmg_background@2x.png")) as big, \
                Image.open(os.path.join(ASSETS, "dmg_background.png")) as small:
            down = big.convert("RGB").resize(small.size, Image.LANCZOS)
            diff = sum(abs(a - b) for a, b in zip(down.tobytes(), small.convert("RGB").tobytes()))
            self.assertLess(diff / (small.size[0] * small.size[1] * 3), 3.0, "1x and 2x art differ")

    def test_generator_has_no_personal_info(self):
        with open(GENERATOR, encoding="utf-8") as handle:
            source = handle.read()
        for pattern in PERSONAL_PATTERNS:
            self.assertIsNone(re.search(pattern, source), f"personal-looking text matches {pattern}")


if __name__ == "__main__":
    unittest.main()
