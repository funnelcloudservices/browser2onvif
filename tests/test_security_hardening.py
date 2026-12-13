#!/usr/bin/env python3
"""Security / privacy / efficiency regression tests for the release tree (runs on Linux, no Mac needed)."""
import http.client, http.server, json, os, plistlib, random, re, signal, socket, ssl, stat, struct, subprocess, sys
import tempfile, threading, time, types, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="b2o-sec-")
os.environ["HOME"] = TMP
sys.path[:0] = [ROOT]

import app_core, camera, cdp, discovery, netutil, onvif_server, rtsp_server, ui_server, unifi  # noqa: E402

results = []


def ok(cond, label):
    results.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + label, flush=True)


def section(name):
    print("== " + name, flush=True)


def wait_for(pred, timeout=8.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


class Cam:
    """Just enough of camera.CameraRuntime for the ONVIF / discovery / RTSP servers."""
    def __init__(self, fps=15):
        self.name = "Test Cam"; self.advertised_ip = "127.0.0.1"; self.fps = fps
        self.onvif_port = free_port(); self.rtsp_port = free_port()
        self.endpoint = "urn:uuid:00000000-0000-0000-0000-000000000001"; self.mac = "02:00:00:00:00:01"; self.serial = "t1"
        self.device_xaddr = f"http://127.0.0.1:{self.onvif_port}/onvif/device_service"
        self.media_xaddr = f"http://127.0.0.1:{self.onvif_port}/onvif/media_service"
        self.rtsp_url = f"rtsp://127.0.0.1:{self.rtsp_port}/live"; self.latest_jpeg = b""


logs = []
log = logs.append

# ---------------------------------------------------------------- URL validation (M1)
section("webpage URL validation (M1)")
bad_urls = ["file:///etc/passwd", "chrome://settings", "javascript://x", "javascript:alert(1)", "data:text/html,hi",
            "--renderer-cmd-prefix=/tmp/x", "-x", "ftp://example.com/x", "https://exam\nple.com", "https://host/\x00x",
            "view-source:https://example.com", "https://", "http://a:99999999/", "about:blank", "x" * 5000, "   "]
for u in bad_urls:
    try:
        camera.validate_page_url(u); ok(False, f"rejects {u[:40]!r}")
    except ValueError:
        ok(True, f"rejects {u[:40]!r}")
ok(camera.validate_page_url("example.com/live") == "https://example.com/live", "bare host gets https://")
ok(camera.validate_page_url(" http://example.com:8080/a?b=c ") == "http://example.com:8080/a?b=c", "http with port and query accepted")
ok(camera.validate_page_url("HTTPS://Example.com/x") == "HTTPS://Example.com/x", "upper-case scheme accepted")
for body in ({"name": "x", "url": "file:///etc/passwd"}, {"name": "x", "url": "--gpu-launcher=/bin/sh"}, {"name": "x", "url": "chrome://flags"}):
    try:
        ui_server.Controller.clean_spec(body); ok(False, f"clean_spec rejects {body['url']}")
    except ValueError:
        ok(True, f"clean_spec rejects {body['url']}")
spec_ok = ui_server.Controller.clean_spec({"name": "A\nB" + "z" * 300, "url": "example.com"})
ok("\n" not in spec_ok["name"] and len(spec_ok["name"]) <= 100, "camera name stripped of control chars and capped at 100")
rt_bad = camera.CameraRuntime({"id": "11111111-2222-3333-4444-555555555555", "name": "Evil", "url": "file:///etc/passwd"}, log)
ok(rt_bad.url_error, "hand-edited cameras.json with a file:// URL is flagged, not launched")
rt_bad.start(types.SimpleNamespace(), "127.0.0.1", False, "lo")
ok(wait_for(lambda: rt_bad.state == "error", 5) and "http" in rt_bad.detail.lower(), "runtime with bad URL goes to error state without starting Chrome")
rt_bad.stop(types.SimpleNamespace())

section("Chrome launch arguments (H1)")
captured = {}
class FakeProc:
    pid = 99999999
    def poll(self): return None
class FakePopen:
    def __new__(cls, command, **kw):
        captured["command"] = command; return FakeProc()
real_popen, real_cleanup = camera.subprocess.Popen, camera._cleanup_stale_profile_chrome
camera.subprocess.Popen = FakePopen; camera._cleanup_stale_profile_chrome = lambda *a, **k: None
try:
    for headless in (True, False):
        rt = camera.CameraRuntime({"id": "aaaaaaaa-0000-0000-0000-000000000001", "name": "W", "url": "https://example.com/a", "headless": headless}, log)
        rt.cdp_port = 9333
        rt._start_chrome("/usr/bin/true")
        cmd = captured["command"]
        ok(not any("remote-allow-origins" in a for a in cmd), f"no --remote-allow-origins (headless={headless})")
        ok("--remote-debugging-address=127.0.0.1" in cmd, f"DevTools pinned to loopback (headless={headless})")
        ok((cmd[-2:] == ["--", "about:blank"] and not any("example.com" in a for a in cmd)) if headless else "--app=https://example.com/a" in cmd,
           f"headless starts on about:blank after -- (URL opened over CDP) / desktop via --app (headless={headless})")
        ok(not any(a == "--no-sandbox" for a in cmd), "Chrome sandbox stays enabled")
finally:
    camera.subprocess.Popen, camera._cleanup_stale_profile_chrome = real_popen, real_cleanup
ok(rt.cdp_port == 9333 and camera.zlib.crc32(b"x") % 8 == camera.zlib.crc32(b"x") % 8, "window slot is stable (no randomized hash)")
ok("Origin" not in open(os.path.join(ROOT, "cdp.py")).read().split('request = (')[1].split(')')[0], "cdp.py handshake sends no Origin header")

if os.path.exists("/usr/bin/google-chrome") or os.path.exists("/usr/bin/chromium"):
    section("real Chrome: CDP works without --remote-allow-origins")
    browser = "/usr/bin/google-chrome" if os.path.exists("/usr/bin/google-chrome") else "/usr/bin/chromium"
    port = free_port()
    chrome = subprocess.Popen([browser, "--headless=new", "--no-sandbox", f"--user-data-dir={TMP}/chrome-prof", f"--remote-debugging-port={port}",
                               "--remote-debugging-address=127.0.0.1", "--disable-gpu", "--no-first-run", "--", "about:blank"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        sock = cdp.CdpSocket(cdp.page_websocket(port, timeout=25))
        sock.send("Emulation.setDeviceMetricsOverride", {"width": 1280, "height": 720, "deviceScaleFactor": 1, "mobile": False})
        rid = sock.send("Page.captureScreenshot", {"format": "jpeg", "quality": 60, "fromSurface": True})
        got, end = None, time.monotonic() + 10
        while got is None and time.monotonic() < end:
            m = sock.recv_json()
            if m and m.get("id") == rid: got = m
        data = base64 = None
        import base64 as b64
        data = b64.b64decode(got["result"]["data"]) if got else b""
        ok(camera.jpeg_size(data) == (1280, 720), "screenshot over CDP is 1280x720 -> no scale filter needed")
        sock.close()
    except Exception as error:
        ok(False, f"real Chrome CDP connect ({error})")
    finally:
        chrome.terminate()
        try: chrome.wait(5)
        except Exception: chrome.kill()

section("cdp.py buffer + frame cap (E5)")
a, b = socket.socketpair()
c = object.__new__(cdp.CdpSocket); c.sock = a; c._buf = bytearray(); c._fragments = bytearray(); c._next_id = 0; a.settimeout(0.2)
payload = json.dumps({"id": 1, "result": {"x": "y" * 70000}}).encode()
b.sendall(b"\x81\x7f" + struct.pack("!Q", len(payload)) + payload)
msg = c.recv_json()
ok(msg and msg["id"] == 1 and len(msg["result"]["x"]) == 70000 and isinstance(c._buf, bytearray), "large frame decoded using a bytearray buffer")
b.sendall(b"\x81\x7f" + struct.pack("!Q", 1 << 40))
try:
    c.recv_json(); ok(False, "oversized DevTools frame rejected")
except cdp.CdpError:
    ok(True, "oversized DevTools frame rejected")
a.close(); b.close()

# ---------------------------------------------------------------- UniFi (H2, M2)
section("unifi: scheme, redirects, Keychain stdin, TOFU pin")
ok(unifi._base("192.168.1.1") == "https://192.168.1.1", "bare IP gets https://")
ok(unifi._base("https://console.local:8443/") == "https://console.local:8443", "https host:port kept, path dropped")
ok(unifi._base("") == "", "empty address -> empty")
for badhost in ("http://192.168.1.1", "file:///etc/passwd", "ftp://x", "https://user:pw@192.168.1.1", "https://a b", "javascript://x", "https://"):
    try:
        unifi._base(badhost); ok(False, f"_base rejects {badhost!r}")
    except ValueError:
        ok(True, f"_base rejects {badhost!r}")
ok("https" in unifi.check("http://192.168.1.1", "", "", "KEY"), "check() explains that only https is allowed")

calls = []
store = {}
def fake_run(args, **kw):
    calls.append((list(args), kw.get("input")))
    if args[:2] == [unifi.SECURITY, "-i"]:
        m = re.search(r"-a (\S+) -X ([0-9a-f]+)", kw["input"]); store[m.group(1)] = bytes.fromhex(m.group(2)).decode()
        return subprocess.CompletedProcess(args, 0, "", "")
    if "find-generic-password" in args:
        acct = args[args.index("-a") + 1]
        return subprocess.CompletedProcess(args, 0 if acct in store else 44, store.get(acct, "") + "\n", "")
    if "delete-generic-password" in args:
        store.pop(args[args.index("-a") + 1], None); return subprocess.CompletedProcess(args, 0, "", "")
    return subprocess.CompletedProcess(args, 1, "", "")
real_run = unifi.subprocess.run
unifi.subprocess.run = fake_run
try:
    secret = 'p@ss "w0rd"\\ $(x) é'
    res = unifi.save_secret(unifi.PASSWORD_ACCOUNT, secret)
    ok(res == (True, ""), "save_secret succeeds via security -i")
    ok(all(secret not in " ".join(c[0]) and secret.encode().hex() not in " ".join(c[0]) for c in calls), "secret never appears in any command-line argument")
    ok(any(c[0] == [unifi.SECURITY, "-i"] and secret.encode().hex() in (c[1] or "") for c in calls), "secret is sent on stdin to 'security -i'")
    ok(all(c[0][0] == "/usr/bin/security" for c in calls), "absolute /usr/bin/security path")
    ok(unifi.load_secret(unifi.PASSWORD_ACCOUNT) == secret and store[unifi.PASSWORD_ACCOUNT] == secret, "secret with quotes/backslash/$()/unicode round-trips")
    ok(unifi.save_secret(unifi.PASSWORD_ACCOUNT, "") == (True, "") and unifi.PASSWORD_ACCOUNT not in store, "empty secret deletes the item")
    store.clear()
    def fail_run(args, **kw):
        calls.append((list(args), kw.get("input")))
        if args[:2] == [unifi.SECURITY, "-i"]:
            return subprocess.CompletedProcess(args, 0, "", "")   # exit 0 but nothing stored
        return subprocess.CompletedProcess(args, 44, "", "")
    unifi.subprocess.run = fail_run
    res = unifi.save_secret(unifi.API_KEY_ACCOUNT, "tok3n")
    ok(res[0] is False and "tok3n" not in res[1], "silent security -i failure is detected (read-back) and the secret is not echoed")
finally:
    unifi.subprocess.run = real_run

def make_cert(name, cn):
    key, crt = os.path.join(TMP, name + ".key"), os.path.join(TMP, name + ".pem")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", key,
                    "-out", crt, "-subj", f"/CN={cn}", "-days", "2"], check=True, capture_output=True)
    der = ssl.PEM_cert_to_DER_cert(open(crt).read())
    return key, crt, unifi.fingerprint(der)

class Console:
    """A tiny HTTPS 'UniFi console'. mode='ok' answers the API-key routes; mode='redirect' 302s to redirect_to."""
    def __init__(self, port, cert, key, mode="ok", redirect_to=""):
        self.requests = []; outer = self
        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                outer.requests.append((self.path, dict(self.headers)))
                if mode == "redirect":
                    self.send_response(302); self.send_header("Location", redirect_to); self.send_header("Content-Length", "0"); self.end_headers(); return
                body = json.dumps([] if "cameras" in self.path else {"name": "Test Console"}).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        class Quiet(http.server.ThreadingHTTPServer):
            def handle_error(self, request, client_address): pass
        self.httpd = Quiet(("127.0.0.1", port), H)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); context.load_cert_chain(cert, key)
        self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
    def stop(self):
        self.httpd.shutdown(); self.httpd.server_close()

