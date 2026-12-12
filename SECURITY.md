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
  on the Mac's LAN address (or a dedicated alias address). **These have no
  username or password by default**, because UniFi Protect and most NVRs adopt
  ONVIF cameras without one. Anyone on the same network segment can view
  whatever the page or window shows.
- Do not point a camera at a page that shows private information (email,
  banking, a logged-in admin console) unless the network is trusted and
  isolated from guests and IoT devices.
- WS-Discovery (UDP 3702) only answers private/link-local sources and is
  rate-limited per source. ONVIF and RTSP cap request sizes, concurrent
  connections and idle time.
- Optional ONVIF/RTSP authentication is not implemented yet. Until then, use
  VLANs or firewall rules to limit who can reach the camera addresses.

**Secrets and data**
- UniFi passwords and API keys are stored only in the macOS Keychain (service
  `Browser2ONVIF`) and are passed to the `security` tool on stdin, never on a
  command line. `cameras.json` holds no secrets and is written atomically with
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
