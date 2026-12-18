#!/usr/bin/env bash
# Browser2ONVIF bare-metal Linux installer
#
# One-liner install / upgrade:
#   curl -fsSL https://raw.githubusercontent.com/funnelcloudservices/browser2onvif/main/install.sh | sudo bash
#
# Uninstall (preserves cameras.json and data by default; add --purge to remove everything):
#   curl -fsSL https://raw.githubusercontent.com/funnelcloudservices/browser2onvif/main/install.sh | sudo bash -s -- --uninstall
#
# Supports Debian/Ubuntu (apt-get), Fedora/RHEL/Rocky/Alma (dnf), and Arch (pacman)
# on x86_64 (amd64) and aarch64 (arm64).

set -euo pipefail

REPO_SLUG="funnelcloudservices/browser2onvif"
REPO_URL="https://github.com/${REPO_SLUG}"
SERVICE_NAME="browser2onvif"
PILLOW_SPEC="pillow>=11.0,<14"
MIN_PYTHON_MAJOR=3
MIN_PYTHON_MINOR=10

# Defaults (override via CLI flags)
REF="main"
UI_PORT="8090"
PORT_EXPLICIT=0
UI_HOST="0.0.0.0"
HOST_EXPLICIT=0
SERVICE_USER="browser2onvif"
INSTALL_DIR="/opt/browser2onvif"
DATA_DIR="/var/lib/browser2onvif"
CONFIG_DIR="/etc/browser2onvif"
UNIT_PATH="/etc/systemd/system/${SERVICE_NAME}.service"
BIN_LINK="/usr/local/bin/${SERVICE_NAME}"
SOURCE_DIR=""

MODE="install"   # install | uninstall | print-unit
PURGE=0
NO_SERVICE=0
SKIP_DEPS=0
DRY_RUN=0

# Detected runtime facts
ARCH=""
DISTRO_ID="unknown"
DISTRO_NAME="Linux"
PKG_MANAGER=""
SUDO=""
TMP_DIR=""
STAGED_APP_DIR=""

# ---------------------------------------------------------------- logging
log()  { printf '[browser2onvif] %s\n' "$*"; }
warn() { printf '[browser2onvif] WARNING: %s\n' "$*" >&2; }
die()  { printf '[browser2onvif] ERROR: %s\n' "$*" >&2; exit 1; }

cleanup() {
    if [[ -n "${TMP_DIR:-}" && -d "${TMP_DIR}" ]]; then
        rm -rf "${TMP_DIR}"
    fi
}
trap cleanup EXIT

# ---------------------------------------------------------------- usage
usage() {
    cat <<'EOF'
Browser2ONVIF bare-metal Linux installer

Usage:
  install.sh [options]

Options:
  --ref <ref>            Git branch or tag to install (default: main)
  --branch <branch>      Alias for --ref
  --port <port>          Web UI port, 1-65535 (default: 8090)
  --host <ip>            Web UI bind IP address (default: 0.0.0.0)
  --user <name>          Dedicated system user (default: browser2onvif)
  --install-dir <path>   Installation directory (default: /opt/browser2onvif)
  --data-dir <path>      Persistent data directory (default: /var/lib/browser2onvif)
  --config-dir <path>    Environment config directory (default: /etc/browser2onvif)
  --source-dir <path>    Install from a local repo directory instead of GitHub
  --no-service           Install files and venv only; do not configure systemd
  --skip-deps            Skip OS package installation (requires Python 3.10+, FFmpeg, Chromium)
  --dry-run              Show what would be done without modifying the system
  --print-unit           Print the generated systemd service unit and exit
  --uninstall            Stop/remove service and app files (preserves data directory)
  --purge                With --uninstall, also delete data dir, config dir, and service user
  -h, --help             Show this help message and exit

Examples:
  # Install or upgrade to latest main:
  curl -fsSL https://raw.githubusercontent.com/funnelcloudservices/browser2onvif/main/install.sh | sudo bash

  # Install on a custom port:
  curl -fsSL https://raw.githubusercontent.com/funnelcloudservices/browser2onvif/main/install.sh | sudo bash -s -- --port 8095

  # Preview what the installer will do:
  curl -fsSL https://raw.githubusercontent.com/funnelcloudservices/browser2onvif/main/install.sh | bash -s -- --dry-run

  # Uninstall (keep cameras.json and data):
  curl -fsSL https://raw.githubusercontent.com/funnelcloudservices/browser2onvif/main/install.sh | sudo bash -s -- --uninstall
EOF
}

