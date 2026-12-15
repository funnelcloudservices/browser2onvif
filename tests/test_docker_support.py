#!/usr/bin/env python3
"""Docker / headless Linux support tests (run anywhere; no Docker needed).

Covers platform_compat.is_docker() / linux_runtime() / data paths, the 0600 file secret store, the web UI bind rules
(Docker may listen on the LAN; macOS / Windows stay strictly 127.0.0.1), the Docker token / Basic auth / Host guard /
throttle, /api/health, Chromium discovery + flags on Linux, Linux encoder selection (h264_vaapi -> h264_nvenc ->
libx264 / libopenh264), webpage-only mode, no host IP aliases, the headless entrypoint with a graceful SIGTERM, and
static checks of Dockerfile, docker-compose.yml, .dockerignore and the GitHub Actions Docker jobs.

    python3 tests/test_docker_support.py
"""
import base64, http.client, json, os, signal, socket, stat, subprocess, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="b2o-docker-")
os.environ["HOME"] = TMP
for name in [k for k in os.environ if k.startswith("B2O_")]:
    del os.environ[name]
sys.path.insert(0, ROOT)

import platform_compat  # noqa: E402
import camera, netutil, secret_store, ui_server, unifi, updater, build_expiry  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402

results = []


def ok(cond, label):
    results.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + label, flush=True)


def section(name):
    print("== " + name, flush=True)


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as handle:
        return handle.read()


class Env:
    """Set environment variables (None deletes) and platform overrides for a block."""
    def __init__(self, override=None, docker=None, headless=False, **env):
        self.env, self.override, self.docker, self.headless = env, override, docker, headless

    def __enter__(self):
        self.saved = {k: os.environ.get(k) for k in self.env}
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.prev = (platform_compat.OVERRIDE, platform_compat.DOCKER_OVERRIDE, platform_compat.HEADLESS)
        platform_compat.OVERRIDE, platform_compat.DOCKER_OVERRIDE, platform_compat.HEADLESS = self.override, self.docker, self.headless
        return self

    def __exit__(self, *exc):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        platform_compat.OVERRIDE, platform_compat.DOCKER_OVERRIDE, platform_compat.HEADLESS = self.prev


DATA = os.path.join(TMP, "data")
DOCKER = dict(override="linux", B2O_DOCKER="1", B2O_DATA_DIR=DATA)

# ---------------------------------------------------------------- detection
section("is_docker() / linux_runtime()")
with Env(override="linux", B2O_DOCKER="1"):
    ok(platform_compat.is_docker() and platform_compat.linux_runtime(), "B2O_DOCKER=1 on Linux -> Docker mode")
with Env(override="linux", B2O_DOCKER="0"):
    ok(not platform_compat.is_docker(), "B2O_DOCKER=0 turns detection off")
with Env(override="macos", B2O_DOCKER="1"):
    ok(not platform_compat.is_docker() and not platform_compat.linux_runtime(), "never Docker on macOS")
with Env(override="windows", B2O_DOCKER="1"):
    ok(not platform_compat.is_docker() and not platform_compat.linux_runtime(), "never Docker on Windows")
