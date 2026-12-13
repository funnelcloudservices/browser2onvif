#!/bin/bash
# Build a drag-to-install .dmg for Browser2ONVIF.app with built-in macOS tools only
# (hdiutil, osascript, ditto, codesign, xcrun notarytool/stapler, shasum). No Homebrew needed.
# Run ./build_dmg.sh --help for the options.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
APP_NAME="Browser2ONVIF"
VOL_NAME="$APP_NAME"
WINDOW_W=660
WINDOW_H=400
ICON_SIZE=110
APP_POS="175, 215"
APPS_POS="485, 215"

APP_PATH=""
SKIP_APP_BUILD=0
VERSION=""
OUT_DIR="$ROOT/dist"
SIGN_IDENTITY="${CODESIGN_IDENTITY:-}"
NOTARY_PROFILE="${NOTARY_PROFILE:-}"
NOTARIZE=0
[[ -n "$NOTARY_PROFILE" ]] && NOTARIZE=1
ENTITLEMENTS=""
FINDER_LAYOUT=1
CHANNEL="release"
CHANNEL_SET=0
EXPIRES_DAYS=""

usage() {
  cat <<'USAGE'
Usage: ./build_dmg.sh [options]

Packages Browser2ONVIF.app into a compressed, drag-to-install disk image:
  dist/Browser2ONVIF-<version>-macOS.dmg  and  dist/Browser2ONVIF-<version>-macOS.dmg.sha256
Beta and alpha builds are named dist/Browser2ONVIF-<version>-beta-macOS.dmg (or -alpha-).

Options:
  --app <path>             Package this existing Browser2ONVIF.app (implies --skip-app-build).
                           Default: build a fresh one with ./build_app.sh --no-install.
  --skip-app-build         Do not run build_app.sh; package the first existing app found in
                           ./Browser2ONVIF.app, dist/Browser2ONVIF.app, /Applications, ~/Applications.
  --version <ver>          Version used in the file name. Default: CFBundleShortVersionString
                           from the app's Info.plist, falling back to 1.0.0.
  --out <dir>              Output folder (default: dist/).
  --sign <identity>        Developer ID Application identity for codesign (hardened runtime +
                           secure timestamp) of the app and the .dmg. Env: CODESIGN_IDENTITY.
  --entitlements <plist>   Optional entitlements file used when signing the app.
  --notarize [profile]     Submit the signed .dmg to Apple notarization and staple the ticket.
                           Uses a notarytool keychain profile: the argument, or env NOTARY_PROFILE
                           (setting NOTARY_PROFILE alone also turns notarization on).
                           Create one once with: xcrun notarytool store-credentials <profile>
  --channel <release|beta|alpha>
                           Build channel (default: release, which never expires). Beta builds expire
                           after 60 days and alpha builds after 30; the app then refuses to start
                           cameras until it is updated. Forwarded to build_app.sh; with --app or
                           --skip-app-build the staged copy of the app is stamped instead.
  --expires-days <N>       Override the lifetime in days (0 = never expires). With the default release
                           channel this makes an expiring release-channel build.
  --no-finder-layout       Skip the Finder (AppleScript) window layout, for SSH / CI sessions.
  -h, --help               Show this help and exit.

Examples:
  ./build_dmg.sh                                   # build the app, then the .dmg
  ./build_dmg.sh --channel beta                    # test build that expires in 60 days
  ./build_dmg.sh --channel alpha                   # test build that expires in 30 days
  ./build_dmg.sh --channel beta --expires-days 14  # custom lifetime
  ./build_dmg.sh --skip-app-build                  # package the app that is already built
  ./build_dmg.sh --app /Applications/Browser2ONVIF.app --no-finder-layout
  CODESIGN_IDENTITY="Developer ID Application: <Name> (<TEAMID>)" NOTARY_PROFILE=<profile> ./build_dmg.sh
USAGE
}

die() { echo "build_dmg.sh: error: $*" >&2; exit 1; }
warn() { echo "build_dmg.sh: warning: $*" >&2; }
step() { echo "==> $*"; }

