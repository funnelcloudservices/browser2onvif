# Security Policy

## Reporting a vulnerability

Please report security problems privately, not in a public issue. Use GitHub's
**Security > Report a vulnerability** form on this repository. Include the app
version, macOS version, and steps to reproduce. You will get an answer as soon
as the maintainer can look at it; please allow a reasonable time to fix before
disclosing.

## What Browser2ONVIF exposes

Read this before running it on a network you do not fully trust.

**On your Mac only (loopback)**
- The control UI is served on `127.0.0.1` on a random port, protected by a fresh
  256-bit token created at every launch. Requests must carry a loopback `Host`
  header and a same-origin `Origin`; `Origin: null` and cross-site requests are
  refused. The window can only navigate to that local address.
- Each webpage camera runs in its own Chrome profile with DevTools on a loopback
  port. Chrome is started **without** `--remote-allow-origins=*`, so web pages
  cannot open its DevTools socket.

**On your local network (LAN) - unauthenticated by default**
- Every camera publishes an ONVIF service, an RTSP stream and a JPEG snapshot URL
  on the computer's LAN address (or a dedicated alias address). **These are open
  by default**: the ONVIF login defaults to `admin` / `admin` and is not enforced
  until you turn on **Require ONVIF authentication**, so NVRs that were adopted
  without a login keep working. Anyone on the same network segment can view
  whatever the page or window shows.
- Do not point a camera at a page that shows private information (email,
  banking, a logged-in admin console) unless the network is trusted and
  isolated from guests and IoT devices.
- WS-Discovery (UDP 3702) only answers private/link-local sources and is
  rate-limited per source. ONVIF and RTSP cap request sizes, concurrent
  connections and idle time.
- ONVIF authentication is optional: set your own password in **Settings ->
  ONVIF Camera Credentials** and turn on **Require ONVIF authentication** to
  refuse ONVIF and snapshot requests without valid credentials. A few pre-login
  calls the ONVIF spec leaves open (such as GetSystemDateAndTime) still answer.
  The RTSP `/live` stream has no password; use VLANs or firewall rules to limit
  who can reach the camera addresses.

**Secrets and data**
- UniFi, Blue Iris and custom ONVIF passwords and API keys are stored only in the
  macOS Keychain (service `Browser2ONVIF`, passed to the `security` tool on
  stdin, never on a command line), in Windows Credential Manager
  (`Browser2ONVIF:<account>`), or on Docker / Linux in `secrets.json` inside the
  data volume (folder 0700, file 0600, not encrypted at rest). `cameras.json` holds no secrets and is written atomically with
  mode 0600. A damaged `cameras.json` is kept as `cameras.json.corrupt.<time>`.
- The UniFi console is only contacted over `https://`, redirects are refused, and its
  self-signed certificate is pinned on first use
  (`~/Library/Application Support/Browser2ONVIF/unifi_cert_pin.json`). If the
  certificate changes, nothing is sent until you choose **Reset Pinned Certificate**.
- Chrome profiles (cookies and logins of pages you log into) live in
  `~/Library/Application Support/Browser2ONVIF/profiles/<camera id>` and are
  deleted when you remove the camera.
- Logs (`~/Library/Logs/Browser2ONVIF/browser2onvif.log`, 0600, rotated at 5 MB)
  contain camera names, LAN addresses and client IPs, but never page URLs,
  tokens, passwords or API keys. Review logs before sharing them.

**Privileges and permissions**
- Dedicated camera addresses need an administrator prompt (a fixed set of
  `ifconfig`/`route`/`arp` commands with absolute paths and validated
  arguments). Removing a camera or quitting removes the addresses again.
- App Window and Display cameras need macOS Screen Recording permission and
  capture only the window or display you choose.
- The bundled ffmpeg is not signed by a Developer ID in development builds.
  Release builds should be Developer ID signed and notarized.

## Supported versions

Only the latest release receives security fixes.