with Env(override="linux", B2O_DOCKER=None):
    ok(platform_compat.is_docker() == (os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")),
       "without B2O_DOCKER: /.dockerenv or /run/.containerenv decide")
with Env(override="linux", docker=False, B2O_DOCKER=None):
    ok(not platform_compat.linux_runtime(), "plain Linux (CI, development) keeps the macOS code paths")
with Env(override="linux", docker=False, headless=True):
    ok(platform_compat.linux_runtime() and not platform_compat.is_docker(), "--headless on Linux -> Linux runtime, not Docker")

# ---------------------------------------------------------------- paths
section("data folder")
with Env(**DOCKER):
    ok(platform_compat.support_dir_path() == DATA, "B2O_DATA_DIR is the data folder")
    ok(platform_compat.logs_dir_path() == os.path.join(DATA, "logs"), "logs in <data>/logs")
    ok(platform_compat.secret_store_name() == "Browser2ONVIF secrets file", "secret store name")
with Env(override="linux", B2O_DOCKER="1", B2O_DATA_DIR=None):
    ok(platform_compat.data_dir_path() == "/data", "Docker default data folder is /data")
with Env(override="linux", docker=False, headless=True, B2O_DATA_DIR=None, XDG_DATA_HOME=os.path.join(TMP, "xdg")):
    ok(platform_compat.support_dir_path() == os.path.join(TMP, "xdg", "browser2onvif"), "headless Linux uses $XDG_DATA_HOME/browser2onvif")
with Env(override="macos", B2O_DATA_DIR=DATA, B2O_DOCKER="1"):
    ok(platform_compat.support_dir_path().endswith(os.path.join("Library", "Application Support", "Browser2ONVIF")),
       "macOS data folder unchanged even with B2O_* set")
with Env(override="linux", B2O_DOCKER="1", B2O_BUILD_INFO=os.path.join(TMP, "bi.json")):
    with open(os.path.join(TMP, "bi.json"), "w") as handle:
        json.dump({"channel": "alpha", "build_date": "2026-12-01T00:00:00Z", "expires_at": "2026-12-31T00:00:00Z",
                   "version": "2.0.0-alpha.1"}, handle)
    info = build_expiry.read_build_info()
    ok(info["channel"] == "alpha" and info["expires_at"] == "2026-12-31T00:00:00Z", "Docker reads build_info.json for the alpha expiry")
    ok(updater.get_current_version() == "2.0.0-alpha.1", "Docker reads the version from build_info.json")
    ok("(Docker)" in updater.user_agent(), "update checks identify as Docker")

# ---------------------------------------------------------------- secrets
section("0600 file-backed secret store")
with Env(**DOCKER):
    calls = []
    real_run = unifi.subprocess.run

    def no_subprocess(*a, **k):
        calls.append(a)
        raise AssertionError("no subprocess")
    unifi.subprocess.run = no_subprocess
    try:
        result = unifi.save_secret("onvif_password", "s3cret-Value!")
        ok(result == (True, ""), "unifi.save_secret stores into secrets.json in Docker")
        ok(unifi.load_secret("onvif_password") == "s3cret-Value!", "unifi.load_secret reads it back")
        ok(not calls, "no /usr/bin/security (Keychain) call in Docker")
    finally:
        unifi.subprocess.run = real_run
    path = secret_store.path()
    ok(path == os.path.join(DATA, "secrets.json"), "secrets.json lives in the data folder")
    ok(stat.S_IMODE(os.stat(path).st_mode) == 0o600, "secrets.json is 0600")
    ok(stat.S_IMODE(os.stat(DATA).st_mode) == 0o700, "data folder is 0700")
    os.chmod(path, 0o644)
    secret_store.set_secret("unifi-api-key", "abc123")
    ok(stat.S_IMODE(os.stat(path).st_mode) == 0o600, "every write restores 0600 (atomic replace)")
    ok(not [n for n in os.listdir(DATA) if n.endswith(".tmp")], "no temp files left behind")
    ok(secret_store.set_secret("onvif_password", "") == (True, "") and secret_store.get_secret("onvif_password") == "", "empty secret deletes it")
    ok(secret_store.set_secret("../evil", "x")[0] is False and secret_store.get_secret("../evil") == "", "invalid account names refused")
    with open(path, "w") as handle:
        handle.write("{not json")
    ok(secret_store.get_secret("unifi-api-key") == "", "a damaged secrets file reads as empty, never crashes")
    ok("abc123" not in secret_store.set_secret("x" * 65, "abc123")[1], "error messages never contain the secret")

# ---------------------------------------------------------------- UI binding
section("web UI bind rules")
with Env(**DOCKER, B2O_UI_HOST=None, B2O_UI_PORT=None):
    ok(ui_server.resolve_ui_bind(0) == ("0.0.0.0", 8090), "Docker default: 0.0.0.0:8090")
with Env(**DOCKER, B2O_UI_HOST="192.168.1.50", B2O_UI_PORT="9090"):
    ok(ui_server.resolve_ui_bind(0) == ("192.168.1.50", 9090), "Docker: B2O_UI_HOST / B2O_UI_PORT honoured")
with Env(**DOCKER, B2O_UI_HOST="evil.example.com"):
    try:
        ui_server.resolve_ui_bind(0); ok(False, "Docker: a host name in B2O_UI_HOST is refused")
    except ValueError:
        ok(True, "Docker: a host name in B2O_UI_HOST is refused")
with Env(**DOCKER, B2O_UI_PORT="99999"):
    try:
        ui_server.resolve_ui_bind(0); ok(False, "Docker: invalid B2O_UI_PORT refused")
    except ValueError:
        ok(True, "Docker: invalid B2O_UI_PORT refused")
for osname in ("macos", "windows"):
    with Env(override=osname, B2O_DOCKER="1", B2O_UI_HOST="0.0.0.0", B2O_UI_PORT="8090"):
        ok(ui_server.resolve_ui_bind(0) == ("127.0.0.1", 0), f"{osname}: strictly 127.0.0.1 on an ephemeral port, env ignored")
        ok(ui_server.resolve_ui_bind(5555) == ("127.0.0.1", 5555), f"{osname}: --port still loopback only")
with Env(override="linux", docker=False, headless=True, B2O_UI_HOST="0.0.0.0", B2O_UI_PORT=None):
    ok(ui_server.resolve_ui_bind(0) == ("127.0.0.1", 8090), "headless Linux outside Docker: 127.0.0.1:8090 only")
with Env(override="linux", docker=False, B2O_UI_HOST="0.0.0.0"):
    ok(ui_server.resolve_ui_bind(0) == ("127.0.0.1", 0), "plain Linux: unchanged desktop behaviour")
main_src = read("ui_server.py")
ok("ThreadingHTTPServer((host, wanted_port), Handler)" in main_src and "remote = platform_compat.is_docker()" in main_src,
   "main() binds resolve_ui_bind()'s address; LAN mode only when is_docker()")

section("Docker web UI token")
with Env(**DOCKER, B2O_UI_TOKEN=None, B2O_UI_TOKEN_FILE=None):
    token, source = ui_server.load_ui_token()
    ok(len(token) >= 32 and source == os.path.join(DATA, "ui-token"), "random token saved in <data>/ui-token")
    ok(stat.S_IMODE(os.stat(source).st_mode) == 0o600, "ui-token is 0600")
    ok(ui_server.load_ui_token()[0] == token, "the token survives restarts")
with Env(**DOCKER, B2O_UI_TOKEN="a-long-enough-token-1234"):
    ok(ui_server.load_ui_token() == ("a-long-enough-token-1234", "B2O_UI_TOKEN"), "B2O_UI_TOKEN wins")
with Env(**DOCKER, B2O_UI_TOKEN="short"):
    try:
        ui_server.load_ui_token(); ok(False, "short B2O_UI_TOKEN refused")
    except ValueError:
        ok(True, "short B2O_UI_TOKEN refused")
secret_file = os.path.join(TMP, "pw.txt")
with open(secret_file, "w") as handle:
    handle.write("from-a-docker-secret\n")
with Env(B2O_UI_PASSWORD=None, B2O_UI_PASSWORD_FILE=secret_file):
    ok(ui_server._env_secret("B2O_UI_PASSWORD") == "from-a-docker-secret", "B2O_UI_PASSWORD_FILE (Docker secrets) supported")

section("Docker Host checks (DNS-rebinding defence on the LAN)")
for host, want in (("192.168.1.50:8090", True), ("[::1]:8090", True), ("localhost:8090", True), ("tower:8090", True),
                   ("tower.local:8090", True), ("nas.home.arpa", True), ("evil.example.com:8090", False),
                   ("192.168.1.50.nip.io:8090", False), ("", False), ("a b:80", False), ("tower:80x", False)):
    ok(ui_server.lan_host_ok(host) is want, f"Docker Host {host!r} -> {'allowed' if want else 'refused'}")
ok(ui_server.lan_host_ok("nvr.example.com", ("nvr.example.com",)), "B2O_UI_ALLOWED_HOSTS adds a public name")

# ---------------------------------------------------------------- live HTTP server
section("HTTP: /api/health, token, Basic auth, throttle, desktop unchanged")


class FakeController:
    closed = False

    def state(self, include_logs=False):
        return {"cameras": [], "platform": platform_compat.platform_info()}


def serve(remote, password=""):
    class H(ui_server.Handler):
        pass
    H.controller, H.token, H.remote, H.password, H.username = FakeController(), "tok-" + "x" * 28, remote, password, "admin"
    H.allowed_hosts, H._failures = (), {}
    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    server.daemon_threads = True
    H.port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, H


def get(port, path, headers=None, method="GET"):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    hdrs = {"Host": f"127.0.0.1:{port}"}
    hdrs.update(headers or {})
    conn.request(method, path, body=b"{}" if method == "POST" else None, headers=hdrs)
    response = conn.getresponse()
    body = response.read()
    conn.close()
    return response.status, body, response


with Env(**DOCKER):
    server, H = serve(remote=True)
    port = H.port
    status, body, _ = get(port, "/api/health")
    ok(status == 200 and json.loads(body)["status"] == "ok", "/api/health answers without a token")
    ok(set(json.loads(body)) == {"status", "version", "closed"}, "/api/health reveals nothing private")
    ok(get(port, "/api/state")[0] == 401, "/api/state without a token -> 401")
    status, body, _ = get(port, "/api/state", {"X-Auth-Token": H.token})
    data = json.loads(body)
    ok(status == 200 and data["platform"]["docker"] is True and data["platform"]["screen_capture"] is False,
       "/api/state with the token -> platform says Docker, no screen capture")
    ok(get(port, "/api/state", {"X-Auth-Token": H.token, "Host": "tower.local:8090"})[0] == 200, "LAN host name accepted in Docker")
    ok(get(port, "/api/state", {"X-Auth-Token": H.token, "Host": "evil.example.com"})[0] == 403, "public Host -> 403")
    ok(get(port, "/api/logs/clear", {"X-Auth-Token": H.token, "Origin": "http://evil.example.com"}, "POST")[0] == 403, "cross-origin POST -> 403")
    ok(get(port, "/api/session")[0] == 401, "/api/session without credentials -> 401")
    ok(get(port, "/")[0] == 200, "static UI served (no password configured; the API still needs the token)")
    for _ in range(ui_server.AUTH_FAIL_LIMIT):
        get(port, "/api/state", {"X-Auth-Token": "wrong-token-wrong-token"})
    ok(get(port, "/api/state", {"X-Auth-Token": H.token})[0] == 429, "repeated failures from one address -> 429")
    ok(get(port, "/api/health")[0] == 200, "health stays reachable while throttled")
    server.shutdown()

    server, H = serve(remote=True, password="pw-Secret-1")
    port = H.port
    status, _, response = get(port, "/")
    ok(status == 401 and "Basic" in (response.getheader("WWW-Authenticate") or ""), "password set: the UI asks for HTTP Basic")
    basic = "Basic " + base64.b64encode(b"admin:pw-Secret-1").decode()
    ok(get(port, "/", {"Authorization": basic})[0] == 200, "correct Basic credentials open the UI")
    status, body, _ = get(port, "/api/session", {"Authorization": basic})
    ok(status == 200 and json.loads(body)["token"] == H.token, "/api/session hands the token to a signed-in browser")
    ok(get(port, "/api/state", {"Authorization": basic})[0] == 200, "Basic works for the API too")
    wrong = "Basic " + base64.b64encode(b"admin:nope").decode()
    ok(get(port, "/api/state", {"Authorization": wrong})[0] == 401, "wrong password -> 401")
    server.shutdown()

with Env(override="macos", B2O_DOCKER="1", B2O_UI_PASSWORD="pw"):
    server, H = serve(remote=False)
    port = H.port
    ok(get(port, "/api/session", {"X-Auth-Token": H.token})[0] == 404, "desktop: /api/session does not exist")
    ok(get(port, "/api/state", {"X-Auth-Token": H.token, "Host": "192.168.1.50:8090"})[0] == 403, "desktop: LAN Host refused (loopback only)")
    ok(get(port, "/api/state", {"Authorization": "Basic " + base64.b64encode(b"admin:pw").decode()})[0] == 401, "desktop: Basic auth never accepted")
    ok(get(port, "/api/state", {"X-Auth-Token": H.token})[0] == 200, "desktop: token still works")
    server.shutdown()

# ---------------------------------------------------------------- Chromium
section("Chromium on Linux / Docker")
fake_chrome = os.path.join(TMP, "chromium")
with open(fake_chrome, "w") as handle:
    handle.write("#!/bin/sh\nexit 0\n")
os.chmod(fake_chrome, 0o755)
with Env(**DOCKER, B2O_CHROME_PATH=fake_chrome):
    ok(camera.chrome_path() == fake_chrome, "B2O_CHROME_PATH is used")
    args = camera.chrome_platform_args()
    ok("--no-sandbox" in args and "--disable-dev-shm-usage" in args, "Docker adds --no-sandbox and --disable-dev-shm-usage")
    ok(camera.chrome_forced_headless(), "Docker always renders headless")
with Env(**DOCKER, B2O_CHROME_PATH=None):
    ok(camera.LINUX_CHROME_CANDIDATES[:3] == ("/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome"),
       "Linux candidates: /usr/bin/chromium, chromium-browser, google-chrome")
for osname in ("macos", "windows"):
    with Env(override=osname, B2O_DOCKER="1"):
        ok(camera.chrome_platform_args() == [] and not camera.chrome_forced_headless(), f"{osname}: Chrome flags unchanged")
src = read("camera.py")
ok("command += chrome_platform_args()" in src and "chrome_forced_headless()" in src, "_start_chrome applies the Linux flags")
ok("_kill_group(self._chrome)" in src and "kill_orphan_profile_chrome" in read("ui_server.py"), "Chromium is killed as a process group and orphans are cleaned")
ok("procps" in read("Dockerfile") and "tini" in read("Dockerfile"), "image has ps (orphan lookup) and tini (reaps Chromium children)")

# ---------------------------------------------------------------- encoders
section("Linux encoder selection")
allhw = frozenset({"h264_vaapi", "h264_nvenc", "libx264", "libopenh264"})


def yes(b, e):
    return True


def no(b, e):
    return False


ok(camera.linux_pick_encoder("ff", allhw, prober=yes, present=lambda e: True) == "h264_vaapi", "VA-API first when /dev/dri works")
ok(camera.linux_pick_encoder("ff", allhw, prober=yes, present=lambda e: e == "h264_nvenc") == "h264_nvenc", "NVENC when only an NVIDIA GPU is visible")
ok(camera.linux_pick_encoder("ff", allhw, prober=no, present=lambda e: True) == "libx264", "GPU visible but probe fails -> software")
ok(camera.linux_pick_encoder("ff", allhw, prober=yes, present=lambda e: False) == "libx264", "no GPU in the container -> libx264")
ok(camera.linux_pick_encoder("ff", frozenset({"h264_vaapi", "libopenh264"}), prober=no, present=lambda e: True) == "libopenh264", "LGPL-only ffmpeg -> libopenh264")
ok(camera.linux_pick_encoder("ff", allhw, forced="libopenh264", prober=yes, present=lambda e: True) == "libopenh264", "BROWSER2ONVIF_ENCODER override")
with Env(B2O_HWACCEL="none"):
    ok(camera.linux_pick_encoder("ff", allhw, prober=yes, present=lambda e: True) == "libx264", "B2O_HWACCEL=none skips the GPU")
camera._LINUX_HW_BROKEN.add("h264_vaapi")
ok(camera.linux_pick_encoder("ff", allhw, prober=yes, present=lambda e: True) == "h264_nvenc", "a VA-API encoder that failed is skipped next time")
camera._LINUX_HW_BROKEN.clear()
with Env(**DOCKER, B2O_VAAPI_DEVICE="/nonexistent/renderD128"):
    ok(not camera.linux_hw_present("h264_vaapi"), "missing render node -> VA-API not present")
    real_names = camera.encoder_names
    camera.encoder_names = lambda b: allhw
    try:
        ok(camera.pick_encoder("ff") in ("libx264", "h264_nvenc"), "pick_encoder in Docker never picks VA-API without a device")
    finally:
        camera.encoder_names = real_names
cmd = camera.linux_probe_command("ffmpeg", "h264_vaapi")
ok("-vaapi_device" in cmd and "format=nv12,hwupload" in cmd and cmd[-3:] == ["-f", "null", "-"], "VA-API probe uploads frames to the GPU")
va = camera.linux_encoder_args("h264_vaapi", 10)
ok("h264_vaapi" in va and "-bf" in va and "dump_extra=freq=keyframe" in va, "VA-API args: no B-frames, SPS/PPS on keyframes")
nv = camera.linux_encoder_args("h264_nvenc", 10)
ok("h264_nvenc" in nv, "NVENC args reuse the Windows NVENC flags")
with Env(override="macos"):
    real_names = camera.encoder_names
    camera.encoder_names = lambda b: allhw
    try:
        ok(camera.pick_encoder("ff") in ("libx264", "h264_videotoolbox"), "macOS path ignores the Linux encoders")
    finally:
        camera.encoder_names = real_names
ffmpeg = camera.shutil.which("ffmpeg")
if ffmpeg:
    soft = camera.software_encoder(camera.encoder_names(ffmpeg))
    probe = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=black:s=640x360:r=10",
                            "-frames:v", "5", "-pix_fmt", "yuv420p", "-c:v", soft, "-f", "null", "-"], capture_output=True, timeout=60)
    ok(probe.returncode == 0, f"the software fallback ({soft}) encodes with the local ffmpeg")
    ok(camera.linux_probe_encoder(ffmpeg, "h264_vaapi") in (True, False), "probing VA-API without a GPU returns cleanly")