# ---------------------------------------------------------------- argument parsing
parse_args() {
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --ref|--branch)
                [[ $# -ge 2 ]] || die "$1 requires a value."
                REF="$2"
                shift 2
                ;;
            --ref=*|--branch=*)
                REF="${1#*=}"
                shift
                ;;
            --port)
                [[ $# -ge 2 ]] || die "--port requires a value."
                UI_PORT="$2"
                PORT_EXPLICIT=1
                shift 2
                ;;
            --port=*)
                UI_PORT="${1#*=}"
                PORT_EXPLICIT=1
                shift
                ;;
            --host)
                [[ $# -ge 2 ]] || die "--host requires a value."
                UI_HOST="$2"
                HOST_EXPLICIT=1
                shift 2
                ;;
            --host=*)
                UI_HOST="${1#*=}"
                HOST_EXPLICIT=1
                shift
                ;;
            --user)
                [[ $# -ge 2 ]] || die "--user requires a value."
                SERVICE_USER="$2"
                shift 2
                ;;
            --user=*)
                SERVICE_USER="${1#*=}"
                shift
                ;;
            --install-dir)
                [[ $# -ge 2 ]] || die "--install-dir requires a value."
                INSTALL_DIR="$2"
                shift 2
                ;;
            --install-dir=*)
                INSTALL_DIR="${1#*=}"
                shift
                ;;
            --data-dir)
                [[ $# -ge 2 ]] || die "--data-dir requires a value."
                DATA_DIR="$2"
                shift 2
                ;;
            --data-dir=*)
                DATA_DIR="${1#*=}"
                shift
                ;;
            --config-dir)
                [[ $# -ge 2 ]] || die "--config-dir requires a value."
                CONFIG_DIR="$2"
                shift 2
                ;;
            --config-dir=*)
                CONFIG_DIR="${1#*=}"
                shift
                ;;
            --source-dir)
                [[ $# -ge 2 ]] || die "--source-dir requires a value."
                SOURCE_DIR="$2"
                shift 2
                ;;
            --source-dir=*)
                SOURCE_DIR="${1#*=}"
                shift
                ;;
            --no-service)
                NO_SERVICE=1
                shift
                ;;
            --skip-deps)
                SKIP_DEPS=1
                shift
                ;;
            --dry-run)
                DRY_RUN=1
                shift
                ;;
            --print-unit)
                MODE="print-unit"
                shift
                ;;
            --uninstall)
                MODE="uninstall"
                shift
                ;;
            --purge)
                PURGE=1
                shift
                ;;
            -h|--help)
                usage
                exit 0
                ;;
            *)
                die "Unknown option: $1 (run with --help for usage)."
                ;;
        esac
    done

    validate_args
}

validate_args() {
    if [[ ! "${UI_PORT}" =~ ^[0-9]+$ ]] || (( UI_PORT < 1 || UI_PORT > 65535 )); then
        die "Invalid --port '${UI_PORT}': must be an integer between 1 and 65535."
    fi
    if [[ ! "${SERVICE_USER}" =~ ^[a-z_][a-z0-9_-]{0,31}$ ]]; then
        die "Invalid --user '${SERVICE_USER}': must be a valid Linux username."
    fi
    if [[ ! "${REF}" =~ ^[A-Za-z0-9._/-]+$ ]] || [[ "${REF}" == *".."* ]]; then
        die "Invalid --ref '${REF}'."
    fi
    if [[ -z "${UI_HOST}" ]] || [[ "${UI_HOST}" =~ [[:space:]] ]]; then
        die "Invalid --host '${UI_HOST}'."
    fi
    if [[ "${PURGE}" -eq 1 && "${MODE}" != "uninstall" ]]; then
        die "--purge can only be used together with --uninstall."
    fi
    if [[ -n "${SOURCE_DIR}" && ! -d "${SOURCE_DIR}" ]]; then
        die "--source-dir '${SOURCE_DIR}' does not exist or is not a directory."
    fi
    # Guard against obviously dangerous paths
    for p in "${INSTALL_DIR}" "${DATA_DIR}" "${CONFIG_DIR}"; do
        if [[ -z "${p}" || "${p}" == "/" ]]; then
            die "Refusing to use '/' or an empty path for installation/data/config directory."
        fi
    done
}

# ---------------------------------------------------------------- platform detection
detect_os() {
    local os_name
    os_name="$(uname -s)"
    if [[ "${os_name}" != "Linux" ]]; then
        die "This installer is for bare-metal Linux only (detected: ${os_name}). For macOS or Windows builds, download the installer from ${REPO_URL}/releases"
    fi
}

detect_arch() {
    local machine
    machine="$(uname -m)"
    case "${machine}" in
        x86_64|amd64)
            ARCH="amd64"
            ;;
        aarch64|arm64)
            ARCH="arm64"
            ;;
        *)
            die "Unsupported CPU architecture '${machine}'. Supported architectures: x86_64 (amd64) and aarch64 (arm64)."
            ;;
    esac
}

detect_distro() {
    if [[ -r /etc/os-release ]]; then
        # shellcheck disable=SC1091
        . /etc/os-release
        DISTRO_ID="${ID:-unknown}"
        DISTRO_NAME="${PRETTY_NAME:-${NAME:-Linux}}"
    fi

    if command -v apt-get >/dev/null 2>&1; then
        PKG_MANAGER="apt"
    elif command -v dnf >/dev/null 2>&1; then
        PKG_MANAGER="dnf"
    elif command -v pacman >/dev/null 2>&1; then
        PKG_MANAGER="pacman"
    else
        PKG_MANAGER=""
    fi
}

has_systemd() {
    command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]
}

setup_privilege() {
    if [[ "$(id -u)" -eq 0 ]]; then
        SUDO=""
    elif command -v sudo >/dev/null 2>&1; then
        SUDO="sudo"
    else
        SUDO=""
    fi
}

require_root_or_sudo() {
    if [[ "$(id -u)" -eq 0 ]]; then
        return 0
    fi
    if [[ -n "${SUDO}" ]]; then
        return 0
    fi
    die "Root privileges are required (run as root or install sudo)."
}

run_root() {
    if [[ -n "${SUDO}" ]]; then
        "${SUDO}" "$@"
    else
        "$@"
    fi
}