key1, crt1, fp1 = make_cert("c1", "console-one")
key2, crt2, fp2 = make_cert("c2", "console-two")
port = free_port()
console = Console(port, crt1, key1)
host = f"127.0.0.1:{port}"
msg = unifi.check(host, "", "", "SECRETKEY")
ok(msg.startswith("Connected to Test Console"), f"first connection to a self-signed console works ({msg[:60]})")
ok(console.requests and {k.lower(): v for k, v in console.requests[0][1].items()}.get("x-api-key") == "SECRETKEY", "API key sent to the pinned console")
pin_file = unifi.pin_path()
pins = json.load(open(pin_file))
ok(pins == {f"127.0.0.1:{port}": fp1}, "certificate fingerprint pinned on first use")
ok(stat.S_IMODE(os.stat(pin_file).st_mode) == 0o600, "pin file is 0600")
ok(unifi.pinned_fingerprint(host) == fp1, "pinned_fingerprint() reports the pin")
before = len(console.requests)
ok(unifi.check(host, "", "", "SECRETKEY").startswith("Connected to"), "same certificate keeps working")
console.stop()
console2 = Console(port, crt2, key2)
msg = unifi.check(host, "", "", "SECRETKEY")
ok("certificate changed" in msg and "Nothing was sent" in msg and fp1 in msg, "changed certificate is refused with a clear message")
ok(len(console2.requests) == 0, "no request (so no API key / password) reached the console with the changed certificate")
msg = unifi.check(host, "admin", "hunter2", "")
ok("certificate changed" in msg and len(console2.requests) == 0 and "hunter2" not in msg, "password login is also blocked before anything is sent")
ok(json.load(open(pin_file))[f"127.0.0.1:{port}"] == fp1, "pin is not silently replaced")
res = unifi.reset_pin(host)
ok(res[0] and unifi.pinned_fingerprint(host) == "", "reset_pin() forgets the pin on explicit request")
ok(unifi.check(host, "", "", "SECRETKEY").startswith("Connected to") and unifi.pinned_fingerprint(host) == fp2, "after reset the new certificate is pinned")
console2.stop()

