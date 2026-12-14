#!/bin/bash
# Build Browser2ONVIF.app (native AppKit + WKWebView shell around the Python engine)
# and install it to /Applications (falls back to ~/Applications if /Applications is not writable).
#   ./build_app.sh                build + install
#   ./build_app.sh --no-install   build only (leaves ./Browser2ONVIF.app)
#   DEST=/path/Browser2ONVIF.app ./build_app.sh   custom install location
#   ./build_app.sh --channel beta            test build that expires in 60 days
#   ./build_app.sh --channel alpha           test build that expires in 30 days
#   ./build_app.sh --channel beta --expires-days 14   custom lifetime (0 = never expires)
#   ./build_app.sh --version 2.0.0-alpha.4   full version (B2OVersion); CFBundleShortVersionString stays 2.0.0
# The default channel is "release", which never expires (so your own copy keeps running).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
STAGE="$ROOT/Browser2ONVIF.app"
BUNDLE_ID="com.browser2onvif.app"
VERSION="2.0.0"            # default when neither --version nor B2O_VERSION is given
FULL_VERSION="${B2O_VERSION:-}"
INSTALL=1
CHANNEL="release"
EXPIRES_DAYS=""

die() { echo "build_app.sh: $*" >&2; exit 1; }

usage() {
  cat <<'USAGE'
Usage: ./build_app.sh [options]

  --no-install               Build ./Browser2ONVIF.app only; do not install it.
  --channel <release|beta|alpha>
                             Build channel (default: release). Beta and alpha builds expire so old
                             test builds do not linger; release builds never expire.
  --expires-days <N>         Days until the build expires (default: 60 for beta, 30 for alpha,
                             none for release). 0 means never expires. On its own (release channel)
                             it makes a release-channel build that expires after N days.
  --version <ver>            Full version, e.g. 2.0.0-alpha.4 (a leading v is dropped). Stamped into
                             Info.plist as B2OVersion; CFBundleShortVersionString / CFBundleVersion get
                             the numeric part (2.0.0) because macOS requires it. Env: B2O_VERSION.
  -h, --help                 Show this help and exit.

Env: DEST=/path/Browser2ONVIF.app overrides the install location.
USAGE
}

need_value() { [[ $# -ge 2 && -n "$2" && "$2" != --* ]] || die "$1 needs a value (see --help)"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --no-install) INSTALL=0; shift ;;
    --channel) need_value "$@"; CHANNEL="$2"; shift 2 ;;
    --channel=*) CHANNEL="${1#*=}"; shift ;;
    --expires-days) need_value "$@"; EXPIRES_DAYS="$2"; shift 2 ;;
    --expires-days=*) EXPIRES_DAYS="${1#*=}"; [[ -n "$EXPIRES_DAYS" ]] || die "--expires-days needs a value (see --help)"; shift ;;
    --version) need_value "$@"; FULL_VERSION="$2"; shift 2 ;;
    --version=*) FULL_VERSION="${1#*=}"; [[ -n "$FULL_VERSION" ]] || die "--version needs a value (see --help)"; shift ;;
    *) die "unknown option: $1 (see --help)" ;;
  esac
done

