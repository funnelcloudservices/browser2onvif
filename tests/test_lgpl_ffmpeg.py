#!/usr/bin/env python3
"""LGPL ffmpeg packaging + software H.264 fallback tests (no ffmpeg, Mac or Windows needed).

Covers: libx264 (GPL builds) vs libopenh264 (LGPL builds) selection on every platform, the OpenH264 command line,
the pinned / verified ffmpeg downloads and builds (macOS build + verify scripts, windows/build_win.ps1),
the third-party notices, and the hardened GitHub Actions workflow.

    python3 tests/test_lgpl_ffmpeg.py
"""
import os, re, subprocess, sys, tempfile, types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
os.environ["HOME"] = tempfile.mkdtemp(prefix="b2o-lgpl-")
sys.path[:0] = [ROOT, os.path.join(ROOT, "windows")]

import camera, platform_compat, platform_win  # noqa: E402

results = []


def ok(cond, label):
    results.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + label, flush=True)


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as handle:
        return handle.read()


class FakeProc:
    stdin = stdout = stderr = None
    def poll(self): return None


def encoders_listing(*names):
    return "".join(f" V....D {n:<20} x\n" for n in names)


# ---------------------------------------------------------------- encoder choice
print("== software H.264 encoder: libx264 (GPL dev builds) or libopenh264 (LGPL builds)", flush=True)
ok(camera.software_encoder({"libx264", "libopenh264"}) == "libx264", "both present -> libx264 (local GPL builds keep their old behaviour)")
ok(camera.software_encoder({"libopenh264", "mjpeg"}) == "libopenh264", "LGPL build (no libx264) -> libopenh264")
ok(camera.software_encoder(set()) == "libx264", "nothing listed -> historic libx264 name (clear failure)")
real_run, real_popen, real_sys = camera.subprocess.run, camera.subprocess.Popen, camera.sys
try:
    camera.subprocess.run = lambda args, **kw: subprocess.CompletedProcess(args, 0, encoders_listing("libopenh264", "mjpeg"), "")
    camera.encoder_names.cache_clear()
    camera._HW_ENCODER_BROKEN.clear()
    ok(camera.pick_encoder("/fake/lgpl-ffmpeg") == "libopenh264", "non-VideoToolbox Mac/Linux with the LGPL ffmpeg picks libopenh264")
    camera.sys = types.SimpleNamespace(platform="darwin", stdout=real_sys.stdout, stderr=real_sys.stderr)
    ok(camera.pick_encoder("/fake/lgpl-ffmpeg") == "libopenh264", "VideoToolbox missing from the build -> libopenh264, not a missing libx264")
    camera.subprocess.run = lambda args, **kw: subprocess.CompletedProcess(args, 0, encoders_listing("h264_videotoolbox", "mjpeg"), "")
    camera.encoder_names.cache_clear()
    ok(camera.pick_encoder("/fake/mac-lgpl") == "h264_videotoolbox", "the shipped macOS LGPL ffmpeg (VideoToolbox only) picks h264_videotoolbox")
    os.environ["BROWSER2ONVIF_ENCODER"] = "libopenh264"
    camera.subprocess.run = lambda args, **kw: subprocess.CompletedProcess(args, 0, encoders_listing("h264_videotoolbox", "libopenh264"), "")
    camera.encoder_names.cache_clear()
    ok(camera.pick_encoder("/fake/forced") == "libopenh264", "BROWSER2ONVIF_ENCODER=libopenh264 is honoured")
    del os.environ["BROWSER2ONVIF_ENCODER"]

    # the ffmpeg command line for the OpenH264 encoder
    camera.sys = real_sys
    camera.subprocess.run = lambda args, **kw: subprocess.CompletedProcess(args, 0, encoders_listing("libopenh264", "mjpeg"), "")
    camera.encoder_names.cache_clear()
    started = {}
    camera.subprocess.Popen = lambda command, **kw: (started.__setitem__("cmd", command), FakeProc())[1]
    cam = camera.CameraRuntime({"id": "eeeeeeee-0000-0000-0000-000000000001", "name": "Weather Radar", "url": "https://example.com"}, lambda *a, **k: None)
    cam._start_ffmpeg("/fake/lgpl-ffmpeg")
    cmd = started["cmd"]
    ok(cmd[cmd.index("-c:v", cmd.index("pipe:0")) + 1] == "libopenh264", "webpage camera encodes with libopenh264 when it is the only H.264 encoder")
    ok("libx264" not in cmd and "-x264-params" not in cmd and "-preset" not in cmd, "no libx264-only options on the OpenH264 command line")
    ok(cmd[cmd.index("-g") + 1] == str(cam.fps) and "-pix_fmt" in cmd and cmd[-3:] == ["-f", "h264", "pipe:1"], "one IDR per second, yuv420p, raw Annex-B H.264 on stdout")