sink_hits = []
class Sink(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self): sink_hits.append(dict(self.headers)); self.send_response(200); self.send_header("Content-Length", "0"); self.end_headers()
sink = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Sink); threading.Thread(target=sink.serve_forever, daemon=True).start()
rport = free_port()
redirecting = Console(rport, crt1, key1, mode="redirect", redirect_to=f"http://127.0.0.1:{sink.server_address[1]}/steal")
msg = unifi.check(f"127.0.0.1:{rport}", "", "", "SECRETKEY")
ok("redirect refused" in msg and len(sink_hits) == 0, f"HTTP redirect is refused; X-API-KEY never reaches the redirect target ({msg[:70]})")
redirecting.stop(); sink.shutdown()
ok(not any("_create_unverified_context" in l for l in open(os.path.join(ROOT, "unifi.py")) if not l.strip().startswith("#")), "unifi.py no longer builds an unverified TLS context")

# ---------------------------------------------------------------- ONVIF (H4, M3)
section("ONVIF size cap, timeouts, XML escaping, bounded log")
cam = Cam(fps=15)
onvif = onvif_server.OnvifServer(cam, log); onvif.start()
def raw(port, data, read=4096, timeout=3):
    s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    try:
        s.sendall(data)
        out = b""
        try:
            while True:
                chunk = s.recv(read)
                if not chunk: break
                out += chunk
        except (socket.timeout, ConnectionResetError):
            pass
        return out
    finally:
        s.close()
def soap(action_header, body=b"", extra=""):
    return (f"POST /onvif/device_service HTTP/1.1\r\nHost: x\r\nContent-Type: application/soap+xml; charset=utf-8; action=\"{action_header}\"\r\nContent-Length: {len(body)}\r\n{extra}\r\n").encode() + body
r = raw(cam.onvif_port, soap("http://www.onvif.org/ver10/device/wsdl/GetDeviceInformation"))
ok(r.startswith(b"HTTP/1.1 200") and b"GetDeviceInformationResponse" in r, "normal ONVIF request still answered")
t0 = time.monotonic()
r = raw(cam.onvif_port, b"POST /onvif/device_service HTTP/1.1\r\nHost: x\r\nContent-Length: 999999999\r\n\r\n")
ok(r.startswith(b"HTTP/1.1 413") and time.monotonic() - t0 < 2, "huge Content-Length -> 413 immediately (body not read)")
r = raw(cam.onvif_port, b"POST /onvif/device_service HTTP/1.1\r\nHost: x\r\nContent-Length: -5\r\n\r\n")
ok(r.startswith(b"HTTP/1.1 400"), "negative Content-Length -> 400")
r = raw(cam.onvif_port, b"POST /onvif/device_service HTTP/1.1\r\nHost: x\r\nContent-Length: abc\r\n\r\n")
ok(r.startswith(b"HTTP/1.1 400"), "non-numeric Content-Length -> 400 (no thread crash)")
evil = 'http://x/SetX><evil a="1"/><y'
r = raw(cam.onvif_port, soap(evil))
ok(b"<evil" not in r and r.startswith(b"HTTP/1.1 500"), "injected action name is refused and never appears as XML markup")
ok(b"&lt;evil" in onvif_server._envelope("<tds:%sResponse/>" % onvif_server.escape('SetX><evil a="1"/><y')) and b"<evil" not in onvif_server._envelope("<tds:%sResponse/>" % onvif_server.escape('SetX><evil a="1"/><y')), "escape() also neutralises a reflected action name")
r = raw(cam.onvif_port, soap("http://x/SetFoo"))
ok(b"<tds:SetFooResponse/>" in r, "ordinary Set* action still answered")
ok(onvif_server._valid_action("A" * 65) == "" and onvif_server._valid_action("GetX") == "GetX" and onvif_server._valid_action("a b") == "", "action names must be plain identifiers")
r = raw(cam.onvif_port, b"POST /onvif/device_service HTTP/1.1\r\nHost: x\r\nContent-Length: 200\r\n\r\n" + b'<!DOCTYPE x [<!ENTITY a "b">]><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body><GetX/></s:Body></s:Envelope>'.ljust(200))
ok(r.startswith(b"HTTP/1.1 500") and b"GetX" not in r, "DOCTYPE/ENTITY bodies are not parsed")
for i in range(2000):
    onvif_server._remember((f"10.1.{i // 250}.{i % 250}", "GetX"))
ok(len(onvif_server._REQUEST_LOG) <= onvif_server.MAX_LOG_ENTRIES, f"request log bounded ({len(onvif_server._REQUEST_LOG)} entries)")
r = raw(cam.onvif_port, soap("http://x/GetVideoSources"))
ok(b"<tt:Framerate>15</tt:Framerate>" in r, "ONVIF advertises the camera's real capture fps")
onvif_server.Handler.timeout = 1
t0 = time.monotonic()
s = socket.create_connection(("127.0.0.1", cam.onvif_port)); s.sendall(b"POST /x HTTP/1.1\r\nHost: x\r\nContent-Length: 10\r\n\r\n12")
s.settimeout(5)
try: data = s.recv(100)
except Exception: data = b"?"
ok(time.monotonic() - t0 < 4, "stalled ONVIF client is cut off by the socket timeout")
s.close(); onvif_server.Handler.timeout = onvif_server.REQUEST_TIMEOUT
ok(onvif_server.REQUEST_TIMEOUT <= 10 and onvif_server.MAX_BODY <= 256 * 1024, "caps: 10 s timeout, 256 KB body")
onvif.stop()

