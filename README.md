# Browser2ONVIF

Turn any live webpage, macOS app window, or Mac display into a virtual **ONVIF / RTSP camera** on macOS — discoverable automatically by **UniFi Protect** and other ONVIF-compatible NVRs.

> [!WARNING]
> **Beta Build.** Browser2ONVIF 2.0 is in beta. The **macOS** build has been tested; the **Windows** and **Docker** builds are included but not yet tested beyond basic checks.
> Expect rough edges, and please report bugs on GitHub:
> [github.com/funnelcloudservices/browser2onvif/issues](https://github.com/funnelcloudservices/browser2onvif/issues).
> Browser2ONVIF is **free for alpha and beta builds** (fully unlocked). Beta builds expire 60 days after they are built; check for updates to get a newer one.

Whether it's a live weather radar, flight tracker, status dashboard, or a native macOS app window, Browser2ONVIF captures webpages via Chrome DevTools Protocol (CDP) or Mac windows/displays via native **ScreenCaptureKit**, encodes to H.264 RTSP using Apple's hardware **`h264_videotoolbox`** encoder (on Windows: NVENC / QuickSync / AMF, with an OpenH264 software fallback), advertises over WS-Discovery (UDP 3702) and ONVIF, and exposes each camera on its own optional dedicated LAN IP so UniFi Protect adopts it like a real hardware camera.

<p align="center">
  <a href="https://github.com/funnelcloudservices/browser2onvif/releases/latest">
    <img src="https://img.shields.io/badge/Download_for_macOS-.dmg_(Beta)-0ea5a4?style=for-the-badge&logo=apple&logoColor=white&labelColor=0f172a" alt="Download for macOS (.dmg Beta)" height="44" />
  </a>
  &nbsp;&nbsp;
  <a href="https://github.com/funnelcloudservices/browser2onvif/releases/latest">
    <img src="https://img.shields.io/badge/Download_for_Windows-.exe_(Beta)-0ea5a4?style=for-the-badge&logo=windows&logoColor=white&labelColor=0f172a" alt="Download for Windows (.exe Beta)" height="44" />
  </a>
</p>
<p align="center">
  <a href="https://browser2onvif.com/"><strong>Project Website</strong></a> &nbsp;&middot;&nbsp;
  <a href="https://github.com/funnelcloudservices/browser2onvif/releases/latest">All Releases &amp; SHA-256 Checksums</a>
</p>

## Screenshots

### Cameras Dashboard (Dark & Light Mode)
![Browser2ONVIF Cameras Dashboard — Dark Mode](docs/screenshots/cameras-dark.png)
![Browser2ONVIF Cameras Dashboard — Light Mode](docs/screenshots/cameras-light.png)

### Settings & Live Logs
| Settings | Logs |
| --- | --- |
| ![Browser2ONVIF Settings](docs/screenshots/settings-dark.png) | ![Browser2ONVIF Logs](docs/screenshots/logs-dark.png) |

## Features

- **Native macOS Dashboard (`WKWebView`):** Dark, Light, and System appearance sync, live updating camera thumbnails, click-to-expand live preview, one-click ONVIF/RTSP URL copy, start/stop/restart controls, searchable logs, and a menu bar icon.
- **Webpage, App Window & Display Capture:** Stream headless/visible Chrome webpages or any macOS app window or display via native `ScreenCaptureKit` (`b2o-screencap`) with automatic window re-matching and configurable FPS.
- **Per-camera resolution, frame rate & fit:** each camera's Edit dialog has *Stream quality* settings: 720p, 1080p, 1440p, 4K, 21:9 ultrawide (2560×1080, 3440×1440) or any custom size (320–4096 × 240–2160, rounded to even numbers), 1–30 fps (screen sources 5–30), and **Fit** (keeps the picture's shape, black bars) or **Stretch**. Resolution, frame rate, fit and overlays can be changed on a running camera (it restarts on its own). A visible Chrome window can be dragged to any size: the stream stays at the configured size and the picture is fitted into it. Cameras saved before this keep 1280×720 (10 fps webpage / 15 fps screen).
- **Auto-refresh (webpage cameras):** each webpage camera's Edit dialog has an *Auto-refresh* section for pages that occasionally stop updating. **Recover from crashes and hangs** (on by default) reloads the page when its renderer crashes ("Aw, Snap") or stops answering, and reopens the browser (in the window position you left it) if it closed; retries back off (now, 10 s, 30 s, 1 min, then every 5 minutes). **Reload when the picture freezes** (off; default 10 minutes) reloads when the page itself has not changed for that long: the clock overlay is ignored, only the page counts. **Reload on a timer** (off; default 60 minutes) reloads every N minutes. Reloads never restart the RTSP / ONVIF servers: the stream keeps serving the last picture. The camera card shows how often and why it auto-refreshed, and every refresh is written to the log. Works the same on macOS, Windows and Docker (headless Chromium); Mac window and display cameras have no page to reload.
- **Backup & restore:** export the cameras and settings to a versioned .json file (secrets left out unless you ask), import one with a preview and Merge or Replace, and roll back to any of the last 10 automatic backups. See [Backup & restore](#backup--restore-of-the-configuration).
- **Saved sign-in and page actions (webpage cameras):** each camera keeps its own persistent Chrome profile, with an **Open login window** button to sign in once (no passwords are stored by the app), and an opt-in ordered **After page load** list (click, scroll, wait, press key, hide, custom CSS) that runs after every load and refresh. See [Page actions and saved sign-in](#page-actions-and-saved-sign-in-webpage-cameras-optional).
- **Crop & zoom (webpage cameras, opt-in):** show just part of a page (the AirNav map, the Scanner player) scaled to the stream size: a rectangle you drag on a live preview, or a CSS selector that is looked up again after every load / refresh and falls back to the last region, plus a 1-4x page zoom and a new **Fill** fit. Chrome renders only the region, so it works the same on macOS, Windows and Docker. See [Crop & zoom](#crop--zoom-webpage-cameras-optional).
- **Hardware-Accelerated H.264:** Automatically uses Apple `h264_videotoolbox` for low CPU usage (every Apple Silicon Mac has it; the macOS ffmpeg is a minimal LGPL build without a software H.264 encoder). Windows uses NVENC / QuickSync / AMF and falls back to OpenH264 (`libx264` only in GPL development builds).
- **Automatic ONVIF & WS-Discovery:** Broadcasts each virtual camera over UDP 3702 (with per-IP rate limiting) so UniFi Protect and other NVRs discover it automatically.
- **Optional Dedicated LAN IPs:** Assigns each camera its own IP alias on your local subnet so multiple virtual cameras adopt cleanly side-by-side.
- **Diagnostics bundle:** Settings > Diagnostics & Support > **Download Diagnostics Bundle (.zip)** (or GET /api/diagnostics/export) builds a zip locally. Nothing is ever uploaded. It holds the newest ~5 MB of the app log (scrubbed of IPs, URLs, user names and secrets), system.json (version and build channel, OS and version, architecture, FFmpeg version, encoders, and each camera's state: running / offline / address lost, auto-refresh count, audio, Protect badge), a redacted config.json (scrubbed exactly like the logs: camera names become cam_1, cam_2, ...; IP addresses, URLs, host names, user names, passwords, tokens, API keys and webhook addresses are masked; ports, ids and on / off switches are kept) and a README.txt. It is meant to be safe to attach to a GitHub issue, but please look through it first. Keychain secrets and signing material are never included.
- **Offline alerts (opt-in):** Settings > Alerts sends a JSON webhook (Home Assistant friendly) when a camera goes offline, comes back, loses its dedicated address or keeps auto-refreshing; one alert per camera and event every 5 minutes at most. See [Offline alerts](#offline-alerts).
- **Dedicated address watchdog:** every 30 seconds the app checks that each dedicated camera address is still on its network interface (macOS can drop extra addresses during a network refresh, for example when Wi-Fi joins the same LAN). If one disappears the camera goes offline cleanly (RTSP and ONVIF closed, WS-Discovery goodbye sent) instead of advertising an unreachable address, and the card shows *Address lost — re-adding*. The app re-adds all missing addresses of that interface in one administrator prompt, at most once every 10 minutes (an unattended Mac shows *Address lost — reopen app* until you approve the prompt or reopen the app). As soon as the address is back, by any means, the camera comes back online by itself. Only the camera addresses the app owns are touched.
- **NVRs Tab (UniFi Protect, Blue Iris & Generic ONVIF/RTSP):** One tab with three sub-tabs for hooking your virtual cameras up to an NVR:
  - **UniFi Protect:** optional adoption check against your Protect console (credentials in the macOS Keychain, TOFU TLS pinning).
  - **Blue Iris:** log in to Blue Iris's live JSON API, automatically match your Browser2ONVIF cameras to Blue Iris cameras, store the Blue Iris password in the macOS Keychain, and copy per-camera, copy-ready Blue Iris setup details.
  - **Generic / Other NVRs:** one-click copy of each camera's **ONVIF** URL, **RTSP** `/live` URL, and **Snapshot** URL, plus copy-ready presets for **Frigate** (`config.yml` YAML), **Synology Surveillance Station**, **Scrypted**, **Home Assistant**, and **VLC / ffplay**.
- **Configurable ONVIF Camera Credentials:** One ONVIF user name and password for every camera, **default `admin` / `admin`** unless you change it in **Settings → ONVIF Camera Credentials**. A custom password is stored in the macOS Keychain, and an optional **Require ONVIF authentication** switch refuses unauthenticated ONVIF requests.
- **Built-in Software Updates:** Checks for new releases in the background shortly after launch and every 12 hours (GitHub Releases or a custom HTTPS `updates.json` feed), shows release notes in an in-app banner, and downloads the new `.dmg` with strict SHA-256 verification. Trigger a check anytime from **Settings → Software Updates** or the macOS menu bar (**Browser2ONVIF → Check for Updates…**).
- **Security & Privacy First:** Strict `127.0.0.1` UI server with 256-bit per-launch auth token, Host/Origin validation, `http://`/`https://` URL validation, Chrome DevTools locked to `127.0.0.1`, macOS Keychain storage via stdin, and Trust-On-First-Use (TOFU) TLS certificate pinning for UniFi Protect. See [SECURITY.md](SECURITY.md) for details.

## Quick Start: Adding Cameras

1. Open **Browser2ONVIF** and click **+ Add Camera**. Pick **Webpage**, **App Window** or **Display**, give it a name, and save.
2. Click **Start** on the camera (or **Start All**). Each running camera gets its own ONVIF URL, RTSP URL, and, by default, its own LAN IP address.
3. Add the camera to your NVR (see the **NVRs** tab and the UniFi Protect guide below). When your NVR asks for a login, use the **ONVIF user name and password: `admin` / `admin` by default** (see the next section).
4. **Be patient:** a newly added camera can take **a few minutes to show up in UniFi Protect** (and in other NVRs that rely on discovery). Keep the camera running; it does not need to be restarted.

## ONVIF Camera Credentials (default `admin` / `admin`)

> **The default ONVIF user name and password are `admin` / `admin` unless you edit them in Settings → ONVIF Camera Credentials.**

Use these when UniFi Protect, Blue Iris, Synology, Scrypted, Home Assistant, or any other ONVIF NVR asks for the camera's login.

- **Where to change them:** **Settings → ONVIF Camera Credentials**. Edit the **Username** and **Password**, then **Save Credentials**. **Reset to Default (admin / admin)** puts both back. Changes apply to running cameras immediately, with no restart.
- **Where the password lives:** a custom password is stored in the **macOS Keychain** (service `Browser2ONVIF`, account `onvif_password`). Only the user name and the switch below are kept in the settings file, and the password is never logged or shown again by the app. Setting the password to `admin` simply returns to the default.
- **NVR presets** (NVRs tab) show the configured user name. With the default password they show `admin / admin (default)`; with a custom password they show `<your ONVIF password>` instead of the real one.
- **Require ONVIF authentication** (off by default): off keeps NVRs that were adopted without a login working. On, every ONVIF request except the pre-login calls the ONVIF spec leaves open (`GetSystemDateAndTime`, `GetCapabilities`, `GetServices`, `GetServiceCapabilities`, `GetWsdlUrl`) and the snapshot URL must carry the user name and password (WS-UsernameToken or HTTP Basic), otherwise it gets `401` / `ter:NotAuthorized`. While it is off, a client that sends a different login is still allowed, but it is noted in the Logs. **The RTSP `/live` video stream itself is not password protected** by this setting.
- **Security note:** `admin` / `admin` is a well-known default. Anyone on your LAN who can reach a camera's ONVIF port could use it, so change the password and turn on **Require ONVIF authentication** if your network is shared.

## Setting Up UniFi Protect

Browser2ONVIF cameras are discovered and adopted by Protect like real ONVIF cameras. The optional connection below also lets Browser2ONVIF check which cameras your console already has.

**1. Create a dedicated Local-Only Admin on the console**

1. Open your UniFi console (UniFi OS) in a browser and go to **Admins & Users**.
2. Click **Add Admin**.
3. Enter a **user name** and a strong **password**, for example a user called `browser2onvif`.
4. Turn on **Restrict to Local Access Only**.
5. Give the account permission to manage **Protect** (for example a role with full **UniFi Protect** management).
6. Save it.

> This is a **local console account**, **not** a UI.com cloud sign-in. Do not use your Ubiquiti / UI.com account name, email address, or password here. That is a different login and will be rejected.

**2. Generate a UniFi Protect API key**

1. On the console, go to **Settings → Control Plane → Integrations**.
2. Create a new **API key**.
3. **Copy the full key immediately.** The console may not show it again; if you lose it, create a new one.

**3. Enter them in Browser2ONVIF**

1. In Browser2ONVIF open **NVRs → UniFi Protect**.
2. Enter the **Console IP** (for example `192.168.1.1`), the **Local Username**, the **Local Password**, and the **API Key**, then click **Save** and **Test Connection**.
3. The password and API key are stored in the **macOS Keychain**, never in the settings file. Leave a secret box blank to keep the saved one.
4. The console's self-signed HTTPS certificate is pinned the first time it is seen (use **Reset Pinned Certificate** only if you replaced the console).

**4. Adopt the cameras in Protect**

- Start your camera in Browser2ONVIF. When it appears in UniFi Protect as a third-party / ONVIF device, adopt it with the camera login **`admin` / `admin`** unless you changed it in **Settings → ONVIF Camera Credentials** (then enter the user name and password you saved there).
- **A newly added camera may take a few minutes to appear in UniFi Protect.** Leave it running and check back.

## Camera Audio (optional, per camera)

Turn on **Include audio** in a webpage camera's edit form to send that page's sound (for example a police-scanner
page) along with the video. It is **off by default**; cameras without it stream video only, exactly as before, and
their `cameras.json` entry is unchanged. **Audio gain** (-20 to +20 dB) boosts or lowers the captured sound.

- **Codec:** AAC-LC, 48 kHz mono, 64 kbps, as a second RTSP track (`track2`, RFC 3640) with RTCP sender reports for
  A/V sync. ONVIF advertises an AAC audio source and encoder in the profile. UniFi Protect records audio from
  third-party cameras only as AAC (G.711 is dropped); turn audio on for the camera in Protect after adopting it.
  Protect transcodes third-party audio, which costs the console a little CPU.
- **Protect's Stream Compatibility Mode** (camera settings, stream cog icon, added in Protect 6.x/7.x for third-party
  cameras): set it to **Improved** for cameras with audio on. Ubiquiti does not document exactly what it changes; reports
  say Improved makes Protect re-process the incoming stream instead of passing it through, which fixes third-party
  streams that do not play in Standard. Third-party audio is transcoded by Protect anyway, so Improved costs little.
  If the "Enable Audio" toggle is missing, re-adopt the camera after turning audio on here (Protect reads the ONVIF
  audio configuration at adoption). Video-only cameras can stay on Standard.
- **macOS (13 or later):** only that camera's Chrome is recorded (its process and its helper processes) with
  ScreenCaptureKit, covered by the **Screen Recording** permission the app already uses. No microphone permission,
  no virtual audio driver and no new entitlement. Chrome still plays the sound on the Mac's speakers.
- **Docker / headless Linux:** each camera's Chromium plays into its own PulseAudio null sink inside the container.
- **Windows:** not supported yet; the camera keeps streaming video and the form says so.
- If audio capture fails, the video keeps streaming; the camera card shows an amber **Audio** badge with the reason
  and the log says why. Audio retries on its own.

**Quick setup and check:**

1. In Browser2ONVIF, edit the camera, turn on **Include audio** and save. The camera card shows a purple **Audio**
   badge, and the log says `audio is streaming (AAC 48 kHz)`.
2. In UniFi Protect, open the camera's settings, set **Stream Compatibility Mode** to **Improved** and turn on its
   audio. If the audio toggle isn't there, remove the camera from Protect and adopt it again.
3. Check live view with sound, then play back a recording, and watch for a few minutes that the sound stays in step
   with the picture.
4. Only that camera's page should be heard. Sound from another camera or your own Chrome windows should not come
   through.

## Requirements

- macOS 12.3+ (Apple Silicon `arm64`) — ScreenCaptureKit window/display capture requires macOS 12.3+
- Google Chrome installed in `/Applications/Google Chrome.app` (for webpage cameras)
- Python 3 (standard library only — no third-party Python packages required)
- Xcode Command Line Tools (`clang`) to build from source
- `vendor/ffmpeg` (self-contained, LGPL-only; build it with `./scripts/build_ffmpeg_lgpl.sh`; excluded from git)

### First launch on macOS Sequoia and later

The beta `.dmg` is not notarized by Apple yet, and macOS Sequoia (15) and later no longer offer right-click → Open to bypass Gatekeeper. After dragging Browser2ONVIF to Applications:

1. Open Browser2ONVIF once. When macOS says it can't verify the app, click **Done** (not **Move to Trash**).
2. Go to **System Settings → Privacy & Security**, scroll down to the Security section and click **Open Anyway** next to Browser2ONVIF, then confirm with your password or Touch ID.

Or clear the download quarantine flag from Terminal:

```bash
xattr -dr com.apple.quarantine /Applications/Browser2ONVIF.app
```

You only need to do this once; in-app updates keep working afterwards. Apple Developer ID signing and notarization are on the [roadmap](#roadmap-code-signing), which should remove this step.

macOS builds are signed with a consistent Funnel Cloud Services certificate, so permissions such as Screen Recording persist across updates (re-grant them once after the first update that is signed this way). Apple notarization is still on the [roadmap](#roadmap-code-signing).

### Screen Recording "not granted" after updating (macOS alpha)

After updating an alpha build, App Window / Display cameras may report **"Screen Recording permission is not granted"** even though Browser2ONVIF is already toggled on in System Settings. Alpha builds before the Funnel Cloud Services signing certificate was introduced were ad-hoc signed, so each update got a new code signature (builds from this release on are signed with a consistent certificate, so this should not recur). macOS keeps the Screen Recording toggle tied to the old build's signature, and toggling it off and back on does not refresh it. To fix:

1. Quit Browser2ONVIF.
2. Open **System Settings → Privacy & Security → Screen & System Audio Recording**, select **Browser2ONVIF**, and click the **−** (minus) button to remove the stale entry (don't just toggle it off). Or run:

   ```bash
   tccutil reset ScreenCapture com.browser2onvif.app
   ```

3. Reopen Browser2ONVIF and grant Screen Recording again (or click **+** and add `/Applications/Browser2ONVIF.app`), then quit and reopen once more if macOS asks.

Webpage cameras don't need Screen Recording. Once builds are signed with an Apple Developer ID certificate, macOS will keep this permission across updates automatically.

## Building from Source

1. Build the bundled ffmpeg once (about 2 minutes; downloads the pinned FFmpeg source and checks its SHA-256). It is a minimal **LGPL** build with VideoToolbox and no Homebrew dependencies:

```bash
./scripts/build_ffmpeg_lgpl.sh        # writes vendor/ffmpeg
```

   `build_app.sh` refuses a GPL or dynamically linked ffmpeg (check: `./scripts/verify_ffmpeg_lgpl_macos.sh vendor/ffmpeg`). For a private local build only, `B2O_ALLOW_UNVERIFIED_FFMPEG=1` skips that check; never distribute such a build.
2. Build and install `Browser2ONVIF.app`:

```bash
./build_app.sh
```

Use `./build_app.sh --no-install` to build `Browser2ONVIF.app` in the project directory without copying it to `/Applications`.

## Crop & zoom (webpage cameras, optional)

Show just part of a page (for example the AirNav map or the Scanner player) scaled up to the stream size. Open a webpage camera, switch on **Crop & zoom** and choose how to pick the region. It is off by default and cameras without it behave exactly as before.

- **Rectangle:** `Left / Top / Width / Height` as a **percentage of the page viewport** (the saved values are fractions from 0 to 1: `x`, `y`, `w`, `h`). Percentages keep working if you change the stream resolution. **Pick region...** shows the page as the running camera sees it and lets you drag a rectangle (start the camera first); **Whole page** resets the fields.
- **CSS selector:** type a selector such as `#map` or `.player video`. The element's box is looked up again right after every page load and auto-refresh and then every 10 seconds (every 2 seconds until it is found). If the element goes missing, the **last region found** stays in use, and before the first hit the rectangle fields are the fallback. Only the visible part of the element is used (the page is not scrolled for you); the camera card note says whether the selector is currently found.
- **Zoom (1x to 4x):** a page scale like a browser's Ctrl-plus: the page is laid out in a viewport 1/zoom as large and drawn zoom times bigger, so text and controls get bigger. The rectangle fractions then refer to the zoomed view.
- **Fit / Stretch / Fill:** when the region has another shape than the stream, **Fit** adds black bars (the whole region stays visible), **Stretch** stretches it, and the new **Fill (trim the edges)** crops the region around its centre to the stream's shape so there are no bars. Fill is for webpage cameras only.

How it works: Chrome itself renders only the cropped region (a DevTools screenshot `clip` at the right scale, so a small region is drawn sharply instead of enlarged afterwards). The same capture path is used on macOS, Windows and Docker. The cropped picture is what the encoder, the overlays, the snapshots and the frozen-picture auto-refresh check see; clocks and logos are drawn on the cropped picture. Screen / window sources have no crop.

Saving a camera is the only thing that writes the settings (`crop` in the camera's `cameras.json` entry, only when the switch is on). Editing the crop or zoom of a running camera applies without restarting it when the stream already scales (visible-window cameras, or one that already had a crop); otherwise the camera restarts on its own, as for a resolution change.

## Page actions and saved sign-in (webpage cameras, optional)

### Staying signed in

Every webpage camera has its own Chrome profile (cookies, local storage) in the app's data folder, in `profiles/<camera id>` (macOS: `~/Library/Application Support/Browser2ONVIF`, Windows: the app's data folder, Docker: the `/data` volume). Nothing about it is stored in `cameras.json`, and **no site passwords are ever stored by Browser2ONVIF**. The profile is kept across restarts, auto-refresh relaunches and app updates, and is deleted only when you delete the camera. Chrome is also asked to quit cleanly (not killed) so its cookies reach the disk, and it is started with a fixed cookie-store key (`--password-store=basic --use-mock-keychain`), so a new build or a re-signed app can still read the cookies and macOS never shows a Keychain prompt.

To sign in once, open the camera and press **Open login window**. The camera stops, a normal Chrome window opens on the camera's profile at its URL, you sign in, then close the window (or press **Close login window**). A camera that was running starts again by itself. The camera is stopped meanwhile because Chrome allows only one process per profile. Caveat: a site that sets a *session* cookie (no expiry date) may sign you out when Chrome closes; that is the site's choice. Choose "keep me signed in" if the site offers it.

### Signing in on Docker

A container has no screen, so **Open login window is not available there**. There is no built-in remote desktop (noVNC) in the image. A workaround that needs no extra software: run the container with `network_mode: host` (or publish nothing and use `docker exec`), forward the camera's DevTools port from the Docker host to your computer (`ssh -L 9300:127.0.0.1:9300 <docker-host>`; the first camera uses 9300, the next 9301, and so on; the port is bound to 127.0.0.1 inside the container's network), open `chrome://inspect` in Chrome, add `localhost:9300` under *Configure*, press **inspect** on the page and sign in through the DevTools screencast. This is untested here and clumsy; the cookies land in the camera's profile in `/data` as usual. Otherwise: use a site with an API token / basic-auth URL, or sign in with the macOS / Windows app.

### Page actions: "After page load"

Open a webpage camera and add steps under **After page load**. They run in order after the page loads and after every auto-refresh (and again if the page reloads itself), for things like closing a cookie banner, scrolling to a panel or hiding an advert. Off by default; a camera with an empty list behaves exactly as before.

| Step | What it does |
| --- | --- |
| **Click** | Waits up to its timeout (default 5 s, 0.5 to 20 s) for a CSS selector to be visible, then clicks its centre with a real mouse event |
| **Scroll** | Scrolls a CSS selector into the middle of the view, or to `x` / `y` pixels |
| **Wait** | Pauses 0.1 to 30 s (the video keeps streaming) |
| **Press key** | Sends one key: `Enter Escape Tab Space Backspace`, the arrow / `Home End PageUp PageDown` keys, or a single letter or digit |
| **Hide element** | Sets `display:none` on everything matching a CSS selector |
| **Custom CSS** | Injects a style sheet (up to 4000 characters) |

Limits and safety: up to 20 steps; no JavaScript of your own (only the click / scroll / hide helpers above run in the page, built from the validated fields); each step has a timeout, a step that cannot be done (selector not found, no answer from Chrome) is logged and skipped and the next one runs; the whole run is capped at 90 seconds; steps run a little at a time between frames, so capture never waits for them. Hidden elements and injected CSS belong to the page, so a refresh starts clean and the steps run again.

Order with the crop: the steps run first and the crop selector is looked up again afterwards, so a selector crop sees the final layout (for example after a banner is gone). Frozen-picture auto-refresh reloads the page and the steps run again.

Saving a camera is the only thing that writes the settings (`actions` in its `cameras.json` entry, only when there is at least one step). Editing the steps of a running camera applies without a restart. Diagnostics bundles list only the step types, never selectors or CSS.

## Backup & restore of the configuration

**Settings → Backup & restore** moves your cameras and settings to another computer, or brings back an earlier state.

- **Export configuration (.json)** downloads `browser2onvif-config-YYYYMMDD-HHMMSS.json` (in the macOS app window it is saved to Downloads). The file has a `format`, a `schema_version` (now 1), the `app_version` and an `exported_at` time (UTC), plus every camera (as stored in `cameras.json`, including crop, overlays, page actions and pinned addresses) and the global settings: start cameras on open, update-check choices, the UniFi Protect console address and username, and the Blue Iris server, username and HTTPS choices, plus the offline-alert options.
- **Secrets are left out by default.** The only secret kept in `cameras.json` is the offline-alert webhook address; tick **Include secrets** to export it (keep that file private). Never exported: passwords and API keys (Keychain / Credential Manager / Docker `secrets.json`), website sign-ins (Chrome profiles), signing material, overlay image files, and settings that belong to one computer (open at login, the ONVIF login and the "password saved" markers). Webpage addresses are exported as they are, so check them for tokens before sharing a file.
- **Import configuration...** reads a file you pick (an export, or a `cameras.json` / backup copy) and shows a **preview** before anything changes: cameras added, replaced (with the changed fields) or removed, settings changed (the webhook shown as "(hidden)"), skipped entries with the reason, address / port conflicts, and which running cameras will restart or stop. Choose **Merge** (add and update cameras by id, keep the rest) or **Replace** (the camera list becomes the file's list), then **Apply** and confirm. Every camera goes through the same validation as the camera form; invalid entries are skipped, never half-imported. Settings in the file replace the current ones key by key in both modes; a secret the file does not have (webhook, passwords) is kept.
- **Conflicts are reported, not hidden:** if an imported camera's pinned address is already pinned by another camera, the import keeps the existing camera's pin and drops the imported one, so that camera picks a free address when it next starts. In Docker, where ports follow the camera list order (8100+ / 8600+), a camera whose ports would move is listed so you can update the NVR. The import itself never adds or removes an address on the network.
- **Running cameras:** a replaced camera restarts on its own (in place, same address and ports, when only the stream settings changed; otherwise a clean stop and start). A removed camera is stopped. Added cameras are not started until you start them. Removed cameras keep their Chrome profile, so restoring them later keeps their sign-in.
- **Automatic backups:** every time you save a change (camera add / edit / delete, settings), the previous `cameras.json` is first copied next to it as `cameras.backup-YYYYMMDD-HHMMSS.json` (0600; an identical copy is not made twice). An import or restore always writes one first as well. Only the newest **10** are kept, counting both kinds. Automatic changes the app makes itself (pinning a camera's address) do not create backups.
- **Restore a backup...** lists those copies (time, camera count, names). **Preview restore** opens the same preview (Replace by default) and **Apply** asks to confirm.

The files live in the app's data folder: macOS `~/Library/Application Support/Browser2ONVIF`, Windows the app's data folder, Docker the `/data` volume.

## Offline alerts

Browser2ONVIF can tell you when a camera needs attention. **Settings > Alerts** is off by default. Turn it on, paste a webhook address (a Home Assistant webhook works directly), press **Save**, then **Send test alert** to check the connection. Nothing is written to your settings file until you press Save.

An alert is one JSON `POST` with these fields:

```json
{
  "event": "camera_offline",
  "camera": "Scanner",
  "camera_id": "04e45a1d-478c-40f5-aed7-f2e8da6d9cda",
  "reason": "Address lost — re-adding",
  "reason_code": "address_lost",
  "timestamp": "2026-12-13T21:05:07-05:00",
  "app_version": "2.0.0-alpha.14",
  "host": "wall-mac.local"
}
```

| `event` | When it is sent |
| --- | --- |
| `camera_offline` | A camera went offline for any reason (`reason_code`: `permission_missing`, `address_lost` or `capture_failure`) |
| `camera_online` | The camera is streaming again. Sent only if its offline alert was sent |
| `address_lost` | The camera's dedicated IP address disappeared from its network interface (the camera also sends `camera_offline`) |
| `refresh_storm` | The camera auto-refreshed 3 or more times within 30 minutes (both numbers are configurable in Settings) |
| `test` | You pressed **Send test alert** |

Flap protection: at most one alert per camera per event type every 5 minutes. Sending happens in the background with a 5 second timeout and one retry; a failure is written to the log (never with the address) and never affects a camera. The webhook address is stored with your other settings and is left out of diagnostics bundles. Redirects are not followed, and an `https://` address needs a certificate your Mac trusts (use `http://` for a local Home Assistant with a self-signed certificate).

### Home Assistant example

In Home Assistant, create an automation with a webhook trigger and a phone notification (replace `notify.mobile_app_your_phone` with your phone's notify service). The webhook address to paste into Browser2ONVIF is `http://<home-assistant-ip>:8123/api/webhook/b2o-camera-alert`.

```yaml
alias: Browser2ONVIF camera alert
trigger:
  - platform: webhook
    webhook_id: b2o-camera-alert
    allowed_methods: [POST]
    local_only: true
action:
  - service: notify.mobile_app_your_phone
    data:
      title: "Camera {{ trigger.json.event | replace('_', ' ') }}"
      message: "{{ trigger.json.camera }}: {{ trigger.json.reason }} ({{ trigger.json.host }}, {{ trigger.json.timestamp }})"
```

Use a long, random `webhook_id` (it acts as the password), and add a `condition` on `trigger.json.event` (for example only `camera_offline` and `refresh_storm`) if you want fewer notifications.

## Building a .dmg Installer

`build_dmg.sh` packages `Browser2ONVIF.app` into a compressed, drag-to-Applications disk image using only built-in macOS tools (`hdiutil`, `osascript`, `ditto`, `codesign`, `xcrun notarytool`, `shasum`):

```bash
./build_dmg.sh
```

This builds a fresh app (`build_app.sh --no-install`) and writes `dist/Browser2ONVIF-<version>-macOS.dmg` and a matching `.dmg.sha256` checksum. The version comes from `--version` (forwarded to `build_app.sh`), otherwise the app's `B2OVersion` (full semver such as `2.0.0-alpha.4`) or `CFBundleShortVersionString`. macOS requires `CFBundleShortVersionString` / `CFBundleVersion` to be numeric (`2.0.0`), so `build_app.sh --version 2.0.0-alpha.4` (or `B2O_VERSION=2.0.0-alpha.4`) stamps the numeric part there and the full version into the custom `B2OVersion` key, which the updater reads first. The `dist/` folder and `*.dmg` files are git-ignored.

| Option | Purpose |
| --- | --- |
| `--app <path>` | Package an existing `Browser2ONVIF.app` (for example `/Applications/Browser2ONVIF.app`) instead of building a new one |
| `--no-finder-layout` | Skip the Finder (AppleScript) window layout. Use over SSH / CI or when you don't want a macOS Automation prompt; the .dmg still works, just without the custom icon arrangement |
| `--sign <identity>` | Sign the app and .dmg with a Developer ID Application identity (hardened runtime + secure timestamp). Env: `CODESIGN_IDENTITY` |
| `--notarize [profile]` | Submit the signed .dmg to Apple notarization and staple the ticket, using a `notarytool` keychain profile (create one with `xcrun notarytool store-credentials <profile>`). Env: `NOTARY_PROFILE` |

Other options: `--skip-app-build`, `--version <ver>`, `--out <dir>`, `--entitlements <plist>`, and `--help`. Example:

```bash
./build_dmg.sh --app /Applications/Browser2ONVIF.app --no-finder-layout
CODESIGN_IDENTITY="Developer ID Application: <Name> (<TEAMID>)" NOTARY_PROFILE=<profile> ./build_dmg.sh
```

### Expiring test builds (alpha / beta) vs. release builds

By default a build is a **release** build and **never expires**. For test builds you hand to testers, opt in with `--channel` (the same flags work on `build_app.sh`):

```bash
./build_dmg.sh                                  # release: never expires (this is what you run on your own Mac)
./build_dmg.sh --channel beta                   # beta: expires 60 days after the build date
./build_dmg.sh --channel alpha                  # alpha: expires 30 days after the build date
./build_dmg.sh --channel beta --expires-days 14 # custom lifetime in days (0 = never expires)
```

Beta and alpha disk images are named `Browser2ONVIF-<version>-beta-macOS.dmg` / `Browser2ONVIF-<version>-alpha-macOS.dmg`; release images keep `Browser2ONVIF-<version>-macOS.dmg`. With `--app` or `--skip-app-build`, the copy of the app inside the disk image is stamped (before signing) and your original app is left untouched.

The build date and expiry are written to the app's `Info.plist` (`B2OBuildChannel`, `B2OBuildDate`, `B2OExpiresAt`, all UTC). Seven days before the expiry the app shows a **Check for Updates** banner. After it expires, the app will not start cameras (and skips auto-start at launch) and shows a friendly "this build has expired" screen. Saved cameras and settings (`cameras.json`) are never changed, and **Settings → Software Updates** and **Check for Updates** keep working so a tester can grab the newer build. **Settings → Software Updates** also shows the build channel and expiry date. `GET /api/build-info` (same per-launch token as the rest of the API) returns the details.

The Retina installer background is generated by `scripts/generate_dmg_bg.py` into `assets/dmg_background.png` and `assets/dmg_background@2x.png`.

## Software Updates

Browser2ONVIF includes a built-in, dependency-free update checker (`updater.py`):

- **Background check:** shortly after launch and then every 12 hours (toggle in **Settings → Software Updates**), against GitHub Releases (the public, unauthenticated API: the release marked **Latest**) or an optional custom HTTPS `updates.json` feed. Turn on **Include pre-releases** to also be offered alpha / beta releases (the highest version wins; `2.0.0-alpha.13 < 2.0.0-alpha.14 < 2.0.0-beta.1 < 2.0.0`). A non-intrusive banner says "Version X is available" with the installer name (`.dmg` on macOS, setup `.exe` on Windows) or the Docker image tag, and links to the release page. Nothing is downloaded or installed until you ask, and **Skip This Version** hides the banner until a newer release appears. Network errors, timeouts and GitHub rate limits (403/429, honouring `Retry-After`) are handled quietly in the background with a back-off and logged once; they never block the UI or touch cameras. Checking never writes your settings file; only saving a setting does. Automatic checks are off by default in Docker / headless Linux; `B2O_UPDATE_CHECK=1` (or `0`) sets the default when you have not saved a choice.
- **Manual check:** **Settings → Software Updates → Check for Updates**, or the macOS menu bar item **Browser2ONVIF → Check for Updates…**.
- **Release notes & control:** a dismissible in-app banner and release-notes dialog with download progress and **Skip This Version**.
- **Verified downloads:** HTTPS-only with TLS verification; the `.dmg` is saved to `~/Downloads` and checked against its published `.dmg.sha256` — mismatched downloads are deleted automatically.

## Architecture

| Component | Role |
| --- | --- |
| `macos_shell/main.m` | Native Objective-C AppKit shell (`WKWebView`, menu bar item, macOS appearance sync, `WKNavigationDelegate`) |
| `macos_shell/screen_capture.m` | Native Objective-C `ScreenCaptureKit` helper (`b2o-screencap`) for macOS window & display capture |
| `ui_server.py` | Localhost HTTP/SSE API server (`127.0.0.1`, random port, per-launch auth token) |
| `ui/` | Dashboard web UI (`index.html`, `styles.css`, `app.js`, `icon.png`) |
| `app_core.py` | Atomic `0600` config (`~/Library/Application Support/Browser2ONVIF/cameras.json`), logging, and Login Item management |
| `camera.py` & `cdp.py` | Chrome CDP & `b2o-screencap` capture runtimes and `ffmpeg` VideoToolbox pipeline |
| `onvif_server.py`, `rtsp_server.py`, `discovery.py` | Hardened ONVIF SOAP service, RTSP streaming server, and rate-limited WS-Discovery responder |
| `netutil.py` | Dedicated LAN IP alias management |
| `config_backup.py` | Configuration export (versioned, secrets opt-in), import validation, the merge / replace preview with address and port conflicts, and the rolling `cameras.backup-*.json` copies |
| `page_actions.py` | Opt-in per-camera "After page load" steps (validation, a tick-based runner with timeouts, the click / scroll / hide / CSS / key DevTools scripts) |
| `crop.py` | Opt-in per-camera crop / zoom for webpage cameras (fractions, selector look-up with fallback, DevTools clip / viewport parameters) |
| `alerts.py` | Opt-in offline alerts (webhook POST on offline / back online / address lost / refresh storm, debounced, background sender) |
| `alias_watchdog.py` | Dedicated address watchdog (detects a vanished camera IP, goes offline, re-adds once per 10 minutes, recovers) |
| `unifi.py` | Optional UniFi Protect adoption check with macOS Keychain & TOFU TLS cert pinning |
| `onvif_credentials.py` | ONVIF user name / password (default `admin` / `admin`, custom password in Keychain), WS-UsernameToken and HTTP Basic verification, and the "Require ONVIF authentication" policy |
| `nvr_integrations.py` | Blue Iris JSON API client (login, camera matching, Keychain credentials) and the generic NVR connection-detail/preset generator |
| `updater.py` | Built-in update checker (background check every 12 hours, GitHub Releases / HTTPS feed, SHA-256 verified `.dmg` downloads) |
| `build_expiry.py` | Opt-in alpha / beta build expiry (reads the `B2O*` keys in `Info.plist`; blocks starting cameras once expired, never touches `cameras.json`) |
| `build_dmg.sh`, `scripts/generate_dmg_bg.py` | Drag-to-install .dmg packaging and its Retina background art |

## Roadmap: code signing

Signed builds are planned for every platform. There's no release date yet, and the steps above stay in place until each one ships.

- **macOS:** Apple Developer ID signing plus Apple notarization. This should remove the Gatekeeper "unidentified developer" / **Open Anyway** step on first launch and let macOS keep permissions such as Screen Recording across updates, so you see fewer security prompts and approvals.
- **Windows:** Authenticode code signing for the installer and `Browser2ONVIF.exe`. This should reduce or remove SmartScreen "Windows protected your PC" / unknown publisher warnings.
- **Docker:** signed container images (for example cosign / Sigstore with build provenance) so you can verify the image you pull really came from this project. Docker has no OS prompts, so this is about verification and trust rather than fewer approvals.

## License

Proprietary — All Rights Reserved. See [LICENSE](LICENSE). Browser2ONVIF is free to use for alpha and beta builds; pricing and licensing for 2.0 release builds will be announced separately.


## Windows 10/11 (Beta, not yet tested beyond basic checks)

The same Python engine and web UI run on Windows through a small adapter layer (`platform_compat.py` + `platform_win.py`). macOS behaviour is unchanged.

| | macOS | Windows |
|---|---|---|
| Settings & logs | ``/Library/Application Support/Browser2ONVIF`, ``/Library/Logs/Browser2ONVIF` | `%LOCALAPPDATA%\Browser2ONVIF`, `%LOCALAPPDATA%\Browser2ONVIF\Logs` |
| Secrets | Keychain | Credential Manager (`Browser2ONVIF:<account>`) |
| Hardware H.264 | `h264_videotoolbox` | `h264_nvenc` -> `h264_qsv` -> `h264_amf` (each probed), then OpenH264 (`libopenh264`, part of the LGPL ffmpeg build; `libx264` only in GPL development builds) |
| Webpage capture | Google Chrome | Google Chrome, Microsoft Edge or Chromium |
| Window / Display capture | ScreenCaptureKit helper | ffmpeg `ddagrab` (displays) / `gdigrab` (windows, or displays as a fallback) |
| Dedicated camera IPs | `ifconfig` alias (admin prompt) | `netsh` (app must run as administrator; otherwise cameras share the PC's IP on their own ONVIF/RTSP ports) |
| Open at login | LaunchAgent | `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` |
| Build stamp | `Info.plist` | `build_info.json` next to `Browser2ONVIF.exe` |
| Installer | `.dmg` | `Browser2ONVIF-<ver>[-beta or -alpha]-Windows-Setup.exe` (Inno Setup) |

Build on Windows (Python 3.10+; PyInstaller, Pillow, a pinned and SHA-256-verified LGPL ffmpeg and Inno Setup are fetched automatically):

```powershell
powershell -ExecutionPolicy Bypass -File windows\build_win.ps1 -Channel beta
```

The installer offers a desktop shortcut, Open at sign-in, Windows Firewall rules (UDP 3702 discovery, TCP 8100-8199 ONVIF, TCP 8600-8699 RTSP) for every network profile, including Public, which Windows picks for new networks and an optional "always run as administrator" switch for dedicated camera IPs. The ONVIF login is still `admin` / `admin` unless you change it in Settings. If SmartScreen shows "Windows protected your PC", click **More info → Run anyway**; Authenticode code signing is on the [roadmap](#roadmap-code-signing) to reduce these warnings.

GitHub Actions (`.github/workflows/build-release.yml`) runs every test suite, then builds the macOS `.dmg` and the Windows `Setup.exe` (with `.sha256` files) from the same commit. Pushing a `v*` tag also creates a draft GitHub Release with both installers.

## Docker (Beta, not yet tested beyond basic checks)

Browser2ONVIF also runs as a headless container for Unraid, Proxmox, Synology and other Linux hosts
(`linux/amd64` and `linux/arm64`). Docker mode captures **webpages only** (headless Chromium); App Window and Display
cameras need the macOS or Windows app.

```bash
docker compose up -d                                   # bridge + ports: Frigate, Blue Iris, Home Assistant
docker compose --profile macvlan up -d                 # own LAN IP per container: UniFi Protect
docker compose exec browser2onvif cat /data/ui-token   # then open http://<docker-host-ip>:8090/?token=<token>
```

* **UniFi Protect** wants one IP per camera: run one container per Protect camera on a macvlan network (Unraid: br0
  with a fixed IP). **Frigate / Blue Iris / generic NVRs**: one container, cameras on ports 8600+ (RTSP) and 8100+ (ONVIF).
* The web UI listens on the LAN (port 8090) only in Docker and always needs the access token (`B2O_UI_TOKEN` or
  `/data/ui-token`), optionally plus a password (`B2O_UI_PASSWORD`). The macOS and Windows apps stay bound to 127.0.0.1.
* Settings, logs, Chromium profiles and secrets (0600 `secrets.json`) live in the `/data` volume.
* GPU encoding: pass `/dev/dri` (Intel / AMD VA-API) or use the NVIDIA runtime; without a GPU it falls back to software H.264.
* Signed images (cosign / Sigstore with provenance) are on the [roadmap](#roadmap-code-signing) so you can verify the image.

### Unraid (3 steps)

1. Copy [`unraid/browser2onvif.xml`](unraid/browser2onvif.xml) to `/boot/config/plugins/dockerMan/templates-user/my-Browser2ONVIF.xml` on the Unraid flash drive
   (`curl -fsSL https://raw.githubusercontent.com/funnelcloudservices/browser2onvif/main/unraid/browser2onvif.xml -o /boot/config/plugins/dockerMan/templates-user/my-Browser2ONVIF.xml`).
   Or skip the template and fill in `ghcr.io/funnelcloudservices/browser2onvif:beta` directly in **Add Container**.
2. **Docker** -> **Add Container** -> choose the **Browser2ONVIF** template. For **UniFi Protect** set Network Type to **Custom: br0** with a fixed IP (one container per camera); for Frigate / Blue Iris keep Bridge and set *Advertise IP* to the Unraid server's IP.
3. **Apply**, open the WebUI, and enter the token from `/mnt/user/appdata/browser2onvif/ui-token`.

Full guide with Unraid steps, every environment variable and GPU passthrough: [docs/DOCKER.md](docs/DOCKER.md).

## Bare-Metal Linux

Run Browser2ONVIF directly on plain Linux without Docker (Debian/Ubuntu, Fedora/RHEL/Rocky/Alma, and Arch on `x86_64` and `aarch64`). Like Docker mode, bare-metal Linux captures **webpages only** using headless Chromium.

```bash
curl -fsSL https://raw.githubusercontent.com/funnelcloudservices/browser2onvif/main/install.sh | sudo bash
```

The installer sets up a dedicated `browser2onvif` system user, installs system dependencies (Python 3, Chromium, FFmpeg, `procps`, fonts, and optional PulseAudio / VA-API drivers), creates an isolated Python venv in `/opt/browser2onvif`, stores persistent config and data in `/var/lib/browser2onvif`, and enables a `systemd` service.

After installation:

```bash
sudo cat /var/lib/browser2onvif/ui-token     # Web UI access token (open http://<host-ip>:8090/)
sudo systemctl status browser2onvif          # service status
sudo journalctl -u browser2onvif -f          # live logs
```

* **Configuration:** edit `/etc/browser2onvif/browser2onvif.env` (supports the same `B2O_*` variables documented in [docs/DOCKER.md](docs/DOCKER.md)) and run `sudo systemctl restart browser2onvif`.
* **Upgrade:** re-run the same one-liner — existing `cameras.json`, `secrets.json`, `ui-token`, and `browser2onvif.env` are preserved.
* **Options:** pass flags with `bash -s --`, e.g. `--port 8095`, `--ref v2.0.0-beta.2`, `--dry-run`, or `--no-service`.
* **Uninstall:**
  ```bash
  # Remove app and service, preserving /var/lib/browser2onvif and /etc/browser2onvif:
  curl -fsSL https://raw.githubusercontent.com/funnelcloudservices/browser2onvif/main/install.sh | sudo bash -s -- --uninstall

  # Remove everything including data, config, and the browser2onvif user:
  curl -fsSL https://raw.githubusercontent.com/funnelcloudservices/browser2onvif/main/install.sh | sudo bash -s -- --uninstall --purge
  ```

### Verifying the installer & release assets

If you prefer not to pipe `main` straight into `sudo bash`:

* **Preview without `sudo` (`--dry-run`):** prints every package, path, and `systemd` change without touching the system:
  ```bash
  curl -fsSL https://raw.githubusercontent.com/funnelcloudservices/browser2onvif/main/install.sh | bash -s -- --dry-run
  ```
* **Download from a GitHub Release, verify SHA-256 + GitHub Build Provenance (Sigstore), inspect, and install pinned to that tag:**
  ```bash
  TAG="v2.0.0-beta.3"   # replace with the release tag you want
  BASE="https://github.com/funnelcloudservices/browser2onvif/releases/download/${TAG}"
  curl -fsSLO "${BASE}/install.sh"
  curl -fsSLO "${BASE}/install.sh.sha256"

  # 1. Verify the SHA-256 checksum
  sha256sum -c install.sh.sha256

  # 2. Verify cryptographic build provenance from this repo's CI (requires GitHub CLI `gh`)
  gh attestation verify install.sh -R funnelcloudservices/browser2onvif

  # 3. Inspect and run pinned to the same tag
  less install.sh
  sudo bash install.sh --ref "${TAG}"
  ```

Every release starting after `v2.0.0-beta.2` also ships `.sha256` checksums and GitHub Build Provenance attestations for the macOS `.dmg` and Windows `Setup.exe` installers — verify any downloaded release file with `gh attestation verify <file> -R funnelcloudservices/browser2onvif`.

## Licenses and third-party notices

Browser2ONVIF is proprietary software (free for alpha and beta builds; see [LICENSE](LICENSE)). It ships FFmpeg as a separate **LGPL** executable
(no GPL or nonfree parts) plus a few other open-source pieces; their licenses, versions, checksums and source locations are listed in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) and copied into each app under `licenses/`.