# ---------------------------------------------------------------- webpage only + networking
section("webpage-only mode and networking")
with Env(**DOCKER):
    ok(platform_compat.supports_screen_capture() is False, "supports_screen_capture() is False in Docker")
    ok(camera.screencap_supported()[0] is False, "screen capture helper reported unsupported")
    try:
        ui_server.Controller.clean_spec({"source_type": "window", "name": "x", "window_id": 1, "app_name": "Safari"})
        ok(False, "window cameras refused in Docker")
    except ValueError as error:
        ok("webpages only" in str(error), "window cameras refused in Docker with a clear message")
    spec = ui_server.Controller.clean_spec({"name": "Radar", "url": "https://example.com/radar"})
    ok(spec["url"] == "https://example.com/radar", "webpage cameras still accepted")
    info = platform_compat.platform_info()
    ok(info["docker"] and info["headless"] and not info["screen_capture"] and "macvlan" in info["dedicated_ip_hint"], "platform_info tells the UI")
    called = []
    real = (netutil.subprocess.run, netutil.subprocess.check_output)

    def blocked(*a, **k):
        called.append(a)
        raise AssertionError("no subprocess")
    netutil.subprocess.run = blocked
    netutil.subprocess.check_output = blocked
    try:
        ok(netutil.add_aliases("eth0", ["192.168.1.210"], "255.255.255.0")[0] is False, "no host IP aliases in Docker")
        ok(netutil.remove_aliases("eth0", ["192.168.1.210"]) == (True, ""), "remove_aliases is a no-op")
        ok(netutil.candidate_addresses("192.168.1.50", 3) == [] and netutil.reusable_addresses("eth0", "192.168.1.50", 3) == [], "no address hunting")
        iface, ip = netutil.primary_interface()
        ok(netutil._is_iface(iface) and (ip is None or netutil._is_ipv4(ip)), "primary interface from /proc/net/route + route lookup")
        ok(not called, "ifconfig / ping / osascript are never run in Docker")
    finally:
        netutil.subprocess.run, netutil.subprocess.check_output = real
    with Env(B2O_ADVERTISE_IP="192.168.1.50"):
        ok(netutil.advertise_ip() == "192.168.1.50", "B2O_ADVERTISE_IP honoured")
    with Env(B2O_ADVERTISE_IP="not-an-ip"):
        ok(netutil.advertise_ip() is None, "invalid B2O_ADVERTISE_IP ignored")
    ok(platform_compat.server_bind_ip("192.168.1.50") == "0.0.0.0", "ONVIF / RTSP bind 0.0.0.0 in Docker")
    with Env(B2O_ONVIF_PORT_BASE="9100", B2O_RTSP_PORT_BASE="9600"):
        ok(platform_compat.port_base("onvif", 8100) == 9100 and platform_compat.port_base("rtsp", 8600) == 9600, "port bases configurable")