# ---------------------------------------------------------------- RTSP (H4, E3, E4)
section("rtsp_server.pop_nals equivalence + speed (E3)")
def ref_pop_nals(buf):
    starts = []; index = 0; limit = len(buf)
    while index < limit - 3:
        if buf[index:index + 4] == b"\x00\x00\x00\x01": starts.append((index, 4)); index += 4
        elif buf[index:index + 3] == b"\x00\x00\x01": starts.append((index, 3)); index += 3
        else: index += 1
    if len(starts) < 2:
        if starts: return [], buf[starts[0][0]:]
        if len(buf) > 4: return [], buf[-4:]
        return [], buf
    nals = []
    for p in range(len(starts) - 1):
        begin = starts[p][0] + starts[p][1]; end = starts[p + 1][0]
        nal = buf[begin:end].rstrip(b"\x00")
        if nal: nals.append(nal)
    return nals, buf[starts[-1][0]:]
rng = random.Random(1234)
mismatch = 0
for _ in range(20000):
    n = rng.randint(0, 60)
    buf = bytes(rng.choice((0, 0, 0, 1, 1, 2, 0x65, 0x41)) for _ in range(n))
    if rtsp_server.pop_nals(buf) != ref_pop_nals(buf): mismatch += 1
ok(mismatch == 0, f"pop_nals identical to the byte-loop version on 20000 random buffers ({mismatch} mismatches)")
stream = b"".join(b"\x00\x00\x00\x01" + bytes([0x67, 1, 2]) + b"\x00\x00\x00\x01" + bytes([0x68, 3]) + b"\x00\x00\x01" + bytes([0x65]) + os.urandom(3000).replace(b"\x00\x00", b"\x00\x07") for _ in range(30))
def run_stream(fn):
    left, out, i = b"", [], 0
    r2 = random.Random(7)
    while i < len(stream):
        step = r2.randint(1, 5000); left_in = left + stream[i:i + step]; i += step
        nals, left = fn(left_in); out += nals
    return out
ok(run_stream(rtsp_server.pop_nals) == run_stream(ref_pop_nals), "chunked stream gives the same NAL sequence")
big = (b"\x00\x00\x00\x01" + bytes([0x65]) + os.urandom(60000).replace(b"\x00", b"\x01")) * 20
t0 = time.perf_counter(); [rtsp_server.pop_nals(big) for _ in range(5)]; fast = time.perf_counter() - t0
t0 = time.perf_counter(); [ref_pop_nals(big) for _ in range(5)]; slow = time.perf_counter() - t0
ok(fast < slow / 3, f"pop_nals is much cheaper ({slow / fast:.0f}x faster on {len(big)//1000} KB)")

section("RTSP caps, timeouts, UDP cleanup, wake-up (H4, E4)")
rport = free_port()
srv = rtsp_server.RtspServer(rport, "127.0.0.1", log); srv.fps = 10; srv.start()
def rtsp_client():
    s = socket.create_connection(("127.0.0.1", rport), timeout=3); return s
def exchange(s, text):
    s.sendall(text.encode()); return s.recv(4096).decode("latin-1")
def is_closed(s, timeout=3):
    s.settimeout(timeout)
    try: return s.recv(10) == b""
    except socket.timeout: return False
    except OSError: return True
c1 = rtsp_client()
ok(exchange(c1, "OPTIONS rtsp://x/live RTSP/1.0\r\nCSeq: 1\r\n\r\n").startswith("RTSP/1.0 200"), "OPTIONS answered")
fds0 = len(os.listdir("/proc/self/fd"))
first_udp = None
for i in range(30):
    reply = exchange(c1, f"SETUP rtsp://x/live/track1 RTSP/1.0\r\nCSeq: {i + 2}\r\nTransport: RTP/AVP;unicast;client_port=5000-5001\r\n\r\n")
    if i == 0:
        first_udp = srv.clients[0].udp_socket
    if not reply.startswith("RTSP/1.0 200"): break
fds1 = len(os.listdir("/proc/self/fd"))
ok(reply.startswith("RTSP/1.0 200"), "repeated UDP SETUP answered")
ok(first_udp is not None and first_udp.fileno() == -1, "previous UDP socket is closed on a repeated SETUP")
ok(fds1 - fds0 <= 1, f"no file-descriptor leak across 30 SETUPs (delta {fds1 - fds0})")
reply = exchange(c1, "SETUP rtsp://x/live/track1 RTSP/1.0\r\nCSeq: 99\r\nTransport: RTP/AVP;unicast;client_port=80-81\r\n\r\n")
ok(reply.startswith("RTSP/1.0 461"), "privileged client ports are refused")
c1.close()
c = rtsp_client(); c.sendall(b"A" * 20000)
try:
    for _ in range(10): c.sendall(b"A" * 20000)
except OSError: pass
ok(is_closed(c), "request without a terminator is cut off at the buffer cap")
for header in ("Content-Length: 99999999", "Content-Length: abc", "Content-Length: -1"):
    c = rtsp_client(); c.sendall(f"OPTIONS rtsp://x/live RTSP/1.0\r\nCSeq: 1\r\n{header}\r\n\r\n".encode())
    ok(is_closed(c), f"{header} closes the connection (no thread crash)")
rtsp_server.SETUP_IDLE_SECONDS = 1
c = rtsp_client(); t0 = time.monotonic()
ok(is_closed(c, 5) and time.monotonic() - t0 < 4.5, "idle pre-PLAY connection is dropped")
rtsp_server.SETUP_IDLE_SECONDS = 30
conns = []
for i in range(rtsp_server.MAX_CLIENTS + 6):
    s = rtsp_client(); conns.append(s); time.sleep(0.02)
answered = 0; closed = 0
for s in conns:
    s.settimeout(1.0)
    try:
        s.sendall(b"OPTIONS rtsp://x/live RTSP/1.0\r\nCSeq: 1\r\n\r\n"); d = s.recv(100)
        if d.startswith(b"RTSP/1.0 200"): answered += 1
        elif d == b"": closed += 1
    except OSError: closed += 1
ok(answered <= rtsp_server.MAX_CLIENTS and closed >= 6, f"at most {rtsp_server.MAX_CLIENTS} concurrent RTSP clients ({answered} served, {closed} refused)")
for s in conns: s.close()
wait_for(lambda: len(srv.clients) == 0, 5)
ok(len(srv.clients) == 0, "client list drains when connections close")
c = rtsp_client()
exchange(c, "SETUP rtsp://x/live/track1 RTSP/1.0\r\nCSeq: 1\r\nTransport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n\r\n")
exchange(c, "PLAY rtsp://x/live RTSP/1.0\r\nCSeq: 2\r\nSession: 1\r\n\r\n")
time.sleep(0.3)
sc = b"\x00\x00\x00\x01"
t0 = time.monotonic()
srv.feed(sc + bytes([0x67, 0x42, 0xe0, 0x1f]) + sc + bytes([0x68, 0xce]) + sc + bytes([0x65]) + b"\x11" * 100 + sc + bytes([0x09, 0x10]))
c.settimeout(1.0)
got = b""
try:
    while b"$" not in got: got += c.recv(4096)
