#!/usr/bin/env bash
# Build a minimal, self-contained, LGPL-only ffmpeg for Browser2ONVIF.
#
#   macOS (arm64):  ./scripts/build_ffmpeg_lgpl.sh [output]        -> vendor/ffmpeg (h264_videotoolbox)
#
# Why build instead of downloading: the app only pipes JPEG frames in and raw H.264 out, so a tiny
# build is enough (a few MB), it is LGPL v2.1+ by construction (--disable-gpl --disable-nonfree
# --disable-version3), it links no third-party library (--disable-autodetect: no Homebrew dylibs, no
# libx264) and the source tarball is pinned to a SHA-256. Nothing is trusted that is not verified here.
#
# Environment:
#   FFMPEG_EXTRA_CONFIGURE    extra ./configure flags (CI/dev only; e.g. a stand-in encoder on Linux)
#   FFMPEG_WORK_DIR           scratch folder (default: build/ffmpeg-lgpl)
#   MACOSX_DEPLOYMENT_TARGET  minimum macOS (default 12.0, same as the app)
set -euo pipefail

FFMPEG_VERSION="8.1.4"
FFMPEG_SHA256="8155bdaf6640bfcec206d543a152832d1737a225eb64edf7d9e4f912f0f04bac"   # ffmpeg-8.1.4.tar.xz (signed by the FFmpeg release key FCF986EA15E6E293A5644F10B4322F04D67658D8)
FFMPEG_URL="https://ffmpeg.org/releases/ffmpeg-${FFMPEG_VERSION}.tar.xz"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="${1:-$ROOT/vendor/ffmpeg}"
WORK="${FFMPEG_WORK_DIR:-$ROOT/build/ffmpeg-lgpl}"
die() { echo "build_ffmpeg_lgpl.sh: $*" >&2; exit 1; }

sha256_of() { if command -v sha256sum >/dev/null; then sha256sum "$1" | awk '{print $1}'; else shasum -a 256 "$1" | awk '{print $1}'; fi; }
jobs_count() { sysctl -n hw.ncpu 2>/dev/null || nproc 2>/dev/null || echo 4; }

mkdir -p "$WORK" "$(dirname "$OUT")"
TARBALL="$WORK/ffmpeg-${FFMPEG_VERSION}.tar.xz"
if [[ ! -f "$TARBALL" ]]; then
  echo "==> Downloading ffmpeg ${FFMPEG_VERSION} source"
  curl --fail --silent --show-error --location --retry 3 -o "$TARBALL.part" "$FFMPEG_URL"
  mv "$TARBALL.part" "$TARBALL"
fi
[[ "$(sha256_of "$TARBALL")" == "$FFMPEG_SHA256" ]] || { rm -f "$TARBALL"; die "SHA-256 mismatch for ffmpeg-${FFMPEG_VERSION}.tar.xz (expected $FFMPEG_SHA256)"; }
echo "==> Source SHA-256 verified"

SRC="$WORK/ffmpeg-${FFMPEG_VERSION}"
rm -rf "$SRC"
tar -xf "$TARBALL" -C "$WORK"

# Everything the app uses, and nothing else (see camera.py _start_ffmpeg, selftest.py, platform_win.probe_command):
#   in : image2pipe (+ jpeg_pipe) demuxer, mjpeg decoder/parser, pipe/file protocols, lavfi input device
#   mid: scale + pad + format filters (letterboxing), lavfi sources testsrc/color for self-tests
#   out: raw Annex-B H.264 on a pipe (h264 muxer), plus the null muxer for encoder probes
#   audio (optional per-camera "Include audio", audio.py): raw float32 PCM in (pcm_f32le), volume + resampling,
#        FFmpeg's own LGPL AAC-LC encoder, ADTS out on a pipe
CONFIGURE=(
  --disable-everything --disable-autodetect --disable-network --disable-doc --disable-debug
  --disable-ffplay --disable-ffprobe --disable-shared --enable-static
  --disable-gpl --disable-nonfree --disable-version3
  --disable-iconv --disable-zlib --disable-bzlib --disable-lzma
  --enable-ffmpeg --enable-avcodec --enable-avformat --enable-avfilter --enable-avdevice --enable-swscale
  --enable-protocol=pipe,file
  --enable-demuxer=image2pipe,image_jpeg_pipe --enable-indev=lavfi
  --enable-decoder=mjpeg,wrapped_avframe --enable-parser=mjpeg
  --enable-filter=scale,pad,format,null,testsrc,color
  --enable-bsf=h264_mp4toannexb,extract_extradata,dump_extra
  --enable-muxer=h264,null
  --enable-encoder=mjpeg
  --enable-swresample --enable-demuxer=pcm_f32le --enable-decoder=pcm_f32le --enable-encoder=aac
  --enable-muxer=adts --enable-filter=aresample,aformat,anull,volume
)
if [[ "$(uname -s)" == "Darwin" ]]; then
  export MACOSX_DEPLOYMENT_TARGET="${MACOSX_DEPLOYMENT_TARGET:-12.0}"
  CONFIGURE+=(--arch=arm64 --enable-videotoolbox --enable-encoder=h264_videotoolbox
              "--extra-cflags=-mmacosx-version-min=${MACOSX_DEPLOYMENT_TARGET}"
              "--extra-ldflags=-mmacosx-version-min=${MACOSX_DEPLOYMENT_TARGET}")
elif [[ -z "${FFMPEG_EXTRA_CONFIGURE:-}" ]]; then
  die "this script builds the macOS ffmpeg; run it on a Mac (or set FFMPEG_EXTRA_CONFIGURE for a Linux test build)"
fi
# shellcheck disable=SC2206
CONFIGURE+=(${FFMPEG_EXTRA_CONFIGURE:-})

echo "==> Configuring (LGPL v2.1+, no external libraries)"
( cd "$SRC" && ./configure "${CONFIGURE[@]}" > "$WORK/configure.log" 2>&1 ) || { tail -40 "$WORK/configure.log"; die "configure failed"; }
echo "==> Building"
( cd "$SRC" && make -j"$(jobs_count)" ffmpeg > "$WORK/make.log" 2>&1 ) || { tail -40 "$WORK/make.log"; die "build failed"; }

cp "$SRC/ffmpeg" "$OUT.tmp"
if [[ "$(uname -s)" == "Darwin" ]]; then strip -x "$OUT.tmp"; else strip "$OUT.tmp"; fi
chmod +x "$OUT.tmp"
mv "$OUT.tmp" "$OUT"
# Keep the license text next to the binary so it ships in the app (see THIRD_PARTY_NOTICES.md).
cp "$SRC/COPYING.LGPLv2.1" "$(dirname "$OUT")/FFMPEG-COPYING.LGPLv2.1"
echo "==> $OUT ($(wc -c < "$OUT" | tr -d ' ') bytes)"
"$OUT" -hide_banner -version | head -3