with Env(override="macos", B2O_ONVIF_PORT_BASE="9100"):
    ok(platform_compat.server_bind_ip("192.168.1.50") == "192.168.1.50" and platform_compat.port_base("onvif", 8100) == 8100,
       "macOS binds the alias address on 8100+ as before")
with Env(override="windows"):
    ok(platform_compat.supports_screen_capture() is True, "Windows keeps window / display capture")

# ---------------------------------------------------------------- headless entrypoint
section("headless entrypoint + graceful SIGTERM")


def free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


port = free_port()
data2 = os.path.join(TMP, "data2")
env = {k: v for k, v in os.environ.items() if not k.startswith("B2O_")}
token = "entrypoint-test-token-123456"
env.update(B2O_DOCKER="1", B2O_DATA_DIR=data2, B2O_UI_HOST="127.0.0.1", B2O_UI_PORT=str(port), B2O_UI_TOKEN=token,
           HOME=os.path.join(TMP, "no-such-home"), PYTHONUNBUFFERED="1", B2O_ONVIF_PORT_BASE="18100", B2O_RTSP_PORT_BASE="18600")
proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "docker", "entrypoint.py")], env=env,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
healthy = False
deadline = time.time() + 30
while time.time() < deadline and proc.poll() is None:
    try:
        if get(port, "/api/health")[0] == 200:
            healthy = True
            break
    except OSError:
        time.sleep(0.3)