# BEGIN build-channel (same logic as build_dmg.sh; tests/test_build_expiry.py runs this block)
case "$CHANNEL" in release|beta|alpha) ;; *) die "--channel must be release, beta or alpha (got: $CHANNEL)" ;; esac
if [[ -n "$EXPIRES_DAYS" ]]; then
  [[ "$EXPIRES_DAYS" =~ ^[0-9]+$ && ${#EXPIRES_DAYS} -le 4 ]] || die "--expires-days must be a whole number of days, 0 to 3650 (got: $EXPIRES_DAYS)"
  EXPIRES_DAYS=$((10#$EXPIRES_DAYS))
  (( EXPIRES_DAYS <= 3650 )) || die "--expires-days must be 3650 or less (got: $EXPIRES_DAYS)"
else
  case "$CHANNEL" in beta) EXPIRES_DAYS=60 ;; alpha) EXPIRES_DAYS=30 ;; *) EXPIRES_DAYS=0 ;; esac
fi
BUILD_EPOCH="${SOURCE_DATE_EPOCH:-$(date +%s)}"
[[ "$BUILD_EPOCH" =~ ^[0-9]+$ ]] || die "SOURCE_DATE_EPOCH must be a number of seconds"
iso_utc() {   # epoch seconds -> YYYY-MM-DDTHH:MM:SSZ (GNU date or BSD/macOS date)
  if date -u -d @0 >/dev/null 2>&1; then date -u -d "@$1" +%Y-%m-%dT%H:%M:%SZ; else date -u -r "$1" +%Y-%m-%dT%H:%M:%SZ; fi
}
BUILD_DATE="$(iso_utc "$BUILD_EPOCH")"
EXPIRES_AT=""
if (( EXPIRES_DAYS > 0 )); then EXPIRES_AT="$(iso_utc $(( BUILD_EPOCH + EXPIRES_DAYS * 86400 )))"; fi
# END build-channel

# BEGIN version-stamp (tests/test_build_expiry.py runs this block)
# macOS requires a numeric CFBundleShortVersionString, so the full semver (pre-release tag included)
# goes into the custom B2OVersion key, which updater.py reads first.
FULL_VERSION="${FULL_VERSION:-$VERSION}"
FULL_VERSION="${FULL_VERSION#[vV]}"
[[ "$FULL_VERSION" =~ ^([0-9]+)(\.([0-9]+))?(\.([0-9]+))?(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?$ ]] || die "--version is not a version number like 2.0.0 or 2.0.0-alpha.4 (got: $FULL_VERSION)"
NUMERIC_VERSION="${BASH_REMATCH[1]}.${BASH_REMATCH[3]:-0}.${BASH_REMATCH[5]:-0}"
# END version-stamp

# The Python files that ship inside the app (explicit on purpose: nothing else is copied in).
PY_FILES=(app_core.py browser2onvif.py camera.py cdp.py discovery.py netutil.py onvif_server.py rtsp_server.py ui_server.py unifi.py nvr_integrations.py onvif_credentials.py updater.py build_expiry.py platform_compat.py platform_win.py diagnostics.py overlays.py ui_state.py window_state.py camera_windows.py process_guard.py auto_refresh.py audio.py alias_watchdog.py alerts.py crop.py page_actions.py config_backup.py)

# Refuse to delete anything that is not an app bundle named Browser2ONVIF.app.
safe_app_path() {
  local path="$1"
  [[ -n "$path" && "$path" == /* && "$(basename "$path")" == "Browser2ONVIF.app" ]] || return 1
  [[ "$path" != "/" && "$path" != "$HOME" && "$path" != "$HOME/" ]] || return 1
}
safe_app_path "$STAGE" || die "refusing to use $STAGE as a build folder"

[[ "$(uname -s)" == "Darwin" ]] || die "this script builds a macOS app; run it on the Mac."
[[ -x "$ROOT/vendor/ffmpeg" ]] || die "missing $ROOT/vendor/ffmpeg (build the LGPL one with ./scripts/build_ffmpeg_lgpl.sh)"
[[ -f "$ROOT/macos_shell/main.m" ]] || die "missing macos_shell/main.m"
[[ -f "$ROOT/macos_shell/screen_capture.m" ]] || die "missing macos_shell/screen_capture.m"
[[ -f "$ROOT/ui_server.py" && -d "$ROOT/ui" ]] || die "missing ui_server.py or ui/"
[[ -f "$ROOT/ui/icon.png" ]] || echo "    (warning: ui/icon.png missing; the sidebar icon will be blank)"
command -v clang >/dev/null || die "clang not found. Install the Xcode Command Line Tools: xcode-select --install"

if [[ -n "$EXPIRES_AT" ]]; then
  echo "==> Build channel: $CHANNEL (expires $EXPIRES_AT, $EXPIRES_DAYS days)"
else
  echo "==> Build channel: $CHANNEL (never expires)"
fi
echo "==> Version: $FULL_VERSION (CFBundleShortVersionString $NUMERIC_VERSION)"

echo "==> Checking Python sources"
PY="/opt/homebrew/opt/python@3.13/Frameworks/Python.framework/Versions/3.13/Resources/Python.app/Contents/MacOS/Python"
[[ -x "$PY" ]] || PY="$(command -v python3)"
for file in "${PY_FILES[@]}"; do
  [[ -f "$ROOT/$file" ]] || die "missing $file"
done
# Syntax check without writing __pycache__ into the source tree.
"$PY" - "${PY_FILES[@]/#/$ROOT/}" <<'PYCHECK'
import sys
for path in sys.argv[1:]:
    with open(path, "rb") as handle:
        compile(handle.read(), path, "exec")
PYCHECK

echo "==> Staging bundle"
rm -rf "$STAGE"
mkdir -p "$STAGE/Contents/MacOS" "$STAGE/Contents/Resources/ui"

echo "==> Compiling native shell (Objective-C)"
clang -fobjc-arc -O2 -mmacosx-version-min=12.0 -arch arm64 \
  -Wall -Wno-unused-parameter \
  -framework Cocoa -framework WebKit \
  "$ROOT/macos_shell/main.m" \
  -o "$STAGE/Contents/MacOS/Browser2ONVIF"

echo "==> Compiling screen capture helper (Objective-C, ScreenCaptureKit, macOS 12.3+)"
clang -fobjc-arc -O2 -mmacosx-version-min=12.3 -arch arm64 \
  -Wall -Wno-unused-parameter \
  -framework ScreenCaptureKit -framework CoreGraphics -framework CoreMedia -framework CoreVideo \
  -framework ImageIO -framework Foundation -framework AppKit \
  "$ROOT/macos_shell/screen_capture.m" \
  -o "$STAGE/Contents/Resources/b2o-screencap"
chmod +x "$STAGE/Contents/Resources/b2o-screencap"

for file in "${PY_FILES[@]}"; do
  cp "$ROOT/$file" "$STAGE/Contents/Resources/$file"
done
cp -R "$ROOT"/ui/. "$STAGE/Contents/Resources/ui/"

# BEGIN pillow-bundle
# Camera overlays (overlays.py) draw with Pillow. The engine runs on whichever Python main.m finds first: Homebrew
# Python 3.13, or Apple's /usr/bin/python3 (Command Line Tools Python 3.9 - still 3.9.6 on macOS 26/27). Pillow's
# compiled modules are CPython-minor-version specific (_imaging.cpython-39-darwin.so, -313-, ...), so a single cp313
# wheel fails on 3.9 with "cannot import name '_imaging'". Pillow 11.3.0 is the last release with arm64 wheels for
# every CPython from 3.9 to 3.14; its wheels are byte-identical apart from the per-ABI .so files, so all of them are
# merged into ONE Contents/Resources/pylib (shared PIL/*.py and PIL/.dylibs, ~1 MB of extra .so per Python version).
# B2O_PILLOW_WHEELS="a.whl b.whl" uses local wheels; B2O_SKIP_PILLOW=1 skips it (overlays are then unavailable).
PILLOW_VERSION="${B2O_PILLOW_VERSION:-11.3.0}"
PILLOW_PYTHONS="${B2O_PILLOW_PYTHONS:-3.9 3.10 3.11 3.12 3.13 3.14}"
PYLIB="$STAGE/Contents/Resources/pylib"
if [[ "${B2O_SKIP_PILLOW:-0}" == "1" ]]; then
  echo "    (B2O_SKIP_PILLOW=1: Pillow not bundled; camera overlays will be unavailable in this build)"
else
  echo "==> Bundling Pillow $PILLOW_VERSION for camera overlays (CPython $PILLOW_PYTHONS, arm64)"
  WHEEL_DIR="$(mktemp -d)"
  if [[ -n "${B2O_PILLOW_WHEELS:-${B2O_PILLOW_WHEEL:-}}" ]]; then
    for w in ${B2O_PILLOW_WHEELS:-${B2O_PILLOW_WHEEL:-}}; do [[ -f "$w" ]] && cp "$w" "$WHEEL_DIR/"; done
  else
    for pyver in $PILLOW_PYTHONS; do
      abi="cp${pyver/./}"
      "$PY" -m pip download --quiet --disable-pip-version-check --no-deps --only-binary=:all:         --platform macosx_11_0_arm64 --python-version "$pyver" --implementation cp --abi "$abi"         -d "$WHEEL_DIR" "pillow==$PILLOW_VERSION" || echo "    (warning: could not download Pillow for Python $pyver)"
    done
  fi
  if ls "$WHEEL_DIR"/[Pp]illow-*.whl >/dev/null 2>&1; then
    mkdir -p "$PYLIB"
    "$PY" - "$PYLIB" "$WHEEL_DIR"/[Pp]illow-*.whl <<'PYUNZIP'
import hashlib, sys, zipfile
dest, wheels = sys.argv[1], sorted(sys.argv[2:])
seen = {}
for path in wheels:
    with zipfile.ZipFile(path) as wheel:
        for member in wheel.namelist():
            if member.startswith("/") or ".." in member.split("/"):
                raise SystemExit("unsafe path in wheel: " + member)
            data = wheel.read(member)
            digest = hashlib.sha256(data).hexdigest()
            if member in seen:
                # Only wheel metadata may differ between ABIs; shared code and .dylibs must be identical.
                if seen[member] != digest and ".dist-info/" not in member:
                    raise SystemExit("Pillow wheels disagree on " + member + "; use one Pillow version")
                continue
            seen[member] = digest
            wheel.extract(member, dest)
print("    merged %d wheel(s), %d files" % (len(wheels), len(seen)))
PYUNZIP
    abis="$(ls "$PYLIB"/PIL/_imaging.cpython-*-darwin.so 2>/dev/null | sed -E 's/.*cpython-([0-9]+)-darwin.so/\1/' | sort -n | tr '\n' ' ')"
    echo "    bundled Pillow $PILLOW_VERSION for CPython ABIs: $abis"
    [[ " $abis" == *" 39 "* ]] || echo "    (warning: no CPython 3.9 Pillow; overlays will not work with /usr/bin/python3)"
  else
    echo "    (warning: Pillow is not bundled; camera overlays will be unavailable in this build)"
  fi
  rm -rf "$WHEEL_DIR"
fi
# END pillow-bundle   # index.html, styles.css, app.js, icon.png
cp "$ROOT/vendor/ffmpeg" "$STAGE/Contents/Resources/ffmpeg"
chmod +x "$STAGE/Contents/Resources/ffmpeg"
# The app must run on a Mac without Homebrew and ship under the LGPL: refuse a GPL or dynamically linked ffmpeg.
# Get a compliant one with ./scripts/build_ffmpeg_lgpl.sh (or set B2O_ALLOW_UNVERIFIED_FFMPEG=1 for a private local build).
if [[ "${B2O_ALLOW_UNVERIFIED_FFMPEG:-0}" == "1" ]]; then
  echo "    (warning: B2O_ALLOW_UNVERIFIED_FFMPEG=1, so ffmpeg is not checked for LGPL / self-containment; do not distribute this build)"
else
  echo "==> Verifying the bundled ffmpeg (LGPL, self-contained, VideoToolbox)"
  "$ROOT/scripts/verify_ffmpeg_lgpl_macos.sh" "$STAGE/Contents/Resources/ffmpeg" \
    || die "the bundled ffmpeg is not a self-contained LGPL build; run ./scripts/build_ffmpeg_lgpl.sh"
fi
mkdir -p "$STAGE/Contents/Resources/licenses"
for notice in THIRD_PARTY_NOTICES.md LICENSE; do
  [[ -f "$ROOT/$notice" ]] && cp "$ROOT/$notice" "$STAGE/Contents/Resources/licenses/$notice"
done
[[ -f "$ROOT/vendor/FFMPEG-COPYING.LGPLv2.1" ]] && cp "$ROOT/vendor/FFMPEG-COPYING.LGPLv2.1" "$STAGE/Contents/Resources/licenses/FFMPEG-COPYING.LGPLv2.1"

echo "==> App icon"
ICON_KEY=""
SRC_PNG=""
for candidate in "$ROOT/assets/AppIcon-1024.png" "$ROOT/assets/AppIcon.png"; do
  if [[ -f "$candidate" ]]; then SRC_PNG="$candidate"; break; fi
done
if [[ ! -f "$ROOT/assets/AppIcon.icns" && -d "$ROOT/assets/AppIcon.iconset" ]]; then
  # A ready-made iconset wins; iconutil is built into macOS.
  iconutil -c icns "$ROOT/assets/AppIcon.iconset" -o "$ROOT/assets/AppIcon.icns"
elif [[ ! -f "$ROOT/assets/AppIcon.icns" && -n "$SRC_PNG" ]]; then
  # Build the .icns from a 1024x1024 PNG with the built-in sips + iconutil.
  ICONSET="$(mktemp -d)/AppIcon.iconset"
  mkdir -p "$ICONSET"
  for size in 16 32 128 256 512; do
    double=$((size * 2))
    sips -z "$size" "$size" "$SRC_PNG" --out "$ICONSET/icon_$size"x"$size.png" >/dev/null
    sips -z "$double" "$double" "$SRC_PNG" --out "$ICONSET/icon_$size"x"$size@2x.png" >/dev/null
  done
  iconutil -c icns "$ICONSET" -o "$ROOT/assets/AppIcon.icns"
fi
if [[ -f "$ROOT/assets/AppIcon.icns" ]]; then
  cp "$ROOT/assets/AppIcon.icns" "$STAGE/Contents/Resources/AppIcon.icns"
  ICON_KEY="  <key>CFBundleIconFile</key>
  <string>AppIcon</string>"
else
  echo "    (no assets/AppIcon.icns, AppIcon.iconset, or AppIcon.png yet; building without a custom icon)"
fi

EXPIRES_KEY=""
if [[ -n "$EXPIRES_AT" ]]; then
  EXPIRES_KEY="  <key>B2OExpiresAt</key>
  <string>$EXPIRES_AT</string>"
fi

cat > "$STAGE/Contents/Info.plist" << EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key>
  <string>Browser2ONVIF</string>
  <key>CFBundleDisplayName</key>
  <string>Browser2ONVIF</string>
  <key>CFBundleIdentifier</key>
  <string>$BUNDLE_ID</string>
  <key>CFBundleVersion</key>
  <string>$NUMERIC_VERSION</string>
  <key>CFBundleShortVersionString</key>
  <string>$NUMERIC_VERSION</string>
  <key>B2OVersion</key>
  <string>$FULL_VERSION</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleExecutable</key>
  <string>Browser2ONVIF</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>B2OBuildChannel</key>
  <string>$CHANNEL</string>
  <key>B2OBuildDate</key>
  <string>$BUILD_DATE</string>
$EXPIRES_KEY
$ICON_KEY
  <key>LSMinimumSystemVersion</key>
  <string>12.0</string>
  <key>LSApplicationCategoryType</key>
  <string>public.app-category.utilities</string>
  <key>LSArchitecturePriority</key>
  <array>
    <string>arm64</string>
  </array>
  <key>NSScreenCaptureUsageDescription</key>
  <string>Browser2ONVIF records the screen only for the App Window and Display cameras you add, to publish them as ONVIF cameras on your local network. Webpage cameras do not use Screen Recording, and nothing is sent anywhere else.</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>NSAppTransportSecurity</key>
  <dict>
    <key>NSAllowsLocalNetworking</key>
    <true/>
  </dict>
</dict>
</plist>
EOF
plutil -lint "$STAGE/Contents/Info.plist" >/dev/null

# Code signing.
#  * B2O_SIGN_IDENTITY set (a SHA-1 or name of a code-signing identity; CI passes the Funnel Cloud Services
#    self-signed certificate): sign every Mach-O inside-out with the hardened runtime, then the bundle, and pin the
#    designated requirement to the certificate's leaf. Every build then has the SAME designated requirement, so macOS
#    TCC (Screen Recording, ...) keeps its grants across updates. Any failure is fatal.
#    B2O_SIGN_KEYCHAIN optionally names the keychain that holds the identity.
#  * Otherwise: ad-hoc sign so macOS keeps one identity for firewall / local-network prompts (a new cdhash every build).
xattr -cr "$STAGE" || true
SIGN_IDENTITY="${B2O_SIGN_IDENTITY:-}"
if [[ -n "$SIGN_IDENTITY" ]]; then
  KEYCHAIN_ARGS=()
  if [[ -n "${B2O_SIGN_KEYCHAIN:-}" ]]; then KEYCHAIN_ARGS=(--keychain "$B2O_SIGN_KEYCHAIN"); fi
  sign_one() {   # <path> [extra codesign args...]; hardened runtime, no timestamp server (self-signed)
    local target="$1"; shift
    codesign --force --options runtime --timestamp=none -s "$SIGN_IDENTITY" ${KEYCHAIN_ARGS[@]+"${KEYCHAIN_ARGS[@]}"} "$@" "$target" \
      || die "codesign failed for $target"
  }
  echo "==> Signing with identity $SIGN_IDENTITY (hardened runtime)"
  # Nested code first: the helper, ffmpeg, every Mach-O in pylib (codesign --deep does not descend into Contents/Resources) and Frameworks.
  sign_one "$STAGE/Contents/Resources/b2o-screencap" --identifier "$BUNDLE_ID.screencap"
  sign_one "$STAGE/Contents/Resources/ffmpeg"
  if [[ -d "$STAGE/Contents/Resources/pylib" ]]; then
    while IFS= read -r -d '' nested; do sign_one "$nested"; done \
      < <(find "$STAGE/Contents/Resources/pylib" -type f \( -name '*.so' -o -name '*.dylib' \) -print0)
  fi
  if [[ -d "$STAGE/Contents/Frameworks" ]]; then
    while IFS= read -r -d '' nested; do
      if file "$nested" | grep -q "Mach-O"; then sign_one "$nested"; fi
    done < <(find "$STAGE/Contents/Frameworks" -type f -print0)
  fi
  # Stable designated requirement: this bundle id signed by this exact certificate (leaf SHA-1).
  if [[ "$SIGN_IDENTITY" =~ ^[0-9A-Fa-f]{40}$ ]]; then
    LEAF_SHA1="$(printf '%s' "$SIGN_IDENTITY" | tr 'a-f' 'A-F')"
    sign_one "$STAGE" --deep -r="designated => identifier \"$BUNDLE_ID\" and certificate leaf = H\"$LEAF_SHA1\""
  else
    sign_one "$STAGE" --deep   # codesign's default requirement for a non-Apple certificate already pins the leaf
  fi
  codesign --verify --deep --strict --verbose=2 "$STAGE" || die "codesign verification failed"
  echo "==> Designated requirement:"
  codesign -dr - "$STAGE" 2>&1 | sed 's/^/    /'
  codesign -dvv "$STAGE" 2>&1 | grep -E '^(Identifier|Authority|Signature|Format|CodeDirectory|TeamIdentifier|Runtime)' | sed 's/^/    /' || true
else
  # Sign the helper first so the bundle signature covers a signed nested binary.
  codesign --force --sign - --identifier "$BUNDLE_ID.screencap" "$STAGE/Contents/Resources/b2o-screencap" >/dev/null 2>&1 \
    || echo "    (ad-hoc codesign of b2o-screencap skipped)"
  # Ad-hoc sign every Mach-O in pylib (Pillow .so + PIL/.dylibs) first: arm64 macOS refuses to load unsigned code,
  # and codesign --deep does not descend into Contents/Resources.
  if [[ -d "$STAGE/Contents/Resources/pylib" ]]; then
    find "$STAGE/Contents/Resources/pylib" -type f \( -name '*.so' -o -name '*.dylib' \) -print0     | xargs -0 -n 50 codesign --force --sign - >/dev/null 2>&1 || echo "    (ad-hoc codesign of pylib skipped)"
  fi
  codesign --force --deep --sign - "$STAGE" >/dev/null 2>&1 || echo "    (ad-hoc codesign skipped)"
fi
defaults write "$BUNDLE_ID" ApplePersistenceIgnoreState -bool YES >/dev/null 2>&1 || true

if [[ $INSTALL -eq 0 ]]; then
  echo "Built $STAGE"
  exit 0
fi

DEST="$(printenv DEST || echo /Applications/Browser2ONVIF.app)"
safe_app_path "$DEST" || die "DEST must be an absolute path ending in /Browser2ONVIF.app (got: $DEST)"
if [[ ! -w "$(dirname "$DEST")" ]] || { [[ -e "$DEST" ]] && [[ ! -w "$DEST" ]]; }; then
  echo "    $(dirname "$DEST") is not writable; installing to ~/Applications instead."
  echo "    (To install system-wide: sudo cp -R \"$STAGE\" /Applications/)"
  DEST="$HOME/Applications/Browser2ONVIF.app"
fi

if pgrep -f "$DEST/Contents/MacOS/Browser2ONVIF" >/dev/null 2>&1; then
  echo "==> Quitting the running copy"
  # Quit by path so a copy installed under an older bundle identifier is stopped too.
  osascript -e "tell application \"$DEST\" to quit" >/dev/null 2>&1 \
    || osascript -e "tell application id \"$BUNDLE_ID\" to quit" >/dev/null 2>&1 || true
  for _ in $(seq 1 20); do pgrep -f "$DEST/Contents/MacOS/Browser2ONVIF" >/dev/null 2>&1 || break; sleep 0.5; done
fi

mkdir -p "$(dirname "$DEST")"
safe_app_path "$DEST" || die "refusing to delete $DEST"
rm -rf "$DEST"
cp -R "$STAGE" "$DEST"
xattr -cr "$DEST" || true
echo "Installed $DEST"