need_value() { [[ $# -ge 2 && -n "$2" && "$2" != --* ]] || die "$1 needs a value (see --help)"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --app) need_value "$@"; APP_PATH="$2"; SKIP_APP_BUILD=1; shift 2 ;;
    --app=*) APP_PATH="${1#*=}"; SKIP_APP_BUILD=1; shift ;;
    --skip-app-build) SKIP_APP_BUILD=1; shift ;;
    --version) need_value "$@"; VERSION="$2"; shift 2 ;;
    --version=*) VERSION="${1#*=}"; shift ;;
    --out) need_value "$@"; OUT_DIR="$2"; shift 2 ;;
    --out=*) OUT_DIR="${1#*=}"; shift ;;
    --sign) need_value "$@"; SIGN_IDENTITY="$2"; shift 2 ;;
    --sign=*) SIGN_IDENTITY="${1#*=}"; shift ;;
    --entitlements) need_value "$@"; ENTITLEMENTS="$2"; shift 2 ;;
    --notarize)
      NOTARIZE=1
      if [[ $# -ge 2 && -n "$2" && "$2" != -* ]]; then NOTARY_PROFILE="$2"; shift; fi
      shift ;;
    --notarize=*) NOTARIZE=1; NOTARY_PROFILE="${1#*=}"; shift ;;
    --channel) need_value "$@"; CHANNEL="$2"; CHANNEL_SET=1; shift 2 ;;
    --channel=*) CHANNEL="${1#*=}"; CHANNEL_SET=1; shift ;;
    --expires-days) need_value "$@"; EXPIRES_DAYS="$2"; shift 2 ;;
    --expires-days=*) EXPIRES_DAYS="${1#*=}"; [[ -n "$EXPIRES_DAYS" ]] || die "--expires-days needs a value (see --help)"; shift ;;
    --no-finder-layout) FINDER_LAYOUT=0; shift ;;
    *) die "unknown option: $1 (see --help)" ;;
  esac
done

# ---- Validate inputs (before anything touches the disk) ----
EXPIRES_FLAG="$EXPIRES_DAYS"   # what was typed (empty = use the channel default)
# BEGIN build-channel (same logic as build_app.sh; tests/test_build_expiry.py runs this block)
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
WANT_STAMP=0
if [[ $CHANNEL_SET -eq 1 || -n "$EXPIRES_FLAG" ]]; then WANT_STAMP=1; fi
if [[ -n "$APP_PATH" ]]; then
  APP_PATH="${APP_PATH%/}"
  [[ -e "$APP_PATH" ]] || die "--app path does not exist: $APP_PATH"
  [[ -d "$APP_PATH" && "$APP_PATH" == *.app ]] || die "--app must be an .app bundle folder: $APP_PATH"
  [[ -f "$APP_PATH/Contents/Info.plist" ]] || die "--app is not a valid app bundle (no Contents/Info.plist): $APP_PATH"