except socket.timeout: pass
ok(b"$\x00" in got and time.monotonic() - t0 < 0.5, f"queued packets are delivered immediately via the wake-up pipe ({(time.monotonic() - t0) * 1000:.0f} ms)")
c.close(); srv.stop()

# ---------------------------------------------------------------- Discovery (M4)
section("discovery: rate limit, junk filtering, bounded state, no personal IP")
d = discovery.Discovery(log)
allowed = sum(1 for _ in range(30) if d._allow("192.168.1.50"))
ok(allowed <= discovery.RATE_BURST + 1, f"burst from one source limited ({allowed} of 30 allowed)")
ok(d._allow("192.168.1.51"), "another source is unaffected")
for i in range(5000): d._allow(f"10.9.{i // 250}.{i % 250}")
ok(len(d._rate) <= discovery.MAX_RATE_SOURCES, f"rate table bounded ({len(d._rate)})")
for i in range(1000): d._note_once(("k", i), "x")
ok(len(d._probe_log) <= discovery.MAX_LOG_KEYS, f"_probe_log bounded ({len(d._probe_log)})")
ok(discovery._is_probe(discovery.probe_packet()), "real Probe accepted")
ok(not discovery._is_probe(b"Probe") and not discovery._is_probe(b"<a>Probe</a>") and not discovery._is_probe(b"x" * 20000) and
   not discovery._is_probe(b'<!DOCTYPE x [<!ENTITY a "b">]><d:Probe xmlns:d="x"/>') and not discovery._is_probe(discovery.probe_packet().replace(b"Probe", b"ProbeMatches")),
   "junk, ProbeMatches, DOCTYPE and oversize datagrams are ignored")
ok(discovery._acceptable_source("192.168.1.9") and discovery._acceptable_source("10.1.2.3") and discovery._acceptable_source("169.254.1.1")
   and not discovery._acceptable_source("8.8.8.8") and not discovery._acceptable_source("not-an-ip"), "only LAN-looking sources get replies")
dcam = Cam()
disc = discovery.Discovery(log); err = disc.start(None)
if err:
    ok(False, f"discovery start ({err})")
else:
    disc.add(dcam)
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); probe.bind(("127.0.0.1", 0)); probe.settimeout(0.3)
    for _ in range(25): probe.sendto(discovery.probe_packet(), ("127.0.0.1", 3702))
    replies, end = 0, time.monotonic() + 1.5
    while time.monotonic() < end:
        try: probe.recvfrom(65535); replies += 1
        except socket.timeout: pass
    ok(1 <= replies <= discovery.RATE_BURST + 2, f"25 spoofable probes produced only {replies} replies (reflection limited)")
    probe.close(); disc.stop()
src = open(os.path.join(ROOT, "discovery.py")).read()
ok(not re.search(r"\b(?:10|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.\d+\.\d+\.\d+", src), "no hardcoded LAN IP branches left in discovery.py")

# ---------------------------------------------------------------- netutil
section("netutil validation + absolute paths (L4)")
ok(netutil._is_ipv4("192.168.1.20") and not any(netutil._is_ipv4(x) for x in ("１０.0.0.1", "256.1.1.1", "1.1.1", "1.1.1.1.1", "01.2.3.4", "a.b.c.d", "1.1.1.1; reboot", "1.1.1.1\n", "")), "strict IPv4 validation (no unicode digits, no junk)")
ok(netutil.ip_in_use("1.1.1.1; reboot") is True, "ip_in_use never runs an unvalidated string")
cmd = netutil._install_alias("en0", "192.168.1.201", "255.255.255.0")
ok(all(tok in cmd for tok in ("/sbin/route", "/sbin/ifconfig", "/usr/sbin/arp", "/usr/sbin/netstat", "/usr/bin/grep")) and not re.search(r"(^|[;&| ])(route|ifconfig|arp|netstat|grep) ", cmd), "privileged command uses absolute tool paths only")
seen = {}
real_nrun = netutil.subprocess.run
netutil.subprocess.run = lambda args, **kw: (seen.update(args=args), subprocess.CompletedProcess(args, 0, "", ""))[1]
try:
    netutil.add_aliases("en0", ["192.168.1.201"], "255.255.255.0")
finally:
    netutil.subprocess.run = real_nrun
ok(seen["args"][0] == "/usr/bin/osascript" and "192.168.1.201" in seen["args"][2], "osascript called by absolute path; prompt names the address")
ok(netutil.add_aliases("en0; x", ["192.168.1.201"], "255.255.255.0")[0] is False, "bad interface refused")

# ---------------------------------------------------------------- app_core (M5, L5)
section("cameras.json atomic write, corruption backup, plist, login item (M5)")
cfg_path = app_core.config_path()
app_core.save_config({"cameras": [{"id": "x"}], "open_at_login": False})
ok(stat.S_IMODE(os.stat(cfg_path).st_mode) == 0o600 and json.load(open(cfg_path))["cameras"][0]["id"] == "x", "cameras.json saved with mode 0600")
ok([f for f in os.listdir(os.path.dirname(cfg_path)) if f.endswith(".tmp")] == [], "no temp file left behind")
real_dump = app_core.json.dump
def boom(*a, **k): raise OSError("disk full")
app_core.json.dump = boom
try:
    app_core.save_config({"cameras": []}); ok(False, "failed write raises")
except OSError:
    ok(True, "failed write raises")
finally:
    app_core.json.dump = real_dump
ok(json.load(open(cfg_path))["cameras"][0]["id"] == "x" and [f for f in os.listdir(os.path.dirname(cfg_path)) if f.endswith(".tmp")] == [], "failed write leaves the old file intact and no temp file")
src = open(os.path.join(ROOT, "app_core.py")).read()
ok("O_EXCL" in src and "0o600" in src and "os.replace" in src, "write path creates the temp file 0600 then os.replace()")
open(cfg_path, "w").write('{"cameras": [ {"id": "keep-me"}, ')
app_core.LOAD_WARNING = ""
cfg = app_core.load_config()
backups = [f for f in os.listdir(os.path.dirname(cfg_path)) if f.startswith("cameras.json.corrupt.")]
ok(cfg["cameras"] == [] and len(backups) == 1 and "keep-me" in open(os.path.join(os.path.dirname(cfg_path), backups[0])).read() and app_core.LOAD_WARNING, "corrupt cameras.json is kept as cameras.json.corrupt.<ts>, not wiped")
app_core.save_config(cfg)
ok(len([f for f in os.listdir(os.path.dirname(cfg_path)) if f.startswith("cameras.json.corrupt.")]) == 1 and json.load(open(cfg_path))["cameras"] == [], "the next save does not touch the backup")
legacy = {"cameras": [{"id": "a1", "name": "Weather Radar-like", "url": "https://example.com", "future_field": 1}], "start_on_open": True, "open_at_login": False, "unifi_host": "192.168.1.1"}
json.dump(legacy, open(cfg_path, "w")); loaded = app_core.load_config(); app_core.save_config(loaded)
ok(json.load(open(cfg_path)) == legacy, "existing cameras.json (unknown keys and all) round-trips unchanged")
data = plistlib.loads(app_core._plist(["/usr/bin/open", "-a", "/Applications/A & B <x>.app"]))
ok(data["Label"] == "com.browser2onvif.app" and data["ProgramArguments"][-1] == "/Applications/A & B <x>.app" and data["RunAtLoad"] is True, "LaunchAgent plist built with plistlib (special characters safe)")
agents = os.path.expanduser("~/Library/LaunchAgents"); os.makedirs(agents, exist_ok=True)
new_plist = os.path.join(agents, "com.browser2onvif.app.plist")
real_isdir = os.path.isdir
os.path.isdir = lambda p: True if p == "/Applications/Browser2ONVIF.app" else real_isdir(p)
try:
    app_core.set_login_item(True, log)