# Ubuntu's chromium / chromium-browser apt packages are transitional packages that install the
# Chromium snap. snapd refuses to run snap apps for system users ("cannot run snap applications"),
# so a snap-backed Chromium can never serve the browser2onvif service user. Treat it as unusable.
is_snap_chrome() {
    local bin="$1" target=""
    target="$(readlink -f "${bin}" 2>/dev/null || printf '%s' "${bin}")"
    case "${target}" in
        /snap/*|/var/lib/snapd/*) return 0 ;;
    esac
    # The transitional package installs a small shell wrapper that execs the snap.
    if [[ -f "${target}" ]] && head -c 4096 "${target}" 2>/dev/null | grep -q '^#!.*sh' \
        && head -c 4096 "${target}" 2>/dev/null | grep -q '/snap/bin/chromium'; then
        return 0
    fi
    return 1
}

detect_chrome() {
    local candidate snap_seen=0
    for candidate in /usr/bin/google-chrome-stable /usr/bin/google-chrome /usr/bin/chromium /usr/bin/chromium-browser /snap/bin/chromium; do
        if [[ -x "${candidate}" ]]; then
            if is_snap_chrome "${candidate}"; then
                snap_seen=1
                continue
            fi
            printf '%s' "${candidate}"
            return 0
        fi
    done
    for candidate in google-chrome-stable google-chrome chromium chromium-browser; do
        if command -v "${candidate}" >/dev/null 2>&1; then
            candidate="$(command -v "${candidate}")"
            if is_snap_chrome "${candidate}"; then
                snap_seen=1
                continue
            fi
            printf '%s' "${candidate}"
            return 0
        fi
    done
    [[ "${snap_seen}" -eq 1 ]] && return 2
    return 1
}

# Debian/Ubuntu fallback when only the Chromium snap is available: Google Chrome's official .deb
# (amd64 and arm64), installed with apt so its dependencies are resolved.
install_google_chrome_deb() {
    local deb=""
    [[ -n "${TMP_DIR}" && -d "${TMP_DIR}" ]] || TMP_DIR="$(mktemp -d -t browser2onvif-install.XXXXXX)"
    deb="${TMP_DIR}/google-chrome-stable.deb"
    log "No native Chromium package is available (Ubuntu ships Chromium only as a snap, which cannot run as the '${SERVICE_USER}' system user). Installing Google Chrome..."
    if ! curl -fsSL "https://dl.google.com/linux/direct/google-chrome-stable_current_${ARCH}.deb" -o "${deb}"; then
        warn "Could not download Google Chrome. Install Google Chrome or a non-snap Chromium manually and set B2O_CHROME_PATH in ${CONFIG_DIR}/browser2onvif.env."
        return 1
    fi
    run_root env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${deb}" \
        || warn "Could not install Google Chrome. Install Google Chrome or a non-snap Chromium manually and set B2O_CHROME_PATH in ${CONFIG_DIR}/browser2onvif.env."
    rm -f "${deb}"
}

detect_ffmpeg() {
    local candidate
    for candidate in /usr/bin/ffmpeg /usr/local/bin/ffmpeg; do
        if [[ -x "${candidate}" ]]; then
            printf '%s' "${candidate}"
            return 0
        fi
    done
    if command -v ffmpeg >/dev/null 2>&1; then
        command -v ffmpeg
        return 0
    fi
    return 1
}

detect_lan_ip() {
    local ip=""
    if command -v hostname >/dev/null 2>&1; then
        ip="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
    fi
    if [[ -z "${ip}" ]] && command -v ip >/dev/null 2>&1; then
        ip="$(ip -4 -o addr show scope global 2>/dev/null | awk '{split($4,a,"/"); print a[1]; exit}' || true)"
    fi
    if [[ -n "${ip}" ]]; then
        printf '%s' "${ip}"
    else
        printf '<server-ip>'
    fi
}

check_python_version() {
    command -v python3 >/dev/null 2>&1 || die "python3 is not installed."
    python3 - "${MIN_PYTHON_MAJOR}" "${MIN_PYTHON_MINOR}" <<'PY'
import sys
maj, minor = int(sys.argv[1]), int(sys.argv[2])
if sys.version_info < (maj, minor):
    print(f"Python {maj}.{minor}+ is required (found {sys.version.split()[0]}).", file=sys.stderr)
    sys.exit(1)
PY
}

# ---------------------------------------------------------------- package installation
install_dependencies() {
    if [[ "${SKIP_DEPS}" -eq 1 ]]; then
        log "Skipping OS dependency installation (--skip-deps)."
        return 0
    fi

    if [[ -z "${PKG_MANAGER}" ]]; then
        die "Unsupported Linux distribution '${DISTRO_NAME}' (no apt-get, dnf, or pacman found). Install Python 3.10+, python3-venv, Chromium (or Google Chrome), FFmpeg, procps, and curl manually, then re-run with --skip-deps."
    fi

    log "Installing system dependencies via ${PKG_MANAGER} (${DISTRO_NAME}, ${ARCH})..."
    case "${PKG_MANAGER}" in
        apt)
            run_root env DEBIAN_FRONTEND=noninteractive apt-get update -qq
            run_root env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends                 python3 python3-venv python3-pip ffmpeg procps ca-certificates curl tar

            # Chromium: prefer already-installed Chrome/Chromium, otherwise try chromium then chromium-browser.
            # On Ubuntu those apt packages only install the Chromium snap, which cannot run as a system
            # user, so fall back to Google Chrome's official .deb in that case.
            if ! detect_chrome >/dev/null 2>&1; then
                if ! run_root env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends chromium 2>/dev/null; then
                    run_root env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends chromium-browser \
                        || warn "Could not install chromium via apt."
                fi
                if ! detect_chrome >/dev/null 2>&1; then
                    install_google_chrome_deb || true
                fi
            fi

            # Fonts, optional per-camera audio (PulseAudio), and optional VA-API GPU drivers (best-effort)
            run_root env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends                 fonts-liberation fonts-dejavu-core fonts-noto-color-emoji 2>/dev/null || true
            run_root env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends                 pulseaudio pulseaudio-utils 2>/dev/null || true
            run_root env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends                 mesa-va-drivers 2>/dev/null || true
            if [[ "${ARCH}" == "amd64" ]]; then
                run_root env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends                     intel-media-va-driver 2>/dev/null || true
            fi
            ;;

        dnf)
            run_root dnf install -y                 python3 python3-pip procps-ng ca-certificates curl tar

            if ! detect_chrome >/dev/null 2>&1; then
                run_root dnf install -y chromium                     || warn "Could not install chromium via dnf. Install Chromium or Google Chrome manually and set B2O_CHROME_PATH in ${CONFIG_DIR}/browser2onvif.env."
            fi

            if ! detect_ffmpeg >/dev/null 2>&1; then
                run_root dnf install -y ffmpeg 2>/dev/null                     || run_root dnf install -y ffmpeg-free 2>/dev/null                     || warn "Could not install ffmpeg via dnf (on RHEL/Rocky/Alma, enable EPEL + RPM Fusion first, then install ffmpeg)."
            fi

            # Best-effort fonts, audio utils, and VA-API drivers
            run_root dnf install -y liberation-fonts dejavu-sans-fonts google-noto-emoji-color-fonts 2>/dev/null || true
            run_root dnf install -y pulseaudio-utils 2>/dev/null || true
            run_root dnf install -y mesa-va-drivers 2>/dev/null || true
            ;;

        pacman)
            run_root pacman -Sy --noconfirm --needed                 python python-pip ffmpeg procps-ng ca-certificates curl tar

            if ! detect_chrome >/dev/null 2>&1; then
                run_root pacman -S --noconfirm --needed chromium                     || warn "Could not install chromium via pacman. Install Chromium or Google Chrome manually and set B2O_CHROME_PATH in ${CONFIG_DIR}/browser2onvif.env."
            fi

            # Best-effort fonts, audio utils, and VA-API drivers
            run_root pacman -S --noconfirm --needed ttf-liberation ttf-dejavu noto-fonts-emoji 2>/dev/null || true
            run_root pacman -S --noconfirm --needed libpulse 2>/dev/null || true
            run_root pacman -S --noconfirm --needed libva-mesa-driver 2>/dev/null || true
            ;;
    esac
}

# ---------------------------------------------------------------- user & directories
ensure_service_user() {
    if id -u "${SERVICE_USER}" >/dev/null 2>&1; then
        log "Using existing user '${SERVICE_USER}'."
    else
        local nologin_shell="/usr/sbin/nologin"
        if [[ ! -x "${nologin_shell}" ]]; then
            nologin_shell="/sbin/nologin"
        fi
        if [[ ! -x "${nologin_shell}" ]]; then
            nologin_shell="/bin/false"
        fi
        log "Creating dedicated system user '${SERVICE_USER}'..."
        run_root useradd --system --home-dir "${DATA_DIR}" --no-create-home --shell "${nologin_shell}" "${SERVICE_USER}"
    fi

    # Add to video and render groups when present so VA-API hardware encoding works
    local grp
    for grp in video render; do
        if getent group "${grp}" >/dev/null 2>&1; then
            run_root usermod -aG "${grp}" "${SERVICE_USER}" 2>/dev/null || true
        fi
    done
}

# ---------------------------------------------------------------- systemd unit & wrapper
render_systemd_unit() {
    local service_group="${1:-${SERVICE_USER}}"
    cat <<EOF
[Unit]
Description=Browser2ONVIF - Webpage to ONVIF/RTSP Camera Server
Documentation=${REPO_URL}
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${SERVICE_USER}
Group=${service_group}
WorkingDirectory=${INSTALL_DIR}/app
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=B2O_DOCKER=1
Environment=B2O_DATA_DIR=${DATA_DIR}
Environment=HOME=${DATA_DIR}
Environment=B2O_UI_HOST=${UI_HOST}
Environment=B2O_UI_PORT=${UI_PORT}
EnvironmentFile=-${CONFIG_DIR}/browser2onvif.env
ExecStart=${INSTALL_DIR}/venv/bin/python3 ${INSTALL_DIR}/app/docker/entrypoint.py
Restart=on-failure
RestartSec=5
TimeoutStopSec=30
KillMode=control-group
NoNewPrivileges=true
StandardOutput=journal
StandardError=journal
SyslogIdentifier=${SERVICE_NAME}

[Install]
WantedBy=multi-user.target
EOF
}

render_env_file() {
    local chrome_bin="${1:-}"
    local ffmpeg_bin="${2:-}"
    cat <<EOF
# Browser2ONVIF environment configuration
# Edit this file and restart the service: sudo systemctl restart ${SERVICE_NAME}
# Full variable reference: ${REPO_URL}/blob/main/docs/DOCKER.md

B2O_UI_HOST=${UI_HOST}
B2O_UI_PORT=${UI_PORT}
B2O_DATA_DIR=${DATA_DIR}
EOF
    if [[ -n "${chrome_bin}" ]]; then
        printf 'B2O_CHROME_PATH=%s\n' "${chrome_bin}"
    else
        printf '# B2O_CHROME_PATH=/usr/bin/chromium\n'
    fi
    if [[ -n "${ffmpeg_bin}" ]]; then
        printf 'BROWSER2ONVIF_FFMPEG=%s\n' "${ffmpeg_bin}"
    else
        printf '# BROWSER2ONVIF_FFMPEG=/usr/bin/ffmpeg\n'
    fi
    cat <<'EOF'

# Optional: set a custom Web UI token (16+ chars) instead of the auto-generated file in B2O_DATA_DIR/ui-token
# B2O_UI_TOKEN=

# Optional: enable HTTP Basic authentication for the Web UI
# B2O_UI_USERNAME=admin
# B2O_UI_PASSWORD=

# Optional: IP address advertised in ONVIF/RTSP URLs (auto-detected if unset)
# B2O_ADVERTISE_IP=

# Optional: force software H.264 encoding (set to "none" to disable VA-API/NVENC probing)
# B2O_HWACCEL=auto
EOF
}

render_wrapper_script() {
    cat <<EOF
#!/usr/bin/env bash
set -euo pipefail

ENV_FILE="${CONFIG_DIR}/browser2onvif.env"
if [[ -r "\${ENV_FILE}" ]]; then
    set -a
    # shellcheck disable=SC1090
    . "\${ENV_FILE}"
    set +a
fi

export PYTHONUNBUFFERED=1
export PYTHONDONTWRITEBYTECODE=1
export B2O_DOCKER="\${B2O_DOCKER:-1}"
export B2O_DATA_DIR="\${B2O_DATA_DIR:-${DATA_DIR}}"
export HOME="\${HOME:-\${B2O_DATA_DIR}}"
export B2O_UI_HOST="\${B2O_UI_HOST:-${UI_HOST}}"
export B2O_UI_PORT="\${B2O_UI_PORT:-${UI_PORT}}"

exec "${INSTALL_DIR}/venv/bin/python3" "${INSTALL_DIR}/app/docker/entrypoint.py" "\$@"
EOF
}

# ---------------------------------------------------------------- source acquisition & install
stage_app_source() {
    local src_root=""
    [[ -n "${TMP_DIR}" && -d "${TMP_DIR}" ]] || TMP_DIR="$(mktemp -d -t browser2onvif-install.XXXXXX)"

    if [[ -n "${SOURCE_DIR}" ]]; then
        log "Using local source directory: ${SOURCE_DIR}"
        src_root="${SOURCE_DIR}"
    else
        local tarball="${TMP_DIR}/source.tar.gz"
        local url="${REPO_URL}/archive/${REF}.tar.gz"
        log "Downloading Browser2ONVIF (${REF}) from ${url}..."
        curl -fsSL "${url}" -o "${tarball}" || die "Failed to download ${url}. Check that --ref '${REF}' exists and you have network access."
        mkdir -p "${TMP_DIR}/extract"
        tar -xzf "${tarball}" -C "${TMP_DIR}/extract"
        src_root="$(find "${TMP_DIR}/extract" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
        [[ -n "${src_root}" && -d "${src_root}" ]] || die "Downloaded archive did not contain an expected source directory."
    fi

    # Verify required application files exist
    local required
    for required in ui_server.py app_core.py platform_compat.py docker/entrypoint.py ui/index.html; do
        [[ -f "${src_root}/${required}" ]] || die "Source is missing required file: ${required}"
    done

    local stage="${TMP_DIR}/app"
    mkdir -p "${stage}/docker" "${stage}/licenses"
    cp "${src_root}"/*.py "${stage}/"
    cp -R "${src_root}/ui" "${stage}/ui"
    cp "${src_root}/docker/entrypoint.py" "${src_root}/docker/healthcheck.py" "${stage}/docker/"
    [[ -f "${src_root}/LICENSE" ]] && cp "${src_root}/LICENSE" "${stage}/licenses/"
    [[ -f "${src_root}/THIRD_PARTY_NOTICES.md" ]] && cp "${src_root}/THIRD_PARTY_NOTICES.md" "${stage}/licenses/"

    # Record installation metadata (non-expiring bare-metal marker)
    python3 - "${stage}/install_meta.json" "${REF}" <<'PY'
import datetime, json, sys
out, ref = sys.argv[1], sys.argv[2]
meta = {
    "method": "bare-metal-linux",
    "ref": ref,
    "installed_at": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ"),
}
with open(out, "w", encoding="utf-8") as handle:
    json.dump(meta, handle, indent=2)
    handle.write("\n")
PY

    STAGED_APP_DIR="${stage}"
}

update_env_key() {
    local env_file="$1"
    local key="$2"
    local value="$3"
    python3 - "${env_file}" "${key}" "${value}" <<'PY'
import sys
path, key, val = sys.argv[1], sys.argv[2], sys.argv[3]
with open(path, "r", encoding="utf-8") as handle:
    lines = handle.readlines()
replaced = False
out = []
for line in lines:
    if line.startswith(key + "="):
        out.append(f"{key}={val}\n")
        replaced = True
    else:
        out.append(line)
if not replaced:
    out.append(f"{key}={val}\n")
with open(path, "w", encoding="utf-8") as handle:
    handle.writelines(out)
PY
}

do_dry_run() {
    local chrome_bin ffmpeg_bin systemd_state install_kind
    chrome_bin="$(detect_chrome 2>/dev/null || echo 'not currently installed (will install via package manager)')"
    ffmpeg_bin="$(detect_ffmpeg 2>/dev/null || echo 'not currently installed (will install via package manager)')"
    if [[ "${NO_SERVICE}" -eq 1 ]]; then
        systemd_state="disabled (--no-service)"
    elif has_systemd; then
        systemd_state="available (will install & enable ${UNIT_PATH})"
    else
        systemd_state="not detected (will skip service and print foreground run instructions)"
    fi
    if [[ -d "${INSTALL_DIR}/app" ]]; then
        install_kind="upgrade (preserving ${DATA_DIR} and ${CONFIG_DIR})"
    else
        install_kind="fresh install"
    fi

    if [[ "${MODE}" == "uninstall" ]]; then
        cat <<EOF
[browser2onvif] DRY RUN (no changes will be made)
  Action:          uninstall ($([[ "${PURGE}" -eq 1 ]] && echo 'with --purge: removes data, config, and user' || echo 'preserves data and config'))
  OS / Arch:       ${DISTRO_NAME} (${ARCH})
  Service unit:    ${UNIT_PATH}
  Install dir:     ${INSTALL_DIR} (would be removed)
  Binary symlink:  ${BIN_LINK} (would be removed if pointing to ${INSTALL_DIR})
  Data dir:        ${DATA_DIR} ($([[ "${PURGE}" -eq 1 ]] && echo 'WOULD BE REMOVED' || echo 'preserved'))
  Config dir:      ${CONFIG_DIR} ($([[ "${PURGE}" -eq 1 ]] && echo 'WOULD BE REMOVED' || echo 'preserved'))
  Service user:    ${SERVICE_USER} ($([[ "${PURGE}" -eq 1 ]] && echo 'would be removed if system user' || echo 'preserved'))
EOF
        return 0
    fi

    cat <<EOF
[browser2onvif] DRY RUN (no changes will be made)
  Action:          ${install_kind}
  OS / Arch:       ${DISTRO_NAME} (${ARCH})
  Package manager: ${PKG_MANAGER:-none} ($([[ "${SKIP_DEPS}" -eq 1 ]] && echo 'skipped via --skip-deps' || echo 'would install python3, ffmpeg, chromium, procps, fonts, optional pulseaudio/va-api'))
  Source:          $([[ -n "${SOURCE_DIR}" ]] && echo "local (${SOURCE_DIR})" || echo "${REPO_URL}/archive/${REF}.tar.gz")
  Service user:    ${SERVICE_USER}
  Install dir:     ${INSTALL_DIR}
  Python venv:     ${INSTALL_DIR}/venv (${PILLOW_SPEC})
  Data dir:        ${DATA_DIR} (mode 0700, preserved on upgrade)
  Config file:     ${CONFIG_DIR}/browser2onvif.env
  Web UI bind:     ${UI_HOST}:${UI_PORT}
  Chromium:        ${chrome_bin}
  FFmpeg:          ${ffmpeg_bin}
  Systemd:         ${systemd_state}
EOF
}

do_install() {
    local upgrading=0
    [[ -d "${INSTALL_DIR}/app" ]] && upgrading=1

    # Determine if root/sudo is needed (system deps, systemd service, or non-writable target directory)
    local need_root=0
    if [[ "${SKIP_DEPS}" -eq 0 || "${NO_SERVICE}" -eq 0 ]]; then
        need_root=1
    elif [[ "$(id -u)" -ne 0 ]]; then
        local probe="${INSTALL_DIR}"
        while [[ ! -e "${probe}" && "${probe}" != "/" ]]; do
            probe="$(dirname "${probe}")"
        done
        [[ -w "${probe}" ]] || need_root=1
    fi
    if [[ "${need_root}" -eq 1 ]]; then
        require_root_or_sudo
    fi

    install_dependencies
    check_python_version

    local chrome_bin="" ffmpeg_bin=""
    chrome_bin="$(detect_chrome 2>/dev/null || true)"
    ffmpeg_bin="$(detect_ffmpeg 2>/dev/null || true)"
    if [[ -z "${chrome_bin}" ]]; then
        warn "Chromium/Chrome binary was not found in PATH. Install Chromium or Google Chrome and set B2O_CHROME_PATH in ${CONFIG_DIR}/browser2onvif.env."
    fi
    if [[ -z "${ffmpeg_bin}" ]]; then
        warn "ffmpeg was not found in PATH. Install ffmpeg and set BROWSER2ONVIF_FFMPEG in ${CONFIG_DIR}/browser2onvif.env."
    fi

    local service_group="${SERVICE_USER}"
    local use_root_ops=0
    if [[ "${need_root}" -eq 1 || "$(id -u)" -eq 0 ]]; then
        use_root_ops=1
    fi

    if [[ "${use_root_ops}" -eq 1 ]]; then
        ensure_service_user
        service_group="$(id -gn "${SERVICE_USER}")"
    else
        SERVICE_USER="$(id -un)"
        service_group="$(id -gn)"
    fi

    TMP_DIR="$(mktemp -d -t browser2onvif-install.XXXXXX)"
    stage_app_source
    local staged_app="${STAGED_APP_DIR}"

    log "Installing application into ${INSTALL_DIR}..."
    if [[ "${use_root_ops}" -eq 1 ]]; then
        run_root mkdir -p "${INSTALL_DIR}/bin" "${CONFIG_DIR}"
        run_root install -d -m 0700 -o "${SERVICE_USER}" -g "${service_group}" "${DATA_DIR}"

        # Atomic swap of app directory
        run_root rm -rf "${INSTALL_DIR}/app.new" "${INSTALL_DIR}/app.old"
        run_root cp -R "${staged_app}" "${INSTALL_DIR}/app.new"
        run_root chown -R root:root "${INSTALL_DIR}/app.new"
        if [[ -d "${INSTALL_DIR}/app" ]]; then
            run_root mv "${INSTALL_DIR}/app" "${INSTALL_DIR}/app.old"
        fi
        run_root mv "${INSTALL_DIR}/app.new" "${INSTALL_DIR}/app"
        run_root rm -rf "${INSTALL_DIR}/app.old"
    else
        mkdir -p "${INSTALL_DIR}/bin" "${CONFIG_DIR}" "${DATA_DIR}"
        chmod 0700 "${DATA_DIR}"
        rm -rf "${INSTALL_DIR}/app.new" "${INSTALL_DIR}/app.old"
        cp -R "${staged_app}" "${INSTALL_DIR}/app.new"
        if [[ -d "${INSTALL_DIR}/app" ]]; then
            mv "${INSTALL_DIR}/app" "${INSTALL_DIR}/app.old"
        fi
        mv "${INSTALL_DIR}/app.new" "${INSTALL_DIR}/app"
        rm -rf "${INSTALL_DIR}/app.old"
    fi

    # Create or update Python virtual environment
    log "Setting up Python virtual environment in ${INSTALL_DIR}/venv..."
    if [[ ! -x "${INSTALL_DIR}/venv/bin/python3" ]]; then
        if [[ "${use_root_ops}" -eq 1 ]]; then
            run_root python3 -m venv "${INSTALL_DIR}/venv"
        else
            python3 -m venv "${INSTALL_DIR}/venv"
        fi
    fi
    if [[ "${use_root_ops}" -eq 1 ]]; then
        run_root "${INSTALL_DIR}/venv/bin/pip" install --quiet --no-cache-dir --disable-pip-version-check --upgrade "${PILLOW_SPEC}"
    else
        "${INSTALL_DIR}/venv/bin/pip" install --quiet --no-cache-dir --disable-pip-version-check --upgrade "${PILLOW_SPEC}"
    fi

    # Write wrapper script
    local wrapper_tmp="${TMP_DIR}/wrapper"
    render_wrapper_script > "${wrapper_tmp}"
    if [[ "${use_root_ops}" -eq 1 ]]; then
        run_root install -m 0755 "${wrapper_tmp}" "${INSTALL_DIR}/bin/${SERVICE_NAME}"
        if [[ -d "$(dirname "${BIN_LINK}")" ]]; then
            run_root ln -sfn "${INSTALL_DIR}/bin/${SERVICE_NAME}" "${BIN_LINK}"
        fi
    else
        install -m 0755 "${wrapper_tmp}" "${INSTALL_DIR}/bin/${SERVICE_NAME}"
    fi

    # Write or preserve environment config file
    local env_file="${CONFIG_DIR}/browser2onvif.env"
    if [[ ! -f "${env_file}" ]]; then
        local env_tmp="${TMP_DIR}/browser2onvif.env"
        render_env_file "${chrome_bin}" "${ffmpeg_bin}" > "${env_tmp}"
        if [[ "${use_root_ops}" -eq 1 ]]; then
            run_root install -m 0640 -o root -g "${service_group}" "${env_tmp}" "${env_file}"
        else
            install -m 0600 "${env_tmp}" "${env_file}"
        fi
    else
        log "Preserving existing config file: ${env_file}"
        # Earlier installs on Ubuntu recorded the Chromium snap wrapper, which cannot run as the service user.
        local current_chrome=""
        current_chrome="$(sed -n 's/^B2O_CHROME_PATH=//p' "${env_file}" 2>/dev/null | tail -n 1)"
        if [[ -n "${current_chrome}" ]] && is_snap_chrome "${current_chrome}" && [[ -n "${chrome_bin}" ]] \
            && ! is_snap_chrome "${chrome_bin}"; then
            log "Replacing snap-backed B2O_CHROME_PATH=${current_chrome} with ${chrome_bin} in ${env_file}"
            if [[ "${use_root_ops}" -eq 1 ]]; then
                run_root bash -c "$(declare -f update_env_key); update_env_key "$1" "$2" "$3"" _ "${env_file}" "B2O_CHROME_PATH" "${chrome_bin}"
            else
                update_env_key "${env_file}" "B2O_CHROME_PATH" "${chrome_bin}"
            fi
        fi
        if [[ "${PORT_EXPLICIT}" -eq 1 ]]; then
            if [[ "${use_root_ops}" -eq 1 ]]; then
                run_root bash -c "$(declare -f update_env_key); update_env_key "$1" "$2" "$3"" _ "${env_file}" "B2O_UI_PORT" "${UI_PORT}"
            else
                update_env_key "${env_file}" "B2O_UI_PORT" "${UI_PORT}"
            fi
        fi
        if [[ "${HOST_EXPLICIT}" -eq 1 ]]; then
            if [[ "${use_root_ops}" -eq 1 ]]; then
                run_root bash -c "$(declare -f update_env_key); update_env_key "$1" "$2" "$3"" _ "${env_file}" "B2O_UI_HOST" "${UI_HOST}"
            else
                update_env_key "${env_file}" "B2O_UI_HOST" "${UI_HOST}"
            fi
        fi
    fi

    # Configure systemd service when available
    local service_installed=0
    if [[ "${NO_SERVICE}" -eq 1 ]]; then
        log "Skipping systemd service installation (--no-service)."
    elif has_systemd; then
        log "Installing systemd service: ${UNIT_PATH}"
        local unit_tmp="${TMP_DIR}/${SERVICE_NAME}.service"
        render_systemd_unit "${service_group}" > "${unit_tmp}"
        run_root install -m 0644 "${unit_tmp}" "${UNIT_PATH}"
        run_root systemctl daemon-reload
        run_root systemctl enable "${SERVICE_NAME}.service"
        if [[ "${upgrading}" -eq 1 ]] && run_root systemctl is-active --quiet "${SERVICE_NAME}.service"; then
            log "Restarting ${SERVICE_NAME}.service..."
            run_root systemctl restart "${SERVICE_NAME}.service"
        else
            log "Starting ${SERVICE_NAME}.service..."
            run_root systemctl start "${SERVICE_NAME}.service"
        fi
        service_installed=1
    else
        warn "systemd not detected on this host; skipping service setup."
    fi

    # Print summary (never print secrets or ui-token contents)
    local lan_ip
    lan_ip="$(detect_lan_ip)"
    cat <<EOF

========================================================================
Browser2ONVIF $([[ "${upgrading}" -eq 1 ]] && echo 'upgrade' || echo 'installation') complete!
========================================================================

  Web UI:      http://${lan_ip}:${UI_PORT}/
  Access token: sudo cat ${DATA_DIR}/ui-token
                (created automatically on first start; never printed here)
  Data dir:    ${DATA_DIR}  (cameras.json, secrets.json, logs — preserved on upgrade)
  Config file: ${CONFIG_DIR}/browser2onvif.env
  App dir:     ${INSTALL_DIR}

EOF
    if [[ "${service_installed}" -eq 1 ]]; then
        cat <<EOF
Service commands:
  sudo systemctl status ${SERVICE_NAME}
  sudo journalctl -u ${SERVICE_NAME} -f
  sudo systemctl restart ${SERVICE_NAME}
EOF
    else
        cat <<EOF
Run in the foreground (no systemd service installed):
  ${INSTALL_DIR}/bin/${SERVICE_NAME}
EOF
    fi
    cat <<EOF

To upgrade later, re-run the same install command.
To uninstall (preserving data):
  curl -fsSL https://raw.githubusercontent.com/${REPO_SLUG}/main/install.sh | sudo bash -s -- --uninstall
EOF
}

do_uninstall() {
    local use_root_ops=0
    if [[ "$(id -u)" -eq 0 ]]; then
        use_root_ops=1
    elif [[ -f "${UNIT_PATH}" || ( -e "${INSTALL_DIR}" && ! -w "${INSTALL_DIR}" ) || ( "${PURGE}" -eq 1 && -e "${DATA_DIR}" && ! -w "${DATA_DIR}" ) ]]; then
        require_root_or_sudo
        use_root_ops=1
    fi

    log "Uninstalling Browser2ONVIF..."
    if has_systemd && [[ -f "${UNIT_PATH}" ]]; then
        log "Stopping and disabling ${SERVICE_NAME}.service..."
        run_root systemctl stop "${SERVICE_NAME}.service" 2>/dev/null || true
        run_root systemctl disable "${SERVICE_NAME}.service" 2>/dev/null || true
        run_root rm -f "${UNIT_PATH}"
        run_root systemctl daemon-reload
    elif [[ -f "${UNIT_PATH}" ]]; then
        run_root rm -f "${UNIT_PATH}"
    fi

    if [[ -L "${BIN_LINK}" ]]; then
        local target
        target="$(readlink "${BIN_LINK}" || true)"
        if [[ "${target}" == "${INSTALL_DIR}/"* ]]; then
            run_root rm -f "${BIN_LINK}"
        fi
    fi

    if [[ -d "${INSTALL_DIR}" ]]; then
        log "Removing ${INSTALL_DIR}..."
        if [[ "${use_root_ops}" -eq 1 ]]; then
            run_root rm -rf "${INSTALL_DIR}"
        else
            rm -rf "${INSTALL_DIR}"
        fi
    fi

    if [[ "${PURGE}" -eq 1 ]]; then
        log "Purging data and config directories (--purge)..."
        if [[ -d "${DATA_DIR}" ]]; then
            if [[ "${use_root_ops}" -eq 1 ]]; then
                run_root rm -rf "${DATA_DIR}"
            else
                rm -rf "${DATA_DIR}"
            fi
        fi
        if [[ -d "${CONFIG_DIR}" ]]; then
            if [[ "${use_root_ops}" -eq 1 ]]; then
                run_root rm -rf "${CONFIG_DIR}"
            else
                rm -rf "${CONFIG_DIR}"
            fi
        fi
        if [[ "${use_root_ops}" -eq 1 && "${SERVICE_USER}" != "root" && "${SERVICE_USER}" != "$(id -un)" ]] && id -u "${SERVICE_USER}" >/dev/null 2>&1; then
            log "Removing system user '${SERVICE_USER}'..."
            run_root userdel "${SERVICE_USER}" 2>/dev/null || warn "Could not remove user '${SERVICE_USER}'."
        fi
        log "Browser2ONVIF has been completely removed (purged)."
    else
        log "Browser2ONVIF uninstalled. Persistent data preserved in ${DATA_DIR} and config in ${CONFIG_DIR}."
        log "Re-run with --uninstall --purge to remove data, config, and the '${SERVICE_USER}' user."
    fi
}

# ---------------------------------------------------------------- entrypoint
main() {
    parse_args "$@"
    detect_os
    detect_arch
    detect_distro
    setup_privilege

    case "${MODE}" in
        print-unit)
            render_systemd_unit "${SERVICE_USER}"
            ;;
        uninstall)
            if [[ "${DRY_RUN}" -eq 1 ]]; then
                do_dry_run
            else
                do_uninstall
            fi
            ;;
        install)
            if [[ "${DRY_RUN}" -eq 1 ]]; then
                do_dry_run
            else
                do_install
            fi
            ;;
    esac
}

main "$@"