fi
if [[ -n "$VERSION" && ! "$VERSION" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
  die "--version may only contain letters, digits, '.', '_' and '-' (got: $VERSION)"
fi
if [[ -n "$ENTITLEMENTS" && ! -f "$ENTITLEMENTS" ]]; then die "--entitlements file not found: $ENTITLEMENTS"; fi
if [[ $NOTARIZE -eq 1 ]]; then
  [[ -n "$NOTARY_PROFILE" ]] || die "--notarize needs a notarytool keychain profile (--notarize <profile> or NOTARY_PROFILE)"
  [[ -n "$SIGN_IDENTITY" && "$SIGN_IDENTITY" != "-" ]] || die "--notarize needs a Developer ID identity (--sign or CODESIGN_IDENTITY)"
fi
[[ -f "$ROOT/assets/dmg_background.png" ]] || die "missing assets/dmg_background.png (run: python3 scripts/generate_dmg_bg.py)"

[[ "$(uname -s)" == "Darwin" ]] || die "this script builds a macOS disk image and needs macOS (hdiutil, Finder); detected $(uname -s). Run it on the Mac."
for tool in hdiutil ditto shasum; do
  command -v "$tool" >/dev/null 2>&1 || die "required macOS tool not found: $tool"
done

# ---- Temporary workspace, always cleaned up (and any image we mounted is detached) ----
WORK="$(mktemp -d "${TMPDIR:-/tmp}/b2o-dmg.XXXXXX")"
STAGE="$WORK/stage"
RW_DMG="$WORK/rw.dmg"
DEVICE=""
MOUNT_DIR=""

detach_image() {
  local dev="$1" i
  [[ -n "$dev" ]] || return 0
  for i in 1 2 3 4 5; do
    hdiutil detach "$dev" -quiet >/dev/null 2>&1 && return 0
    sleep 2
  done
  hdiutil detach "$dev" -force -quiet >/dev/null 2>&1
}

cleanup() {
  local status=$?
  trap - EXIT INT TERM
  if [[ -n "$DEVICE" ]]; then
    detach_image "$DEVICE" || warn "could not detach $DEVICE; eject it in Finder"
    DEVICE=""
  fi
  if [[ -n "$WORK" && -d "$WORK" && "$WORK" == */b2o-dmg.* ]]; then rm -rf "$WORK"; fi
  if [[ $status -ne 0 ]]; then echo "build_dmg.sh: failed (exit $status); temporary files removed." >&2; fi
  exit $status
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# ---- Find or build the app ----
if [[ -z "$APP_PATH" ]]; then
  if [[ $SKIP_APP_BUILD -eq 0 ]]; then
    [[ -x "$ROOT/build_app.sh" ]] || die "build_app.sh not found or not executable"
    BUILD_ARGS=(--no-install)
    if [[ $CHANNEL_SET -eq 1 ]]; then BUILD_ARGS+=(--channel "$CHANNEL"); fi
    if [[ -n "$EXPIRES_FLAG" ]]; then BUILD_ARGS+=(--expires-days "$EXPIRES_FLAG"); fi
    if [[ -n "$VERSION" ]]; then BUILD_ARGS+=(--version "$VERSION"); fi   # full semver -> B2OVersion
    step "Building $APP_NAME.app (build_app.sh ${BUILD_ARGS[*]})"
    "$ROOT/build_app.sh" "${BUILD_ARGS[@]}"
    APP_PATH="$ROOT/$APP_NAME.app"
    WANT_STAMP=0   # build_app.sh already wrote the build metadata into Info.plist
  else
    for candidate in "$ROOT/$APP_NAME.app" "$ROOT/dist/$APP_NAME.app" "/Applications/$APP_NAME.app" "$HOME/Applications/$APP_NAME.app"; do
      if [[ -f "$candidate/Contents/Info.plist" ]]; then APP_PATH="$candidate"; break; fi
    done
    [[ -n "$APP_PATH" ]] || die "no existing $APP_NAME.app found; build one with ./build_app.sh --no-install or pass --app <path>"
  fi
fi
[[ -f "$APP_PATH/Contents/Info.plist" ]] || die "app bundle is missing Contents/Info.plist: $APP_PATH"
step "Packaging $APP_PATH"

read_plist() {
  local key="$1" plist="$APP_PATH/Contents/Info.plist" value=""
  value="$(plutil -extract "$key" raw -o - "$plist" 2>/dev/null || true)"
  if [[ -z "$value" && -x /usr/libexec/PlistBuddy ]]; then
    value="$(/usr/libexec/PlistBuddy -c "Print :$key" "$plist" 2>/dev/null || true)"
  fi
  printf '%s' "$value"
}

if [[ -z "$VERSION" ]]; then
  VERSION="$(read_plist B2OVersion)"   # full semver (2.0.0-alpha.4); CFBundleShortVersionString is numeric only
  [[ -n "$VERSION" ]] || VERSION="$(read_plist CFBundleShortVersionString)"
  if [[ ! "$VERSION" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
    if [[ -n "$VERSION" ]]; then warn "ignoring unusual CFBundleShortVersionString '$VERSION'"; fi
    VERSION="1.0.0"
  fi
fi
# Beta / alpha builds say so in the file name. An app we did not stamp keeps the channel it was built with.
if [[ $WANT_STAMP -eq 1 ]]; then
  FILE_CHANNEL="$CHANNEL"
else
  FILE_CHANNEL="$(read_plist B2OBuildChannel)"
  case "$FILE_CHANNEL" in beta|alpha) ;; *) FILE_CHANNEL="release" ;; esac
fi
CHANNEL_SUFFIX=""
if [[ "$FILE_CHANNEL" != "release" && "$VERSION" != *"-$FILE_CHANNEL" ]]; then CHANNEL_SUFFIX="-$FILE_CHANNEL"; fi
DMG_NAME="$APP_NAME-$VERSION$CHANNEL_SUFFIX-macOS.dmg"
mkdir -p "$OUT_DIR"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"
DMG_PATH="$OUT_DIR/$DMG_NAME"
step "Version $VERSION -> $DMG_PATH"

if [[ -d "/Volumes/$VOL_NAME" ]]; then
  die "a volume named '$VOL_NAME' is already mounted at /Volumes/$VOL_NAME; eject it first (hdiutil detach \"/Volumes/$VOL_NAME\")"
fi

# ---- Stage the disk image contents ----
step "Staging"
mkdir -p "$STAGE/.background"
ditto "$APP_PATH" "$STAGE/$APP_NAME.app"
xattr -dr com.apple.quarantine "$STAGE/$APP_NAME.app" 2>/dev/null || true
ln -s /Applications "$STAGE/Applications"

BG_FILE="dmg_background.png"
cp "$ROOT/assets/dmg_background.png" "$STAGE/.background/dmg_background.png"
if [[ -f "$ROOT/assets/dmg_background@2x.png" ]] && command -v tiffutil >/dev/null 2>&1; then
  # One TIFF holding the 1x and 2x images, so Finder picks the sharp one on Retina screens.
  if tiffutil -cathidpicheck "$ROOT/assets/dmg_background.png" "$ROOT/assets/dmg_background@2x.png" \
      -out "$STAGE/.background/dmg_background.tiff" >/dev/null 2>&1; then
    BG_FILE="dmg_background.tiff"
    rm -f "$STAGE/.background/dmg_background.png"
  else
    warn "tiffutil could not merge the Retina background; using the 1x PNG"
  fi
fi

ICNS="$STAGE/$APP_NAME.app/Contents/Resources/AppIcon.icns"
if [[ -f "$ICNS" ]]; then
  cp "$ICNS" "$STAGE/.VolumeIcon.icns"
else
  warn "no AppIcon.icns in the app; the disk image will use the default volume icon"
fi

# ---- Opt-in expiry: stamp the staged copy (the original app is left untouched) before any signing ----
set_plist_string() {   # <plist> <key> <value>
  local plist="$1" key="$2" value="$3"
  if command -v plutil >/dev/null 2>&1 && plutil -replace "$key" -string "$value" "$plist" 2>/dev/null; then return 0; fi
  if [[ -x /usr/libexec/PlistBuddy ]]; then
    /usr/libexec/PlistBuddy -c "Set :$key $value" "$plist" 2>/dev/null       || /usr/libexec/PlistBuddy -c "Add :$key string $value" "$plist" 2>/dev/null && return 0
  fi
  return 1
}
remove_plist_key() {   # <plist> <key>; fine if the key is not there
  local plist="$1" key="$2"
  if command -v plutil >/dev/null 2>&1; then plutil -remove "$key" "$plist" >/dev/null 2>&1 || true; return 0; fi
  if [[ -x /usr/libexec/PlistBuddy ]]; then /usr/libexec/PlistBuddy -c "Delete :$key" "$plist" >/dev/null 2>&1 || true; fi
  return 0
}
if [[ $WANT_STAMP -eq 1 ]]; then
  STAGED_PLIST="$STAGE/$APP_NAME.app/Contents/Info.plist"
  if [[ -n "$EXPIRES_AT" ]]; then EXPIRY_NOTE="expires $EXPIRES_AT"; else EXPIRY_NOTE="never expires"; fi
  step "Stamping the staged app: channel $CHANNEL, built $BUILD_DATE, $EXPIRY_NOTE"
  set_plist_string "$STAGED_PLIST" B2OBuildChannel "$CHANNEL" || die "could not write B2OBuildChannel into the staged Info.plist"
  set_plist_string "$STAGED_PLIST" B2OBuildDate "$BUILD_DATE" || die "could not write B2OBuildDate into the staged Info.plist"
  STAMP_VERSION="${VERSION#[vV]}"
  if [[ "$STAMP_VERSION" =~ ^[0-9]+(\.[0-9]+){0,2}(-[0-9A-Za-z.-]+)?$ ]]; then
    set_plist_string "$STAGED_PLIST" B2OVersion "$STAMP_VERSION" || die "could not write B2OVersion into the staged Info.plist"
  fi
  if [[ -n "$EXPIRES_AT" ]]; then
    set_plist_string "$STAGED_PLIST" B2OExpiresAt "$EXPIRES_AT" || die "could not write B2OExpiresAt into the staged Info.plist"
  else
    remove_plist_key "$STAGED_PLIST" B2OExpiresAt
  fi
  if [[ -z "$SIGN_IDENTITY" && -n "${B2O_SIGN_IDENTITY:-}" ]] && command -v codesign >/dev/null 2>&1; then
    # Editing Info.plist breaks the bundle seal; re-seal the staged copy with the same self-signed identity
    # (nested code keeps the signatures build_app.sh gave it) and the same designated requirement.
    SEAL_ARGS=(--force --deep --options runtime --timestamp=none -s "$B2O_SIGN_IDENTITY")
    if [[ -n "${B2O_SIGN_KEYCHAIN:-}" ]]; then SEAL_ARGS+=(--keychain "$B2O_SIGN_KEYCHAIN"); fi
    if [[ "$B2O_SIGN_IDENTITY" =~ ^[0-9A-Fa-f]{40}$ ]]; then
      SEAL_ARGS+=("-r=designated => identifier \"com.browser2onvif.app\" and certificate leaf = H\"$(printf '%s' "$B2O_SIGN_IDENTITY" | tr 'a-f' 'A-F')\"")
    fi
    codesign "${SEAL_ARGS[@]}" "$STAGE/$APP_NAME.app" || die "re-sign of the staged app with $B2O_SIGN_IDENTITY failed"
  elif [[ -z "$SIGN_IDENTITY" ]] && command -v codesign >/dev/null 2>&1; then
    # Editing Info.plist breaks the app's ad-hoc seal; re-seal the staged copy.
    codesign --force --deep --sign - "$STAGE/$APP_NAME.app" >/dev/null 2>&1 || warn "ad-hoc re-sign of the staged app failed"
  fi
fi

# ---- Optional Developer ID signing of the staged app (the original is left untouched) ----
if [[ -n "$SIGN_IDENTITY" ]]; then
  command -v codesign >/dev/null 2>&1 || die "codesign not found (install the Xcode Command Line Tools)"
  step "Signing the app with: $SIGN_IDENTITY"
  APP_STAGE="$STAGE/$APP_NAME.app"
  # Inside-out: nested executables first, then the bundle.
  while IFS= read -r -d '' nested; do
    if file "$nested" | grep -q "Mach-O"; then
      codesign --force --options runtime --timestamp --sign "$SIGN_IDENTITY" "$nested"
    fi
  done < <(find "$APP_STAGE/Contents/Resources" "$APP_STAGE/Contents/Frameworks" -type f -perm -u+x -print0 2>/dev/null || true)
  if [[ -n "$ENTITLEMENTS" ]]; then
    codesign --deep --force --options runtime --timestamp --entitlements "$ENTITLEMENTS" --sign "$SIGN_IDENTITY" "$APP_STAGE"
  else
    codesign --deep --force --options runtime --timestamp --sign "$SIGN_IDENTITY" "$APP_STAGE"
  fi
  codesign --verify --deep --strict --verbose=1 "$APP_STAGE"
fi

# ---- Read-write image -> layout -> compressed read-only image ----
APP_MB="$(du -sm "$STAGE" | awk '{print $1}')"
SIZE_MB=$(( APP_MB + APP_MB / 5 + 20 ))
step "Creating read-write image (${SIZE_MB} MB)"
hdiutil create -quiet -srcfolder "$STAGE" -volname "$VOL_NAME" -fs HFS+ -format UDRW -size "${SIZE_MB}m" -ov "$RW_DMG"

step "Mounting"
ATTACH_OUT="$(hdiutil attach "$RW_DMG" -readwrite -noverify -noautoopen)"
DEVICE="$(printf '%s\n' "$ATTACH_OUT" | grep -E '^/dev/' | head -n 1 | awk '{print $1}')"
# The mount point is the last tab-separated field of the line that has one.
MOUNT_DIR="$(printf '%s\n' "$ATTACH_OUT" | awk -F '\t' 'NF > 2 && $NF ~ /^\// {m=$NF} END {print m}' | sed -E 's/[[:space:]]+$//')"
[[ -n "$DEVICE" ]] || die "could not read the device from hdiutil attach"
[[ -n "$MOUNT_DIR" && -d "$MOUNT_DIR" ]] || die "could not find where the image was mounted"
step "Mounted $DEVICE at $MOUNT_DIR"

if [[ -f "$MOUNT_DIR/.VolumeIcon.icns" ]]; then
  SETFILE="$(xcrun --find SetFile 2>/dev/null || true)"
  if [[ -n "$SETFILE" && -x "$SETFILE" ]]; then
    "$SETFILE" -a C "$MOUNT_DIR" || warn "SetFile could not mark the custom volume icon"
  else
    warn "SetFile not found (Xcode Command Line Tools); the volume icon may not show"
  fi
fi

if [[ $FINDER_LAYOUT -eq 1 ]]; then
  step "Arranging the Finder window"
  DISK_NAME="$(basename "$MOUNT_DIR")"
  LEFT=200; TOP=120
  RIGHT=$(( LEFT + WINDOW_W )); BOTTOM=$(( TOP + WINDOW_H + 28 ))   # +28 for the title bar
  LAYOUT_SCRIPT="$WORK/layout.applescript"
  cat > "$LAYOUT_SCRIPT" <<APPLESCRIPT
tell application "Finder"
  tell disk "$DISK_NAME"
    open
    set current view of container window to icon view
    set toolbar visible of container window to false
    set statusbar visible of container window to false
    set the bounds of container window to {$LEFT, $TOP, $RIGHT, $BOTTOM}
    set viewOptions to the icon view options of container window
    set arrangement of viewOptions to not arranged
    set icon size of viewOptions to $ICON_SIZE
    set text size of viewOptions to 13
    set background picture of viewOptions to file ".background:$BG_FILE"
    set position of item "$APP_NAME.app" of container window to {$APP_POS}
    set position of item "Applications" of container window to {$APPS_POS}
    close
    open
    update without registering applications
    delay 2
    close
  end tell
end tell
APPLESCRIPT
  LAYOUT_OK=0
  : > "$WORK/layout.err"
  if command -v osascript >/dev/null 2>&1; then
    # Run with a 90 s watchdog so a hung Finder / permission prompt cannot stall the build.
    osascript "$LAYOUT_SCRIPT" >/dev/null 2>"$WORK/layout.err" &
    OSA_PID=$!
    ( sleep 90; kill "$OSA_PID" 2>/dev/null ) >/dev/null 2>&1 &
    WATCHDOG=$!
    if wait "$OSA_PID"; then LAYOUT_OK=1; fi
    kill "$WATCHDOG" 2>/dev/null || true
    wait "$WATCHDOG" 2>/dev/null || true
  else
    echo "osascript not found" > "$WORK/layout.err"
  fi
  if [[ $LAYOUT_OK -eq 1 ]]; then
    sleep 1
  else
    warn "Finder layout skipped ($(tr '\n' ' ' < "$WORK/layout.err" | cut -c1-200)). The .dmg still works; icons just use default positions."
    warn "If macOS asked to let your terminal control Finder, allow it (System Settings > Privacy & Security > Automation) and re-run."
  fi
fi

rm -rf "$MOUNT_DIR/.fseventsd" "$MOUNT_DIR/.Trashes" 2>/dev/null || true
chmod -Rf go-w "$MOUNT_DIR" 2>/dev/null || true
sync

step "Detaching"
detach_image "$DEVICE" || die "could not detach $DEVICE"
DEVICE=""
MOUNT_DIR=""

step "Compressing (UDZO, zlib level 9)"
rm -f "$DMG_PATH" "$DMG_PATH.sha256"
hdiutil convert -quiet "$RW_DMG" -format UDZO -imagekey zlib-level=9 -ov -o "$DMG_PATH"
[[ -f "$DMG_PATH" ]] || die "hdiutil convert did not produce $DMG_PATH"

if [[ -n "$SIGN_IDENTITY" ]]; then
  step "Signing the disk image"
  codesign --force --timestamp --sign "$SIGN_IDENTITY" "$DMG_PATH"
  codesign --verify --verbose=1 "$DMG_PATH"
fi

if [[ $NOTARIZE -eq 1 ]]; then
  step "Notarizing (this can take a few minutes)"
  NOTARY_LOG="$WORK/notary.log"
  xcrun notarytool submit "$DMG_PATH" --keychain-profile "$NOTARY_PROFILE" --wait 2>&1 | tee "$NOTARY_LOG"
  grep -q "status: Accepted" "$NOTARY_LOG" \
    || die "notarization was not accepted; see the log above (xcrun notarytool log <submission-id> --keychain-profile \"$NOTARY_PROFILE\")"
  step "Stapling the notarization ticket"
  xcrun stapler staple "$DMG_PATH"
  xcrun stapler validate "$DMG_PATH"
fi

step "Verifying"
hdiutil verify -quiet "$DMG_PATH"
( cd "$OUT_DIR" && shasum -a 256 "$DMG_NAME" > "$DMG_NAME.sha256" )

echo
echo "Done:"
echo "  $DMG_PATH ($(du -h "$DMG_PATH" | awk '{print $1}'))"
echo "  $DMG_PATH.sha256  $(awk '{print $1}' "$DMG_PATH.sha256")"
if [[ -z "$SIGN_IDENTITY" ]]; then
  echo "  (not Developer ID signed: on macOS Sequoia and later, the first launch on another Mac is blocked."
  echo "   Click Done (not Move to Trash), then System Settings > Privacy & Security > Open Anyway,"
  echo "   or run: xattr -dr com.apple.quarantine /Applications/Browser2ONVIF.app)"
fi