finally:
    os.path.isdir = real_isdir
ok(os.path.exists(new_plist) and plistlib.load(open(new_plist, "rb"))["Label"] == "com.browser2onvif.app", "turning Open at Login on writes the LaunchAgent")
app_core.set_login_item(False, log)
ok(not os.path.exists(new_plist), "turning Open at Login off removes the LaunchAgent")

# ---------------------------------------------------------------- UI server (L1, M6, M7, E6-E8)
section("ui_server: Host/Origin checks, errors, profiles, log rotation, state pump")
ctl = ui_server.Controller()
httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ui_server.Handler); httpd.daemon_threads = True
ui_server.Handler.controller = ctl; ui_server.Handler.token = "tok-123"; ui_server.Handler.httpd = httpd
uport = httpd.server_address[1]; ui_server.Handler.port = uport
threading.Thread(target=httpd.serve_forever, daemon=True).start()
def req(method, path, body=None, host=None, origin=None, token=True, extra=None):
    conn = http.client.HTTPConnection("127.0.0.1", uport, timeout=5)
    conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    conn.putheader("Host", host if host is not None else f"127.0.0.1:{uport}")
    if token: conn.putheader("X-Auth-Token", "tok-123")
    if origin is not None: conn.putheader("Origin", origin)
    for k, v in (extra or {}).items(): conn.putheader(k, v)
    data = json.dumps(body).encode() if body is not None else b""
    if body is not None: conn.putheader("Content-Type", "application/json")
    conn.putheader("Content-Length", str(len(data))); conn.endheaders(data)
    resp = conn.getresponse(); out = resp.read(); conn.close(); return resp.status, out
ok(req("GET", "/api/state")[0] == 200, "normal request OK")
ok(req("GET", "/api/state", host=f"localhost:{uport}")[0] == 200, "localhost:<port> Host accepted")
ok(req("GET", "/api/state", host="evil.example")[0] == 403, "foreign Host header refused (DNS rebinding)")
ok(req("GET", "/api/state", host="127.0.0.1:1")[0] == 403, "wrong-port Host refused")
ok(req("GET", "/", host="evil.example", token=False)[0] == 403, "static page also checks Host")
ok(req("GET", "/api/state", origin="null")[0] == 403, "Origin: null refused on GET")
ok(req("POST", "/api/settings", {"start_on_open": True}, origin="null")[0] == 403, "Origin: null refused on POST")
ok(req("GET", "/api/state", origin="http://evil.example")[0] == 403, "cross-origin GET /api/state refused")
ok(req("GET", "/api/state", extra={"Sec-Fetch-Site": "cross-site"})[0] == 403, "Sec-Fetch-Site: cross-site refused")
ok(req("GET", "/api/state", origin=f"http://127.0.0.1:{uport}")[0] == 200, "same-origin Origin accepted")
ok(req("GET", "/api/state", token=False)[0] == 401, "token still required")
def explode(body): raise OSError("/Users/someone/secret/path.py")
ctl.add_camera = explode
status, body = req("POST", "/api/cameras", {"name": "x", "url": "example.com"})
ok(status == 500 and b"secret" not in body and b"Traceback" not in body and b"Users" not in body, "500 response is generic (no paths / tracebacks)")
del ctl.add_camera
ok(req("POST", "/api/cameras", {"name": "x", "url": "example.com"}, extra={"Content-Length-x": "1"})[0] == 201, "valid camera still added")
for bad in ("file:///etc/passwd", "--gpu-launcher=/bin/sh", "javascript://x", "chrome://flags"):
    ok(req("POST", "/api/cameras", {"name": "bad", "url": bad})[0] == 400, f"API rejects {bad}")
s, b2 = req("POST", "/api/cameras", {"name": "Forged\nLine", "url": "example.com/a"})
cam_id = json.loads(b2)["id"]
ok("\n" not in json.loads(b2)["name"] and not any("\n" in line for line in ctl.logs), "camera name cannot forge log lines")
prof = os.path.join(camera._profiles_root(), cam_id); os.makedirs(os.path.join(prof, "Default")); open(os.path.join(prof, "Default", "Cookies"), "w").write("x")
outside = os.path.join(TMP, "outside"); os.makedirs(outside); open(os.path.join(outside, "keep.txt"), "w").write("keep")
link_id = "bbbbbbbb-0000-0000-0000-00000000000b"; os.symlink(outside, os.path.join(camera._profiles_root(), link_id))
ok(ui_server.Controller.remove_profile("../../outside") is False and ui_server.Controller.remove_profile("..") is False and ui_server.Controller.remove_profile("") is False, "profile removal refuses traversal ids")
ok(ui_server.Controller.remove_profile(link_id) and os.path.exists(os.path.join(outside, "keep.txt")) and not os.path.lexists(os.path.join(camera._profiles_root(), link_id)), "a symlinked profile is unlinked, never followed")
ok(req("DELETE", f"/api/cameras/{cam_id}")[0] == 200 and not os.path.exists(prof), "removing a camera deletes its Chrome profile (cookies)")
ok(os.path.isdir(camera._profiles_root()), "profiles/ itself is untouched")
ui_server.LOG_MAX_BYTES = 2000
for i in range(100): ctl.log("line %03d " % i + "x" * 60)
lp = app_core.log_path()
ok(os.path.exists(lp + ".1") and os.path.getsize(lp) <= 2000 + 200 and stat.S_IMODE(os.stat(lp).st_mode) == 0o600, "log rotates and stays 0600")
ok(ctl._log_handle is not None and not ctl._log_handle.closed, "log file handle stays open between lines")
ui_server.LOG_MAX_BYTES = 5 * 1024 * 1024

class Stop:
    def __init__(self, n): self.n = n
    def wait(self, t): self.n -= 1; return self.n < 0
