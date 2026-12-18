# Browser2ONVIF in Docker (Beta)

> **Beta build.** The Docker image is included in the beta but not yet tested beyond basic checks (the 2.0 beta has
> only been fully tested on macOS). Browser2ONVIF is free for alpha and beta builds; beta builds expire 60 days after they are built. Expect rough edges, and please report bugs at
> [github.com/funnelcloudservices/browser2onvif/issues](https://github.com/funnelcloudservices/browser2onvif/issues)
> (include the output of `docker logs browser2onvif`; the access token is never written to it).

The image runs the same engine as the macOS and Windows apps, headless: Chromium renders each webpage, ffmpeg encodes
H.264, and every camera gets its own ONVIF (8100+) and RTSP (8600+) port. The web UI is on port **8090**.

| | macOS / Windows app | Docker |
|---|---|---|
| Webpage cameras | Yes | Yes (always headless Chromium) |
| App Window / Display cameras | Yes | No (hidden in the UI; there is no desktop in a container) |
| One IP per camera | Adds IP aliases on the host | One container per camera on a **macvlan** network |
| Secrets (UniFi, Blue Iris, ONVIF password) | Keychain / Credential Manager | `/data/secrets.json`, mode 0600, in a 0700 folder |
| Web UI | 127.0.0.1 only | LAN, protected by an access token (+ optional password) |
| Updates | In-app download | `docker compose pull && docker compose up -d` |

Images: `ghcr.io/funnelcloudservices/browser2onvif` for `linux/amd64` and `linux/arm64` (tags: the version, `beta` for the current
2.0 beta (`alpha` stays on the last alpha, 2.0.0-alpha.14), `latest` for releases). You can also build locally with `docker build -t browser2onvif .`.

## Quick start (Docker Compose)

```bash
curl -O https://raw.githubusercontent.com/funnelcloudservices/browser2onvif/main/docker-compose.yml
# edit B2O_ADVERTISE_IP (your Docker host's LAN address), then:
docker compose up -d
docker compose exec browser2onvif cat /data/ui-token     # the web UI access token
```

Open `http://<docker-host-ip>:8090/?token=<token>` (the UI asks for the token if you open it without one), add a webpage
camera and press Start. The compose file has three services; pick one:

| Service | Start with | Use it for |
|---|---|---|
| `browser2onvif` (bridge + ports) | `docker compose up -d` | Frigate, Blue Iris, Home Assistant, generic NVRs. Add cameras by URL: `rtsp://<host>:8600/live`, `8601`, ... ONVIF: `http://<host>:8100/onvif/device_service`. WS-Discovery does not cross the bridge. Use RTSP over TCP. |
| `browser2onvif-host` | `docker compose --profile host up -d` | Same NVRs, plus ONVIF discovery, no port list. Shares the host's IP. |
| `browser2onvif-macvlan` | `docker compose --profile macvlan up -d` | **UniFi Protect**: the container gets its own LAN IP like a real camera. Protect wants one IP per camera, so run one such service (own IP, own volume) per Protect camera. |

## Unraid

A ready-made template is in the repository: [`unraid/browser2onvif.xml`](../unraid/browser2onvif.xml)
(raw: https://raw.githubusercontent.com/funnelcloudservices/browser2onvif/main/unraid/browser2onvif.xml).

1. **Add the template.** Open the Unraid terminal and run
   ```bash
   mkdir -p /boot/config/plugins/dockerMan/templates-user
   curl -fsSL https://raw.githubusercontent.com/funnelcloudservices/browser2onvif/main/unraid/browser2onvif.xml \
     -o /boot/config/plugins/dockerMan/templates-user/my-Browser2ONVIF.xml
   ```
   (or copy the file there by hand). Without the template, use **Docker** -> **Add Container** and enter
   `ghcr.io/funnelcloudservices/browser2onvif:beta` as the Repository, then add the path, ports and variables listed below.
2. **Docker** tab -> **Add Container** -> **Template** dropdown -> pick **Browser2ONVIF**.
   * **UniFi Protect:** set **Network Type** to **Custom: br0**, give it a fixed IP (for example 192.168.1.210) and leave
     *Advertise IP* blank. Protect wants one IP per camera, so run one container per Protect camera (own IP, own AppData folder).
   * **Frigate / Blue Iris / Home Assistant:** keep **Bridge** and set *Advertise IP* to your Unraid server's LAN IP.
3. Click **Apply**, then open the **WebUI**. The access token is in `/mnt/user/appdata/browser2onvif/ui-token`
   (or the one you set in *Web UI Token*).

Other settings the template covers: AppData path `/data` -> `/mnt/user/appdata/browser2onvif`, ports 8090 (web UI),
8100 (ONVIF) and 8600 (RTSP) (add more mappings for more cameras: 8101, 8601, ...), optional `B2O_UI_PASSWORD`, `TZ`,
and the optional `/dev/dri` device for Intel QuickSync / VA-API hardware H.264. The template also sets
Extra Parameters `--user 99:100 --shm-size=512m` (Unraid's nobody:users owns appdata; Chromium needs shared memory).
NVIDIA: install the Nvidia Driver plugin, add `--runtime=nvidia` to Extra Parameters and the variables
`NVIDIA_VISIBLE_DEVICES=all`, `NVIDIA_DRIVER_CAPABILITIES=compute,video,utility`.

Unraid's br0 (macvlan) has one quirk: the Unraid host itself cannot reach containers on br0 unless "Host access to
custom networks" is enabled in Settings -> Docker. Protect and other LAN devices can.

## Environment variables

| Variable | Default | What it does |
|---|---|---|
| `B2O_UI_PORT` | `8090` | Web UI port |
| `B2O_UI_HOST` | `0.0.0.0` | Web UI bind address (Docker only; the desktop apps always use 127.0.0.1) |
| `B2O_UI_TOKEN` / `B2O_UI_TOKEN_FILE` | random, saved in `/data/ui-token` | Access token (16+ characters) for the UI and API (`X-Auth-Token` header or `?token=`) |
| `B2O_UI_PASSWORD` / `B2O_UI_PASSWORD_FILE` | unset | Turns on an HTTP Basic sign-in for the UI (user `B2O_UI_USERNAME`, default `admin`) |
| `B2O_UI_ALLOWED_HOSTS` | unset | Extra host names for the UI, comma separated. IP addresses, `localhost`, single-label names and `.local` / `.lan` / `.home.arpa` / `.internal` always work; public names are refused (DNS-rebinding defence) unless listed |
| `B2O_ADVERTISE_IP` | the container's own IP | Address put in ONVIF / RTSP URLs (bridge mode: the Docker host's LAN IP) |
| `B2O_BIND_IP` | `0.0.0.0` | Address the ONVIF / RTSP servers listen on |
| `B2O_ONVIF_PORT_BASE` / `B2O_RTSP_PORT_BASE` | `8100` / `8600` | First ONVIF / RTSP port (several containers on one host network) |
| `B2O_DATA_DIR` | `/data` | cameras.json, logs, Chromium profiles, secrets.json, ui-token |
| `B2O_CHROME_PATH` | `/usr/bin/chromium` | Chromium / Chrome binary |
| `B2O_HWACCEL` | auto | `none` forces software H.264 |
| `B2O_VAAPI_DEVICE` | `/dev/dri/renderD128` | VA-API render node |
| `BROWSER2ONVIF_ENCODER` | auto | Force one encoder: `h264_vaapi`, `h264_nvenc`, `libx264`, `libopenh264` |
| `TZ` | UTC | Time zone for log timestamps |

## Camera audio

Webpage cameras can send their page's sound (AAC, 48 kHz mono) when **Include audio** is on in the camera form. The
container starts a private PulseAudio daemon (no D-Bus, socket under `/data/audio`) the first time a camera with
audio starts, gives each such camera's Chromium its own null sink, and reads it with `parec`. Nothing extra to map
or install; cameras with audio off keep `--mute-audio` and never start PulseAudio. In UniFi Protect, set the camera's Stream Compatibility Mode to **Improved** and turn its
audio on (see the README's Camera Audio section).

## GPU encoding

The encoder is chosen per start: `h264_vaapi` (Intel QuickSync / AMD through `/dev/dri`) -> `h264_nvenc` (NVIDIA) -> software
`libx264` / `libopenh264`. A GPU encoder is used only if ffmpeg lists it, its device is visible and a short test encode succeeds,
so a container without a GPU simply uses software H.264. The log shows the choice (`Camera: encoding with h264_vaapi.`).
A 1280x720 page at 10 fps costs roughly one CPU core in software, far less with a GPU.

## Security notes

* The container runs as the non-root user `b2o` (uid 1000) with `no-new-privileges`. Chromium runs with `--no-sandbox`
  because its own sandbox needs kernel privileges a container does not have; the container is the sandbox, so only add
  pages you trust.
* The web UI needs the token (or the password) for every API call, refuses cross-site requests and public Host names,
  and slows down repeated failed sign-ins (HTTP 429). Use a reverse proxy with HTTPS if you open it beyond your LAN.
* `/api/health` is the only unauthenticated endpoint; it returns `{"status": "ok", "version": ...}` and nothing else.
* ONVIF credentials default to `admin` / `admin` like the desktop apps; change them in Settings.
* Secrets in `/data/secrets.json` are protected by file permissions, not encrypted (a key would have to live in the same volume).

Image signing (for example cosign / Sigstore with build provenance) is on the roadmap, so you'll be able to verify that the image you pull came from this project. There's no date yet.

## Licenses

Chromium and FFmpeg in the image are Debian's packages. Debian builds ffmpeg with GPL components (libx264), so the
ffmpeg inside the image is GPL; it runs as a separate program, its source is available from Debian
(`apt-get source ffmpeg` or https://sources.debian.org/src/ffmpeg/), and you can mount your own build over
`/usr/bin/ffmpeg` or point `BROWSER2ONVIF_FFMPEG` at it. See [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md).

## Troubleshooting

* **"data folder is not writable"**: the mounted folder belongs to another user. `chown 1000:1000` it, or run with `--user`.
* **Blank or slow pages**: give Chromium more shared memory (`shm_size: 512m`) and check the page works in a desktop browser.
* **Protect does not find the camera**: use the macvlan service (own IP), wait a few minutes, or add it manually by IP.
* **Smoke test**: `./docker/smoke_test.sh browser2onvif` runs the CI checks against a local image.
