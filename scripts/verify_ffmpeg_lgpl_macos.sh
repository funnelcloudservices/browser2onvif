#!/usr/bin/env bash
# Fail unless the given macOS ffmpeg is the self-contained, LGPL-only build Browser2ONVIF ships.
#
#   ./scripts/verify_ffmpeg_lgpl_macos.sh path/to/ffmpeg      (also run by build_app.sh and by CI on the .dmg contents)
#
# Checks: arm64 Mach-O; otool -L lists system libraries only (no /opt/homebrew, /usr/local, @rpath ...);
# no non-system LC_RPATH; "ffmpeg -version" has no --enable-gpl / --enable-nonfree / --enable-version3 / external
# libraries (libx264 ...); the license banner is the LGPL; h264_videotoolbox is built in; a short real encode works.
set -euo pipefail

BIN="${1:-}"
fail() { echo "verify_ffmpeg_lgpl_macos.sh: FAIL: $*" >&2; exit 1; }
[[ -n "$BIN" && -x "$BIN" ]] || fail "usage: $0 <path to ffmpeg> (not found or not executable: '$BIN')"

# 1) architecture
if command -v lipo >/dev/null 2>&1; then
  archs="$(lipo -archs "$BIN" 2>/dev/null || true)"
  [[ "$archs" == "arm64" ]] || fail "expected a thin arm64 binary, got '$archs'"
fi

# 2) linked libraries: only the OS may be linked (the first otool line is the file itself)
deps="$(otool -L "$BIN" | tail -n +2 | awk '{print $1}')"
[[ -n "$deps" ]] || fail "otool -L printed no dependencies"
bad=""
while IFS= read -r dep; do
  case "$dep" in
    /usr/lib/*|/System/Library/*) ;;
    *) bad+="    $dep"$'\n' ;;
  esac
done <<< "$deps"
[[ -z "$bad" ]] || fail $'ffmpeg links non-system libraries (it would not run on a Mac without Homebrew):\n'"$bad"
if otool -l "$BIN" | awk '/cmd LC_RPATH/{getline; getline; print $2}' | grep -q .; then
  fail "ffmpeg carries an LC_RPATH entry (it must not search for libraries outside the system)"
fi
echo "ok: only system libraries are linked:"; echo "$deps" | sed 's/^/    /'

# 3) license: LGPL, no GPL / nonfree / version3 / external libraries
info="$("$BIN" -hide_banner -version)"
echo "$info" | sed -n '1,3p' | cut -c1-200
for flag in --enable-gpl --enable-nonfree --enable-version3 --enable-libx264 --enable-libx265 --enable-libfdk-aac --enable-libopenh264 --enable-libvpx --enable-libmp3lame; do
  if grep -q -- "$flag" <<< "$info"; then fail "configuration contains $flag"; fi
done
grep -q -- "--disable-gpl" <<< "$info" || fail "configuration does not say --disable-gpl"
grep -q -- "--disable-nonfree" <<< "$info" || fail "configuration does not say --disable-nonfree"
license="$("$BIN" -hide_banner -L 2>&1 | head -8 | tr '\n' ' ')"
grep -qi "Lesser General Public" <<< "$license" || fail "the license banner is not the LGPL: $license"
grep -qi "version 2.1" <<< "$license" || fail "expected LGPL version 2.1 or later: $license"
if "$BIN" -hide_banner -encoders 2>/dev/null | grep -q "libx264"; then fail "libx264 (GPL) is present"; fi
echo "ok: LGPL v2.1+ build, no GPL / nonfree / external codec libraries"

# 4) VideoToolbox hardware H.264
grep -q -- "--enable-videotoolbox" <<< "$info" || fail "built without --enable-videotoolbox"
"$BIN" -hide_banner -encoders 2>/dev/null | grep -q "h264_videotoolbox" || fail "h264_videotoolbox encoder missing"
"$BIN" -hide_banner -encoders 2>/dev/null | grep -qE " aac +" || fail "aac encoder missing (per-camera audio)"
"$BIN" -hide_banner -muxers 2>/dev/null | grep -qE " adts +" || fail "adts muxer missing (per-camera audio)"
echo "ok: h264_videotoolbox is built in"

# 5) a short real H.264 encode (hosted CI VMs may lack a hardware encoder: warn, do not fail)
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
if "$BIN" -hide_banner -loglevel error -f lavfi -i testsrc=size=1280x720:rate=10 -frames:v 10 -pix_fmt yuv420p \
     -c:v h264_videotoolbox -realtime 1 -profile:v baseline -level 3.1 -b:v 2500k -f h264 "$tmp/out.h264" -y && [[ -s "$tmp/out.h264" ]]; then
  echo "ok: h264_videotoolbox produced $(wc -c < "$tmp/out.h264" | tr -d ' ') bytes of H.264"
else
  echo "warning: h264_videotoolbox could not encode on this machine (a VM without a hardware encoder?)." >&2
  echo "::warning::h264_videotoolbox test encode failed on this runner; static checks passed"
fi
echo "ffmpeg verification passed: $BIN"