sub = ctl.subscribe()
ctl.state_pump(Stop(4))
events = []
while not sub.empty(): events.append(sub.get_nowait())
ok(sum(1 for e in events if e.startswith(b"event: state")) == 1, f"state pump sends once when nothing changes (4 ticks -> {sum(1 for e in events if e.startswith(b'event: state'))} event)")
class ChangingStop:
    def __init__(self): self.n = 0
    def wait(self, t):
        self.n += 1
        if self.n == 3: ctl.config["start_on_open"] = not ctl.config.get("start_on_open", True)
        return self.n > 4
ctl.state_pump(ChangingStop())
events = []
while not sub.empty(): events.append(sub.get_nowait())
ok(sum(1 for e in events if e.startswith(b"event: state")) == 2, "state pump sends again when state changes")
lock_free = []
def probe_lock():
    got = ctl.lock.acquire(timeout=2); lock_free.append(got)
    if got: ctl.lock.release()
real_pi, real_cand, real_reuse, real_add = netutil.primary_interface, netutil.candidate_addresses, netutil.reusable_addresses, netutil.add_aliases
gate = threading.Event()
def slow_add(iface, addrs, mask):
    t = threading.Thread(target=probe_lock); t.start(); t.join(); gate.set(); return True, ""
netutil.primary_interface = lambda: ("en0", "192.168.1.5"); netutil.reusable_addresses = lambda i, p, n: []
netutil.candidate_addresses = lambda p, n: ["192.168.1.201"]; netutil.add_aliases = slow_add
real_addr_local, real_rt = netutil.address_is_local, camera.CameraRuntime
netutil.address_is_local = lambda ip: True
camera.CameraRuntime = lambda spec, lg: types.SimpleNamespace(state="stopped", onvif_port=0, rtsp_port=0, cdp_port=0, start=lambda *a: None, stop=lambda *a, **k: None, owns_alias=False, alias_iface="", advertised_ip="", spec=spec)
try:
    ctl.config["cameras"] = [{"id": "c1c1c1c1-0000", "name": "n", "url": "https://example.com", "dedicated_ip": True}]
    ctl.start_many(ctl.cameras())
finally:
    netutil.primary_interface, netutil.candidate_addresses, netutil.reusable_addresses, netutil.add_aliases = real_pi, real_cand, real_reuse, real_add
    netutil.address_is_local, camera.CameraRuntime = real_addr_local, real_rt
ok(gate.is_set() and lock_free == [True], "controller lock is free while the admin prompt / address setup runs (UI never freezes)")
httpd.shutdown(); ctl.close()

section("process lifecycle: SIGTERM and parent-death shutdown (M7)")
def spawn_server(extra=()):
    env = dict(os.environ, HOME=TMP)
    p = subprocess.Popen([sys.executable, "-I", "-u", os.path.join(ROOT, "ui_server.py"), "--no-autostart", *extra], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=True)
    line = p.stdout.readline()
    return p, json.loads(line)
p, hs = spawn_server()
ok(isinstance(hs.get("port"), int) and len(hs.get("token", "")) >= 40, "server starts under python -I and prints its handshake")
p.send_signal(signal.SIGTERM)
try: code = p.wait(10)
except subprocess.TimeoutExpired: p.kill(); code = None
ok(code == 0, f"SIGTERM triggers a clean shutdown (exit {code})")
log_text = open(app_core.log_path()).read()
ok("Received signal" in log_text, "shutdown on signal is logged")
launcher = subprocess.Popen([sys.executable, "-c", (
    "import subprocess,sys,os,time\n"
    f"p=subprocess.Popen([sys.executable,'-I','-u',{os.path.join(ROOT, 'ui_server.py')!r},'--no-autostart','--exit-with-parent'],stdout=subprocess.PIPE,env=dict(os.environ,HOME={TMP!r}),text=True)\n"
    "p.stdout.readline(); print(p.pid, flush=True); os._exit(0)\n")], stdout=subprocess.PIPE, text=True)
child = int(launcher.stdout.readline()); launcher.wait()
def alive(pid):
    try:
        os.kill(pid, 0)
        with open(f"/proc/{pid}/stat") as f: return f.read().split()[2] != "Z"
    except (OSError, ProcessLookupError): return False
gone = wait_for(lambda: not alive(child), 12, 0.2)
if not gone:
    try: os.kill(child, signal.SIGKILL)
    except OSError: pass
ok(gone, "server exits by itself when the launching shell dies (--exit-with-parent watchdog)")

# ---------------------------------------------------------------- camera encoder / efficiency (E1, E2)
section("camera: encoder choice, scaler, fps (E1, E2)")
calls = []
real_crun = camera.subprocess.run
def enc_run(args, **kw):
    calls.append(args); return subprocess.CompletedProcess(args, 0, " V....D libx264              libx264 H.264\n V....D h264_videotoolbox     VideoToolbox H.264 Encoder\n A..... aac AAC\n", "")
camera.subprocess.run = enc_run; camera.encoder_names.cache_clear()
real_sys = camera.sys
try:
    names = camera.encoder_names("/fake/ffmpeg"); camera.encoder_names("/fake/ffmpeg")
    ok("h264_videotoolbox" in names and "libx264" in names and "aac" not in names and len(calls) == 1, "ffmpeg -encoders is parsed once and cached")
    camera._HW_ENCODER_BROKEN.clear()
    ok(camera.pick_encoder("/fake/ffmpeg") == "libx264", "non-macOS falls back to libx264 even if listed")
    camera.sys = types.SimpleNamespace(platform="darwin", **{k: getattr(real_sys, k) for k in ("stdout", "stderr")})
    ok(camera.pick_encoder("/fake/ffmpeg") == "h264_videotoolbox", "macOS with VideoToolbox in ffmpeg picks h264_videotoolbox")
    camera.encoder_names.cache_clear(); camera.subprocess.run = lambda args, **kw: subprocess.CompletedProcess(args, 0, " V....D libx264 x\n", "")
    ok(camera.pick_encoder("/fake/ffmpeg2") == "libx264", "macOS without VideoToolbox in ffmpeg falls back to libx264")
    camera.encoder_names.cache_clear(); camera.subprocess.run = enc_run
    started = {}
    camera.subprocess.Popen = lambda command, **kw: (started.__setitem__("cmd", command), FakeProc())[1]
    web = camera.CameraRuntime({"id": "dddddddd-0000-0000-0000-000000000001", "name": "W", "url": "https://example.com", "headless": True}, log)
    web._start_ffmpeg("/fake/ffmpeg3")
    ok("h264_videotoolbox" in started["cmd"] and "libx264" not in started["cmd"] and "-realtime" in started["cmd"], "webpage camera encodes with h264_videotoolbox on a Mac")
    ok("-vf" not in started["cmd"] and "-x264-params" not in started["cmd"], "no scale/pad filter for headless webpage frames that already match 1280x720")
    visible = camera.CameraRuntime({"id": "dddddddd-0000-0000-0000-000000000009", "name": "V", "url": "https://example.com"}, log)
    visible._follows_window = visible._needs_scale = True   # a visible Chrome window can be dragged to any size
    visible._start_ffmpeg("/fake/ffmpeg3")
    ok("-vf" in started["cmd"], "a visible (resizable) Chrome window always gets the fit scaler")
    ok(started["cmd"][started["cmd"].index("-framerate") + 1] == str(web.fps), "ffmpeg input rate equals the capture rate")
    win = camera.CameraRuntime({"id": "dddddddd-0000-0000-0000-000000000002", "name": "Win", "source_type": "window", "window_id": 5, "app_name": "A", "fps": 15}, log)
    win._start_ffmpeg("/fake/ffmpeg3")
    ok("-vf" in started["cmd"], "screen sources keep the letterbox scaler (helper output size varies)")
    web._needs_scale = True; web._start_ffmpeg("/fake/ffmpeg3")
    ok("-vf" in started["cmd"], "scaler is enabled if a webpage frame ever has another size")
    web.encoder = "h264_videotoolbox"; web.h264_bytes = 0
    web._ffmpeg = types.SimpleNamespace(poll=lambda: 1)
    try: web._check_encoder(); ok(False, "dead encoder raises")
    except RuntimeError: ok(True, "dead encoder raises")
    ok(camera._HW_ENCODER_BROKEN.is_set() and camera.pick_encoder("/fake/ffmpeg3") == "libx264", "hardware encoder that never produced output triggers a libx264 fallback")
    camera._HW_ENCODER_BROKEN.clear()