finally:
    os.environ.pop("BROWSER2ONVIF_ENCODER", None)
    camera.subprocess.run, camera.subprocess.Popen, camera.sys = real_run, real_popen, real_sys
    camera.encoder_names.cache_clear()

args = platform_compat.openh264_args(10)
ok(args[:2] == ["-c:v", "libopenh264"] and "cavlc" in args and "bitrate" in args and args[args.index("-b:v") + 1] == "2500k", "openh264_args: CAVLC, bitrate mode, 2500k like the other encoders")
ok(platform_win.encoder_args("libopenh264", 10) == args, "Windows uses the same OpenH264 arguments")
allhw = frozenset({"h264_nvenc", "h264_qsv", "h264_amf", "libopenh264"})
ok(platform_win.pick_encoder("ff", allhw, prober=lambda b, e: False) == "libopenh264", "Windows: no working GPU encoder -> libopenh264 (no libx264 in the LGPL build)")
ok(platform_win.pick_encoder("ff", allhw, prober=lambda b, e: e == "h264_qsv") == "h264_qsv", "Windows: GPU encoders still come first")
ok(platform_win.pick_encoder("ff", allhw | {"libx264"}, prober=lambda b, e: False) == "libx264", "Windows: a local GPL build still prefers libx264")
ok(platform_win.pick_encoder("ff", allhw, forced="libopenh264", prober=lambda b, e: True) == "libopenh264", "Windows: forced libopenh264 is honoured")

# ---------------------------------------------------------------- macOS ffmpeg build + verification scripts
print("== macOS: build_ffmpeg_lgpl.sh / verify_ffmpeg_lgpl_macos.sh / build_app.sh", flush=True)
build = read("scripts", "build_ffmpeg_lgpl.sh")
ok(re.search(r'^FFMPEG_SHA256="[0-9a-f]{64}"', build, re.M) and "ffmpeg.org/releases/ffmpeg-" in build and "SHA-256 mismatch" in build, "ffmpeg source tarball is pinned to a SHA-256 and checked before building")
ok(all(f in build for f in ("--disable-gpl", "--disable-nonfree", "--disable-version3", "--disable-autodetect", "--disable-shared", "--enable-static", "--disable-everything")), "configure: LGPL v2.1+, static, no autodetected libraries")
ok(not re.search(r"--enable-(gpl|nonfree|version3|libx26\d|libfdk|libopenh264)", build.split("FFMPEG_EXTRA_CONFIGURE")[0]) and "--enable-videotoolbox" in build and "h264_videotoolbox" in build, "no GPL / nonfree / external-library switches; VideoToolbox enabled")
ok("-mmacosx-version-min" in build and "MACOSX_DEPLOYMENT_TARGET" in build and "--arch=arm64" in build, "arm64 build for the app's minimum macOS")
for needed in ("image2pipe", "mjpeg", "scale", "pad", "h264", "lavfi", "pipe"):
    ok(needed in build, f"the minimal build keeps what camera.py needs: {needed}")
verify = read("scripts", "verify_ffmpeg_lgpl_macos.sh")
ok("otool -L" in verify and "/usr/lib/*|/System/Library/*" in verify and "LC_RPATH" in verify, "verify script runs otool -L and allows system libraries only (no /opt/homebrew, /usr/local, @rpath)")
ok(all(f in verify for f in ("--enable-gpl", "--enable-nonfree", "--enable-version3", "Lesser General Public", "h264_videotoolbox", "--enable-videotoolbox")), "verify script rejects GPL / nonfree and requires LGPL + VideoToolbox")
app = read("build_app.sh")
ok("verify_ffmpeg_lgpl_macos.sh" in app and "B2O_ALLOW_UNVERIFIED_FFMPEG" in app and "licenses" in app and "THIRD_PARTY_NOTICES.md" in app, "build_app.sh verifies the bundled ffmpeg and ships the license files")
if sys.platform != "win32":
    ok(os.access(os.path.join(ROOT, "scripts", "build_ffmpeg_lgpl.sh"), os.X_OK) and os.access(os.path.join(ROOT, "scripts", "verify_ffmpeg_lgpl_macos.sh"), os.X_OK), "both scripts are executable")
    for script in ("scripts/build_ffmpeg_lgpl.sh", "scripts/verify_ffmpeg_lgpl_macos.sh", "build_app.sh"):
        ok(subprocess.run(["bash", "-n", os.path.join(ROOT, script)], capture_output=True).returncode == 0, f"bash -n {script}")