ok(healthy, "entrypoint serves /api/health in the foreground")
hc = subprocess.run([sys.executable, os.path.join(ROOT, "docker", "healthcheck.py")], env=env, timeout=15)
ok(hc.returncode == 0, "docker/healthcheck.py reports healthy")
if healthy:
    status, body, _ = get(port, "/api/state", {"X-Auth-Token": token})
    ok(status == 200 and json.loads(body)["platform"]["docker"], "entrypoint API answers with the token")
proc.send_signal(signal.SIGTERM)
try:
    out, _ = proc.communicate(timeout=30)
except subprocess.TimeoutExpired:
    proc.kill()
    out, _ = proc.communicate()
text = out.decode("utf-8", "replace")
ok(proc.returncode == 0, f"SIGTERM -> clean exit 0 (got {proc.returncode})")
ok("shutting down" in text and "UI ready on 127.0.0.1:" in text, "log lines go to stdout for docker logs, including the shutdown")
ok(token not in text, "the UI token is never printed")
ok('"token"' not in text, "no desktop handshake line in headless mode")
ok(stat.S_IMODE(os.stat(data2).st_mode) == 0o700 and os.path.isdir(os.path.join(data2, "logs")), "data folder 0700 with logs/")
hc2 = subprocess.run([sys.executable, os.path.join(ROOT, "docker", "healthcheck.py")], env=env, timeout=15)
ok(hc2.returncode == 1, "healthcheck fails once the server is gone")
bad = subprocess.run([sys.executable, os.path.join(ROOT, "docker", "entrypoint.py")], capture_output=True, timeout=30,
                     env={**env, "B2O_DATA_DIR": "/proc/forbidden-b2o"})