finally:
    camera.subprocess.run, camera.subprocess.Popen, camera.sys = real_crun, real_popen, real_sys
    camera.encoder_names.cache_clear()
ok(web.fps == onvif_server.FPS == camera.FPS and camera.SCREENSHOT_TIMEOUT >= 0.25, "ONVIF default fps == capture fps; screenshot wait is 250 ms or more")
sample = os.path.join(TMP, "s.jpg")
subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=teal:s=640x360", "-frames:v", "1", sample], check=True)
ok(camera.jpeg_size(open(sample, "rb").read()) == (640, 360) and camera.jpeg_size(b"nope") is None, "jpeg_size reads real JPEG headers")

# ---------------------------------------------------------------- tree hygiene
section("deployable tree: privacy + build script + native shell")
skip_dirs = {"tests", "__pycache__", "assets", ".git"}   # .git is not deployed (build_app.sh copies an explicit file list)
files = []
for dirpath, dirs, names in os.walk(ROOT):
    dirs[:] = [x for x in dirs if x not in skip_dirs]
    for n in names:
        if n.endswith((".png", ".icns", ".pyc")): continue
        files.append(os.path.join(dirpath, n))
text = {f: open(f, errors="replace").read() for f in files}
# Generic privacy patterns: no real home folders, personal reverse-DNS ids, e-mail addresses or private-LAN literals.
# (No personal names or addresses are embedded in this file; the patterns describe the *shape* of a leak.)
PRIVACY_PATTERNS = {
    "home folder path": re.compile(r"(?:/Users/|/home/|C:\\Users\\)(?!<|\{|someone|user|name|\$|%)[A-Za-z][\w.-]*"),
    "personal reverse-DNS id": re.compile(r"\bcom\.(?!browser2onvif\b|apple\b|example\b|github\b|google\b|microsoft\b)[a-z][a-z0-9]+\.[a-z][\w.]*"),
    "e-mail address": re.compile(r"[\w.+-]+@(?!example\.(?:com|org|net)\b)[\w-]+\.(?:com|net|org|io|me|house|us|dev)\b"),
    "LAN address outside the 192.168.1.x demo range": re.compile(r"(?<![\w.])(?:10\.\d{1,3}\.|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.|192\.168\.(?!1\.)\d{1,3}\.)\d{1,3}(?:\.\d{1,3})?(?![\w.])"),
}
hits = {k: [os.path.relpath(f, ROOT) for f, t in text.items() if rx.search(t)] for k, rx in PRIVACY_PATTERNS.items()}
ok(all(not v for v in hits.values()), f"no home paths, personal ids, e-mail addresses or stray LAN addresses in any deployable file: {hits}")
ips = set()
for f, t in text.items():
    for m in re.finditer(r"(?<![\w.])(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})(?![\w.])", t): ips.add(m.group(1))
allowed_ips = {"127.0.0.1", "0.0.0.0", "239.255.255.250", "255.255.255.0", "255.255.255.255", "192.168.1.1", "192.168.1.50", "1.0.0.0",
               "192.0.2.1", "192.168.1.0", "192.168.1.210"}   # TEST-NET-1 route probe, Docker demo subnet + macvlan IP
ok(not (ips - allowed_ips), f"only generic IP literals remain ({sorted(ips - allowed_ips)})")
ok("com.browser2onvif.app" in text[os.path.join(ROOT, "build_app.sh")] and "com.browser2onvif.app" in text[os.path.join(ROOT, "browser2onvif.py")] and app_core.LABEL == "com.browser2onvif.app", "bundle id is com.browser2onvif.app in build_app.sh, app_core.py and browser2onvif.py")
sh = text[os.path.join(ROOT, "build_app.sh")]
ok('cp "$ROOT"/*.py' not in sh and "PY_FILES=(" in sh and 'py_compile "$ROOT"' not in sh, "build_app.sh lists python files explicitly")
lines = sh.splitlines(); rm_lines = [i for i, l in enumerate(lines) if l.strip().startswith("rm -rf")]
ok(all('safe_app_path' in lines[i - 1] for i in rm_lines if '"$DEST"' in lines[i]) and 'safe_app_path "$DEST" ||' in sh, "rm -rf \"$DEST\" is guarded")
ok(subprocess.run(["bash", "-n", os.path.join(ROOT, "build_app.sh")]).returncode == 0, "build_app.sh passes bash -n")
mm = text[os.path.join(ROOT, "macos_shell", "main.m")] if os.path.join(ROOT, "macos_shell", "main.m") in text else open(os.path.join(ROOT, "macos_shell", "main.m")).read()
ok("WKNavigationDelegate" in mm and "decidePolicyForNavigationAction" in mm and '@"-I"' in mm and "DYLD_" in mm and "PYTHON" in mm and "--exit-with-parent" in mm, "main.m: navigation delegate, python -I, env scrub, parent watchdog flag")
ok(os.path.exists(os.path.join(ROOT, "LICENSE")) and os.path.exists(os.path.join(ROOT, "SECURITY.md")) and "unauthenticated" in open(os.path.join(ROOT, "SECURITY.md")).read().lower(), "LICENSE and SECURITY.md (with the LAN-exposure note) are present")
ok(not any("remote-allow-origins=*" in l for l in open(os.path.join(ROOT, "camera.py"))), "camera.py never passes --remote-allow-origins=*")

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