# ---------------------------------------------------------------- Windows build script
print("== Windows: pinned LGPL ffmpeg in build_win.ps1", flush=True)
ps = read("windows", "build_win.ps1")
url = re.search(r'\$FfmpegUrl = "([^"]+)"', ps).group(1)
sha = re.search(r'\$FfmpegSha256 = "([0-9a-f]{64})"', ps)
ok("win64-lgpl" in url and "/latest/" not in url and "autobuild-" in url and "-gpl" not in url.replace("-lgpl", ""), "download is a dated LGPL release asset, not 'latest' and not GPL")
ok(bool(sha) and "Get-FileHash" in ps and "SHA-256 mismatch" in ps, "the zip's SHA-256 is pinned and verified before extracting")
ok("--enable-gpl|--enable-nonfree" in ps and "libopenh264" in ps and "h264_nvenc" in ps and "h264_qsv" in ps and "h264_amf" in ps, "build script rejects GPL builds and checks NVENC / QSV / AMF / OpenH264")
ok("THIRD_PARTY_NOTICES.md" in ps and "FFMPEG-LICENSE.txt" in ps, "licenses are bundled into the installer")

# ---------------------------------------------------------------- notices
print("== third-party notices", flush=True)
notices = read("THIRD_PARTY_NOTICES.md")
ok(all(w in notices for w in ("FFmpeg", "LGPL", "pywebview", "BSD-3-Clause", "pystray", "LGPL-3.0", "Pillow", "PyInstaller", "OpenH264")), "THIRD_PARTY_NOTICES.md covers FFmpeg, pywebview, pystray, Pillow, PyInstaller, OpenH264")
ok(re.search(r"[0-9a-f]{64}", notices).group(0) in build, "notices quote the same ffmpeg source SHA-256 as the build script")
ok("THIRD_PARTY_NOTICES.md" in read("README.md") and "THIRD_PARTY_NOTICES.md" in read("LICENSE"), "README and LICENSE point to the notices")

# ---------------------------------------------------------------- workflow
print("== GitHub Actions workflow hardening", flush=True)
try:
    import yaml
except ImportError:   # pragma: no cover
    yaml = None
workflow = read(".github", "workflows", "build-release.yml")
if yaml:
    doc = yaml.safe_load(workflow)
    ok(doc["permissions"] == {"contents": "read"}, "workflow default is contents: read")
    writers = [name for name, job in doc["jobs"].items() if (job.get("permissions") or {}).get("contents") == "write"]
    ok(writers == ["release", "release-windows"], f"only the release jobs may write contents ({writers})")
    leaks = [(name, step.get("name")) for name, job in doc["jobs"].items() for step in job["steps"] if "${{" in str(step.get("run", ""))]
    ok(not leaks, f"no expression interpolation inside run: blocks ({leaks})")
    ok(doc["jobs"]["build-macos"]["runs-on"] == "macos-latest", "macOS job runs on the arm64 macos-latest image")
    steps = " ".join(str(s.get("run", "")) + str(s.get("uses", "")) for s in doc["jobs"]["build-macos"]["steps"])
    ok("brew install ffmpeg" not in steps and "build_ffmpeg_lgpl.sh" in steps and "verify_ffmpeg_lgpl_macos.sh" in steps and "actions/cache" in steps and "hdiutil attach" in steps, "macOS job builds (cached) and verifies the LGPL ffmpeg, then re-checks the ffmpeg inside the .dmg")
    wsteps = " ".join(str(s.get("run", "")) for s in doc["jobs"]["build-windows"]["steps"])
    ok("--enable-gpl" in wsteps and "libopenh264" in wsteps, "Windows job re-checks the bundled ffmpeg.exe")
    ok("test_lgpl_ffmpeg.py" in str(doc["jobs"]["test"]["steps"]), "this suite runs in CI")
else:
    ok(True, "pyyaml missing: workflow checks skipped")

passed = sum(results)
print(f"{passed}/{len(results)} passed")
sys.exit(0 if passed == len(results) else 1)