ok(bad.returncode != 0 and b"not writable" in bad.stderr, "unwritable data folder -> clear error")

# ---------------------------------------------------------------- static files
section("Dockerfile / docker-compose.yml / .dockerignore / workflow")
df = read("Dockerfile")
ok("FROM python:3.12-slim" in df, "Debian slim + Python 3.12 base")
ok("chromium" in df and "ffmpeg" in df and "tini" in df, "installs chromium, ffmpeg and tini")
ok("USER b2o" in df and df.rfind("USER b2o") > df.rfind("RUN "), "runs as the non-root user b2o after the last RUN")
ok("ARG B2O_UID=1000" in df and "ARG B2O_GID=1000" in df, "UID / GID 1000 by default, configurable")
ok("HEALTHCHECK" in df and "/app/docker/healthcheck.py" in df, "HEALTHCHECK uses /api/health")
ok("EXPOSE 8090" in df and 'VOLUME ["/data"]' in df, "EXPOSE 8090 and VOLUME /data")
ok("install -d -m 0700 -o b2o -g b2o /data" in df, "/data is writable by b2o and private")
ok("TARGETARCH" in df, "multi-arch aware (TARGETARCH)")
ok("B2O_DOCKER=1" in df and 'ENTRYPOINT ["/usr/bin/tini", "--", "python3", "/app/docker/entrypoint.py"]' in df, "entrypoint under tini")
di = read(".dockerignore").split()
ok(all(x in di for x in (".git", "tests", "docs", "windows", "dist", "build", "*.dmg", "*.exe", "**/__pycache__")), ".dockerignore excludes repo-only files")
try:
    import yaml
    compose = yaml.safe_load(read("docker-compose.yml"))
    services = compose["services"]
    ok(set(services) == {"browser2onvif", "browser2onvif-host", "browser2onvif-macvlan"}, "compose: bridge, host and macvlan services")
    ok("8090:8090" in services["browser2onvif"]["ports"], "compose: UI port published in bridge mode")
    ok(services["browser2onvif-host"]["network_mode"] == "host" and services["browser2onvif-host"]["profiles"] == ["host"], "compose: host network profile")
    ok("ipv4_address" in services["browser2onvif-macvlan"]["networks"]["lan"] and compose["networks"]["lan"]["external"], "compose: macvlan static IP on an external network (Unraid br0)")
    ok("# devices:" in read("docker-compose.yml") and "/dev/dri:/dev/dri" in read("docker-compose.yml"), "compose: /dev/dri passthrough ready to uncomment")
    wf = yaml.safe_load(read(".github", "workflows", "build-release.yml"))
    jobs = wf["jobs"]
    ok(wf["permissions"] == {"contents": "read"}, "workflow default permissions: contents: read")
    ok(wf[True]["workflow_dispatch"]["inputs"]["channel"]["default"] == "alpha", "workflow_dispatch defaults to the alpha channel")
    ok("tests/test_docker_support.py" in jobs["test"]["steps"][-1]["run"], "test job runs tests/test_docker_support.py")
    bd = jobs["build-docker"]
    uses = [s.get("uses", "") for s in bd["steps"]]
    ok(any(u.startswith("docker/setup-buildx-action") for u in uses) and any(u.startswith("docker/build-push-action") for u in uses), "build-docker uses buildx + build-push-action")
    ok(all(not s.get("with", {}).get("push") for s in bd["steps"] if s.get("uses", "").startswith("docker/build-push-action")), "build-docker never pushes")
    ok(any("smoke_test.sh" in (s.get("run") or "") for s in bd["steps"]), "build-docker runs the container smoke test")
    ok(bd.get("permissions") == {"contents": "read"}, "build-docker is read-only")
    pd = jobs["publish-docker"]
    ok(pd["if"] == "startsWith(github.ref, 'refs/tags/v')" and pd["permissions"] == {"contents": "read", "packages": "write"}, "publish-docker: v* tags only, packages: write scoped to it")
    push = [s for s in pd["steps"] if s.get("uses", "").startswith("docker/build-push-action")][0]["with"]
    ok(push["push"] is True and push["platforms"] == "linux/amd64,linux/arm64", "publish-docker pushes linux/amd64 + linux/arm64")
    ghcr = "ghcr.io/$" + "{{ github.repository }}"
    ok(any(ghcr in str(s.get("with", {})) for s in pd["steps"]), "image goes to ghcr.io/<repository>")
    ok(sum("packages" in (j.get("permissions") or {}) for j in jobs.values()) == 1, "no other job can write packages")
