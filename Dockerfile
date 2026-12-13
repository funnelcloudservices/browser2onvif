# syntax=docker/dockerfile:1.7
# Browser2ONVIF (Alpha) - webpage -> ONVIF / RTSP camera, headless, for Docker / Unraid / Proxmox.
# Multi-arch: linux/amd64 and linux/arm64 (Debian packages only, no arch-specific downloads).
#
#   docker build -t browser2onvif .
#   docker run -d --name browser2onvif --network host -v browser2onvif-data:/data browser2onvif
#
# Licensing: Chromium and FFmpeg come from Debian. Debian's ffmpeg is built with GPL components (libx264); it runs
# as a separate program and its source is available from Debian. See THIRD_PARTY_NOTICES.md and docs/DOCKER.md.
FROM python:3.12-slim-trixie

ARG TARGETARCH
ARG B2O_UID=1000
ARG B2O_GID=1000
ARG B2O_CHANNEL=release
ARG B2O_VERSION=""
ARG B2O_EXPIRES_DAYS=""

LABEL org.opencontainers.image.title="Browser2ONVIF" \
      org.opencontainers.image.description="Turn webpages into ONVIF / RTSP cameras for UniFi Protect, Frigate, Blue Iris and other NVRs (Alpha)" \
      org.opencontainers.image.source="https://github.com/funnelcloudservices/browser2onvif" \
      org.opencontainers.image.licenses="LicenseRef-AllRightsReserved"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    B2O_DOCKER=1 \
    B2O_DATA_DIR=/data \
    B2O_UI_HOST=0.0.0.0 \
    B2O_UI_PORT=8090 \
    B2O_CHROME_PATH=/usr/bin/chromium \
    BROWSER2ONVIF_FFMPEG=/usr/bin/ffmpeg \
    HOME=/var/lib/b2o

# chromium + fonts render the pages, ffmpeg encodes H.264, tini reaps Chromium's child processes, procps gives ps
# (used to find leftover Chromium). pulseaudio + pulseaudio-utils: optional per-camera audio (a private daemon with one
# null sink per camera; started only when a camera has "Include audio" on). mesa-va-drivers = VA-API for AMD / Intel (Gallium); intel-media-va-driver =
# modern Intel QuickSync (amd64 only). curl is not installed: the HEALTHCHECK is a tiny Python script.
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        chromium ffmpeg tini procps ca-certificates pulseaudio pulseaudio-utils \
        fonts-liberation fonts-dejavu-core fonts-noto-color-emoji \
        mesa-va-drivers; \
    if [ "${TARGETARCH:-amd64}" = "amd64" ]; then apt-get install -y --no-install-recommends intel-media-va-driver || true; fi; \
    rm -rf /var/lib/apt/lists/*; \
    groupadd --gid "${B2O_GID}" b2o; \
    useradd --uid "${B2O_UID}" --gid "${B2O_GID}" --home-dir /var/lib/b2o --create-home --shell /usr/sbin/nologin b2o; \
    usermod -aG video b2o; \
    if getent group render >/dev/null; then usermod -aG render b2o; fi; \
    install -d -m 0700 -o b2o -g b2o /data

# Pillow draws the per-camera overlays (clock / date / logo); the manylinux wheel carries its own image libraries.
RUN pip install --no-cache-dir --disable-pip-version-check "pillow>=11.0,<14"

WORKDIR /app
COPY *.py /app/
COPY ui/ /app/ui/
COPY docker/entrypoint.py docker/healthcheck.py /app/docker/
COPY LICENSE THIRD_PARTY_NOTICES.md /app/licenses/

# Build channel / expiry stamp (alpha / beta images expire like the desktop builds; release never does).
RUN python3 - <<'PY'
import datetime, json, os
channel = (os.environ.get("B2O_CHANNEL") or "release").strip().lower()
channel = channel if channel in ("release", "beta", "alpha") else "release"
now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
raw = (os.environ.get("B2O_EXPIRES_DAYS") or "").strip()
days = int(raw) if raw.isdigit() else {"release": 0, "beta": 60, "alpha": 30}[channel]
info = {"channel": channel, "build_date": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expires_at": (now + datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ") if days else None}
version = (os.environ.get("B2O_VERSION") or "").strip()
version = version[1:] if version[:1] in ("v", "V") else version   # tag v2.0.0-alpha.4 -> 2.0.0-alpha.4
if version:
    info["version"] = version
with open("/app/build_info.json", "w", encoding="utf-8") as handle:
    json.dump(info, handle, indent=2)
print(json.dumps(info))
PY
RUN python3 -m compileall -q /app && chmod -R a+rX /app

USER b2o
VOLUME ["/data"]
# Web UI, ONVIF (8100+), RTSP (8600+), WS-Discovery. Host / macvlan networking needs no port mapping.
EXPOSE 8090/tcp 8100-8115/tcp 8600-8615/tcp 3702/udp
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 CMD ["python3", "/app/docker/healthcheck.py"]
ENTRYPOINT ["/usr/bin/tini", "--", "python3", "/app/docker/entrypoint.py"]