except ImportError:
    ok(True, "pyyaml missing: compose / workflow checks skipped")
ok(subprocess.run(["bash", "-n", os.path.join(ROOT, "docker", "smoke_test.sh")]).returncode == 0, "docker/smoke_test.sh passes bash -n")
docs = read("docs", "DOCKER.md")
ok("Unraid" in docs and "macvlan" in docs and "B2O_UI_TOKEN" in docs and "/dev/dri" in docs and "Beta" in docs and ":beta" in docs, "docs/DOCKER.md covers Unraid, macvlan, env vars, GPU, beta status")
section("Unraid template")
import xml.etree.ElementTree as ET
_ux = ET.parse(os.path.join(ROOT, "unraid", "browser2onvif.xml")).getroot()
ok(_ux.tag == "Container" and _ux.findtext("Name") == "Browser2ONVIF", "unraid template parses; Name is Browser2ONVIF")
ok(_ux.findtext("Repository") == "ghcr.io/funnelcloudservices/browser2onvif:beta", "unraid template: GHCR beta image")
ok(_ux.findtext("Network") == "bridge" and "br0" in (_ux.findtext("Overview") or ""), "unraid template: bridge by default, Overview explains Custom: br0 for UniFi Protect")
ok(_ux.findtext("WebUI") == "http://[IP]:[PORT:8090]/", "unraid template: WebUI on 8090")
ok(all((_ux.findtext(k) or "").startswith("https://") for k in ("Registry", "Support", "Project", "Icon")), "unraid template: https Registry / Support / Project / Icon")
ok(_ux.findtext("Icon").endswith("/assets/icon-256.png") and os.path.exists(os.path.join(ROOT, "..", "browser2onvif-site", "assets", "icon-256.png")) or not os.path.isdir(os.path.join(ROOT, "..", "browser2onvif-site")), "unraid template: icon is a real site asset")
_cfg = {c.get("Target"): c for c in _ux.findall("Config")}
ok(_cfg["/data"].get("Type") == "Path" and _cfg["/data"].get("Mode") == "rw" and _cfg["/data"].get("Required") == "true" and _cfg["/data"].text == "/mnt/user/appdata/browser2onvif", "unraid template: /data appdata path, rw, required")
ok(all(_cfg[p].get("Type") == "Port" and _cfg[p].get("Mode") == "tcp" for p in ("8090", "8100", "8600")) and _cfg["8090"].get("Required") == "true", "unraid template: ports 8090 (required) / 8100 / 8600 tcp")
ok(all(_cfg[v].get("Type") == "Variable" and _cfg[v].get("Required") == "false" for v in ("B2O_ADVERTISE_IP", "B2O_UI_TOKEN", "B2O_UI_PASSWORD", "TZ")), "unraid template: optional variables")
ok(_cfg["B2O_UI_TOKEN"].get("Mask") == "true" and _cfg["B2O_UI_PASSWORD"].get("Mask") == "true" and not _cfg["B2O_UI_TOKEN"].text, "unraid template: token / password masked and empty by default")
ok(_cfg["TZ"].text == "America/New_York" and _cfg["/dev/dri"].get("Type") == "Device" and _cfg["/dev/dri"].get("Required") == "false", "unraid template: TZ default, optional /dev/dri device")
import re as _re
ok(not _re.search(r"\b(?:10\.\d+|172\.(?:1[6-9]|2\d|3[01])|192\.168\.(?!1\.))\.\d+\.\d+", open(os.path.join(ROOT, "unraid", "browser2onvif.xml")).read()), "unraid template: no private LAN addresses")
ok("unraid/browser2onvif.xml" in docs and "my-Browser2ONVIF.xml" in docs and "Custom: br0" in docs and "repository is private" not in docs, "docs/DOCKER.md: Unraid template steps, br0, no 'private' note")
ok("unraid/browser2onvif.xml" in read("README.md") and "my-Browser2ONVIF.xml" in read("README.md"), "README links the Unraid template")
readme = read("README.md")
ok("## Docker (Beta" in readme and "docs/DOCKER.md" in readme and "Beta Build" in readme and "/issues" in readme, "README: Docker section and Beta Build notice")
ok("Docker image" in read("THIRD_PARTY_NOTICES.md") and "GPL" in read("THIRD_PARTY_NOTICES.md"), "THIRD_PARTY_NOTICES documents the Debian ffmpeg license")

section("slow CPU screenshots (Docker) never fall out of sync")


class _SlowCdp:
    """Answers each Page.captureScreenshot only after delay seconds, like SwiftShader in a container."""

    def __init__(self, delay):
        self.delay, self.next_id, self.queue, self.sent = delay, 0, [], 0

    def send(self, method, params=None):
        self.next_id += 1
        self.sent += 1
        self.queue.append((time.monotonic() + self.delay, self.next_id))
        return self.next_id

    def recv_json(self):
        time.sleep(0.01)
        if self.queue and self.queue[0][0] <= time.monotonic():
            _, rid = self.queue.pop(0)
            return {"id": rid, "result": {"data": base64.b64encode(b"jpeg-%d" % rid).decode()}}
        return None


def _run_slow_capture(delay, seconds, docker):
    cam = camera.CameraRuntime.__new__(camera.CameraRuntime)
    cam.name, cam.source_type, cam.fps, cam.frames, cam.latest_jpeg = "Slow", "webpage", 10, 0, b""
    cam._needs_scale, cam._chrome, cam._stop, cam._cdp = True, None, threading.Event(), _SlowCdp(delay)
    cam.log = lambda *a, **k: None
    cam._check_encoder = lambda: None
    written = []
    cam._write_frame = written.append
    old = platform_compat.is_docker
    platform_compat.is_docker = lambda: docker
    try:
        threading.Timer(seconds, cam._stop.set).start()
        cam._capture_loop()
    finally:
        platform_compat.is_docker = old
    return cam, written


cam, written = _run_slow_capture(0.6, 2.5, True)
ok(cam.frames > 0 and written, "a 0.6 s screenshot (6x the frame period) still yields frames")
ok(len(set(written)) >= 2, "later slow replies are accepted, not discarded for a newer request id")
ok(cam._cdp.sent <= 6, "only one screenshot request in flight at a time (%d sent)" % cam._cdp.sent)
cam, written = _run_slow_capture(0.6, 2.5, False)
ok(cam.frames > 0 and len(set(written)) >= 2, "same on desktop with the short 0.3 s wait (stale replies still matched)")
ok(camera.DOCKER_SCREENSHOT_TIMEOUT >= 2.0 and camera.FIRST_FRAME_TIMEOUT >= camera.DOCKER_SCREENSHOT_TIMEOUT, "Docker screenshot wait >= 2 s; first frame waits longer")

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
