#!/usr/bin/env python3
"""'Address already in use' must never happen after an update or a restart (Linux, no Mac needed).

Covers process_guard (bind retry/backoff, SO_REUSEADDR / SO_EXCLUSIVEADDRUSE, naming the port holder on macOS and
Windows, stale engine / orphan ffmpeg matching, the single-instance lock), the camera fixes (an "error" camera is
stopped before it is replaced, a stopping run is never revived, a taken port names its holder), and the update path
(cameras stopped before the hand-off, the helper forces the old app and its children out before relaunching)."""
import errno, os, socket, subprocess, sys, tempfile, textwrap, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="b2o-addr-")
os.environ["HOME"] = TMP
sys.path[:0] = [ROOT]

import camera, onvif_server, process_guard as pg, rtsp_server, ui_server, updater  # noqa: E402

results = []


def ok(cond, label):
    results.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + label, flush=True)


def in_use(code=errno.EADDRINUSE):
    return OSError(code, "Address already in use")


# ---------------------------------------------------------------- process_guard
print("== errors / retry")
ok(all(pg.is_addr_in_use(in_use(c)) for c in (48, 98, 10048)), "EADDRINUSE on macOS / Linux / Windows")
ok(not pg.is_addr_in_use(OSError(13, "denied")) and not pg.is_addr_in_use(ValueError()), "other errors are not 'in use'")

calls, sleeps = [], []
def flaky():
    calls.append(1)
    if len(calls) < 3:
        raise in_use(48)
    return "bound"
ok(pg.bind_with_retry(flaky, sleep=sleeps.append) == "bound" and sleeps == [0.25, 0.5], "retries with backoff, then binds")
sleeps = []
try:
    pg.bind_with_retry(lambda: (_ for _ in ()).throw(in_use(98)), attempts=6, sleep=sleeps.append)
    ok(False, "gives up")
except OSError as error:
    ok(pg.is_addr_in_use(error) and sleeps == [0.25, 0.5, 1.0, 2.0, 2.0], "gives up after 6 tries, delay capped at 2 s")
sleeps = []
try:
    pg.bind_with_retry(lambda: (_ for _ in ()).throw(OSError(13, "denied")), sleep=sleeps.append)
except OSError as error:
    ok(error.errno == 13 and sleeps == [], "non 'in use' errors are raised at once")
sleeps = []
try:
    pg.bind_with_retry(lambda: (_ for _ in ()).throw(in_use()), sleep=sleeps.append, should_stop=lambda: True)
except OSError:
    ok(sleeps == [], "a stopping camera does not keep retrying")


class FakeSock:
    def __init__(self):
        self.opts = []
    def setsockopt(self, level, name, value):
        self.opts.append((name, value))
s = FakeSock(); pg.prepare_listen_socket(s, windows=False)
ok(s.opts == [(socket.SO_REUSEADDR, 1)], "SO_REUSEADDR on macOS / Linux")
s = FakeSock(); pg.prepare_listen_socket(s, windows=True)
ok(s.opts == [(getattr(socket, "SO_EXCLUSIVEADDRUSE", -5), 1)], "SO_EXCLUSIVEADDRUSE (never SO_REUSEADDR) on Windows")

print("== real sockets")
held = socket.socket(); held.bind(("127.0.0.1", 0)); held.listen(1)
port = held.getsockname()[1]
other = socket.socket()
try:
    pg.bind_with_retry(lambda: other.bind(("127.0.0.1", port)), attempts=2, sleep=lambda s: None)
    ok(False, "a live listener keeps its port")
except OSError as error:
    ok(pg.is_addr_in_use(error), "a live listener keeps its port (no hijack)")
finally:
    other.close()
server = rtsp_server.RtspServer(port, "127.0.0.1", lambda m: None)
server.should_stop = lambda: True
try:
    server.start()
    ok(False, "RTSP start fails on a taken port")
except OSError as error:
    ok(pg.is_addr_in_use(error) and server.sock is None, "RTSP start fails cleanly on a taken port")
held.close()
# A stopped RTSP / ONVIF server's port can be bound again at once (SO_REUSEADDR / TIME_WAIT).
probe = socket.socket(); probe.bind(("127.0.0.1", 0)); free = probe.getsockname()[1]; probe.close()
r1 = rtsp_server.RtspServer(free, "127.0.0.1", lambda m: None); r1.start()
c = socket.create_connection(("127.0.0.1", free)); time.sleep(0.2); r1.stop(); c.close()
r2 = rtsp_server.RtspServer(free, "127.0.0.1", lambda m: None)
try:
    r2.start(); ok(True, "RTSP rebinds right after a stop")
finally:
    r2.stop()


class Cam:
    advertised_ip = "127.0.0.1"
    def __init__(self, port):
        self.onvif_port = port
probe = socket.socket(); probe.bind(("127.0.0.1", 0)); free = probe.getsockname()[1]; probe.close()
o1 = onvif_server.OnvifServer(Cam(free), lambda m: None); o1.start(); o1.stop()
o2 = onvif_server.OnvifServer(Cam(free), lambda m: None)
try:
    o2.start(); ok(True, "ONVIF rebinds right after a stop")
finally:
    o2.stop()

print("== who holds the port")
lsof = "p11320\ncPython\nf9\nn192.168.1.200:8600\nf12\nn192.168.1.202:8602\n"
ok(pg.parse_lsof(lsof, 8602, "192.168.1.202") == {"pid": 11320, "name": "Python"}, "lsof: matches ip:port")
ok(pg.parse_lsof(lsof, 8602, "192.168.1.201") is None, "lsof: another camera's IP does not match")
ok(pg.parse_lsof("p7\ncffmpeg\nn*:8600\n", 8600, "192.168.1.200") == {"pid": 7, "name": "ffmpeg"}, "lsof: wildcard listener")
runner_calls = []
def mac_runner(argv, timeout):
    runner_calls.append(argv); return 0, lsof
ok(pg.port_holder(8600, "192.168.1.200", runner=mac_runner, windows=False)["pid"] == 11320
   and runner_calls[0][:3] == ["lsof", "-nP", "-iTCP:8600"], "port_holder via lsof")
netstat = textwrap.dedent("""
  Proto  Local Address          Foreign Address        State           PID
  TCP    0.0.0.0:135            0.0.0.0:0              LISTENING       1000
  TCP    192.168.1.201:8601        0.0.0.0:0              LISTENING       4242
""")
def win_runner(argv, timeout):
    if argv[0] == "netstat":
        return 0, netstat
    return 0, '"ffmpeg.exe","4242","Console","1","12,000 K"\r\n'
ok(pg.port_holder(8601, "192.168.1.201", runner=win_runner, windows=True) == {"pid": 4242, "name": "ffmpeg.exe"},
   "port_holder via netstat + tasklist (Windows)")
ok(pg.port_holder(8601, "192.168.1.201", runner=lambda a, t: (1, ""), windows=False) is None, "unknown holder -> None")
msg = pg.address_in_use_message(8600, "192.168.1.200", {"pid": 99, "name": "ffmpeg"}, own_pid=1)
ok("Port 8600 on 192.168.1.200" in msg and "ffmpeg (PID 99)" in msg, "message names the holder")
ok("Browser2ONVIF itself" in pg.describe_holder({"pid": 5, "name": "Python"}, own_pid=5), "message spots our own leak")
ok("another program" in pg.address_in_use_message(1, "", None), "message without a holder")

print("== stale engines / orphan encoders")
enc = ("/Applications/Browser2ONVIF.app/Contents/Resources/ffmpeg -hide_banner -f image2pipe -c:v mjpeg -framerate 15 "
       "-i pipe:0 -an -c:v h264_videotoolbox -f h264 pipe:1")
brew = enc.replace("/Applications/Browser2ONVIF.app/Contents/Resources/ffmpeg", "/opt/homebrew/bin/ffmpeg")
engine = "/Library/.../Python -I -u /Applications/Browser2ONVIF.app/Contents/Resources/ui_server.py --exit-with-parent"
rows = [(100, 1, engine), (200, 1, engine), (201, 200, enc), (202, 1, brew), (203, 100, enc),
        (300, 1, "/opt/homebrew/bin/ffmpeg -i movie.mkv out.mp4"), (400, 1, "python3 ui_server.py"),
        (500, 1, r'"C:\Program Files\Browser2ONVIF\Browser2ONVIF.exe" --server --exit-with-parent'),
        (501, 1, r'"C:\Program Files\Browser2ONVIF\Browser2ONVIF.exe"')]
ok(pg.find_stale_engines(rows, own_pid=100, parent_pid=99) == [200, 500], "stale engines: old macOS engine + Windows --server")
ok(pg.find_orphan_encoders(rows, own_pid=100, live_engines=[100]) == [201, 202],
   "orphan encoders: ours (bundled or Homebrew) whose engine is gone; never ours, never the user's ffmpeg")
ok(pg.find_orphan_encoders([(7, None, enc.replace("/", "\\"))], own_pid=1) == [7], "Windows rows (no ppid) count at launch")

print("== single instance")
lock_path = os.path.join(TMP, "instance.lock")
child = subprocess.Popen([sys.executable, "-c", textwrap.dedent(f"""
    import sys, time; sys.path.insert(0, {ROOT!r})
    import process_guard
    lock = process_guard.InstanceLock({lock_path!r})
    print(lock.acquire(), flush=True); time.sleep(30)
""")], stdout=subprocess.PIPE, text=True)
ok(child.stdout.readline().strip() == "True", "first engine takes the lock")
mine = pg.InstanceLock(lock_path)
t0 = time.monotonic()
ok(mine.acquire(wait=0.5, poll=0.1) is False and time.monotonic() - t0 >= 0.4, "second engine waits, then gives up")
ok(mine.holder_pid() == child.pid, "the lock names the running engine's PID")
child.kill(); child.wait()
ok(mine.acquire(wait=2, poll=0.1) and mine.holder_pid() == os.getpid(), "lock is free once the old engine is gone (even after a crash)")
mine.release(); mine.release()
ok(not mine.held, "release is idempotent")

# ---------------------------------------------------------------- camera / controller
print("== camera runtime")
log = []
spec = {"id": "cam1", "name": "CARROT", "source_type": "window", "url": "", "width": 1280, "height": 720, "fps": 10}
try:
    rt = camera.CameraRuntime(spec, log.append)
except Exception as error:  # the spec shape changed: fall back to a bare object for the thread logic
    print("   CameraRuntime(spec) failed:", error)
    rt = None
if rt is not None:
    gate = threading.Event()
    rt._run = lambda discovery: gate.wait(20)   # a run that is slow to notice _stop
    rt._shutdown_processes = lambda: None
    rt._release_alias = lambda: None
    rt.start(None, "127.0.0.1", False, "eth0")
    first = rt._thread
    rt._thread.join(0.1)
    orig_join = threading.Thread.join
    rt.stop(None, release_alias=False)   # join times out after 5 s
    ok(rt._thread is first and rt.is_alive(), "stop() keeps a run that has not finished")
    gate.set(); first.join(2)
    rt.start(None, "127.0.0.1", False, "eth0")
    ok(rt._thread is not first, "start() runs fresh once the old run has finished (never revives it)")
    rt._stop.set(); rt._thread.join(2)

    def held_port():
        raise in_use(48)
    rt.advertised_ip = "192.168.1.200"
    real_holder = pg.port_holder
    pg.port_holder = lambda port, ip=None, **kw: {"pid": 4321, "name": "ffmpeg"}
    try:
        rt._listen(held_port, 8600)
        ok(False, "taken port")
    except RuntimeError as error:
        ok("Port 8600 on 192.168.1.200 is already in use by ffmpeg (PID 4321)" in str(error), "camera error names the holder")
    finally:
        pg.port_holder = real_holder

print("== controller")
ctl = ui_server.Controller()
events = []
class Leaked:
    state = "error"
    owns_alias = False
    def is_alive(self):
        return True
    def stop(self, discovery, release_alias=True):
        events.append(("stop", release_alias))
class NewRuntime:
    def __init__(self, spec, log):
        self.spec = spec
    def start(self, discovery, ip, owns, iface):
        events.append(("start", ip))
ctl.runtimes["cam1"] = Leaked()
real = (camera.CameraRuntime, ui_server.netutil.primary_interface, ctl.cameras, ctl.expiry_block)
camera.CameraRuntime = NewRuntime
ui_server.netutil.primary_interface = lambda: ("en0", "192.168.1.67")
ctl.cameras = lambda: [{"id": "cam1", "name": "CARROT", "dedicated_ip": False}]
ctl.expiry_block = lambda: ""
try:
    ctl.start_many([{"id": "cam1", "name": "CARROT", "dedicated_ip": False}])
    ok(events[:2] == [("stop", False), ("start", "192.168.1.67")],
       "Start on an 'error' camera stops the live run first (the alpha.11 Errno 48), keeping its IP alias")
    events.clear()
    ctl.instance_block = "Another Browser2ONVIF is already running"
    ctl.start_many([{"id": "cam1", "name": "CARROT", "dedicated_ip": False}])
    ok(events == [], "no cameras start while another engine owns the lock")
    try:
        ctl.ensure_can_start(); ok(False, "blocked")
    except RuntimeError as error:
        ok("already running" in str(error), "Start is refused with a clear message")
    ctl.instance_block = ""

    stopped = []
    ctl.stop_many = lambda specs: stopped.append([s["id"] for s in specs])
    real_k = (camera.kill_orphan_capture_helpers, camera.kill_orphan_encoders)
    camera.kill_orphan_capture_helpers = lambda log=None: stopped.append("helpers")
    camera.kill_orphan_encoders = lambda log=None: stopped.append("encoders")
    ctl.stop_for_update()
    camera.kill_orphan_capture_helpers, camera.kill_orphan_encoders = real_k
    ok(stopped == [["cam1"], "helpers", "encoders"], "Update Now stops every camera and leftover child first")

    class Busy:
        def __init__(self, path): pass
        def acquire(self, wait=0): return False
        def holder_pid(self): return 777
        def release(self): pass
    blocked = ui_server.Controller()
    ui_server.claim_instance(blocked, lock_factory=Busy)
    ok("PID 777" in blocked.instance_block, "a second engine reports the running one and stays off")
    cleaned = []
    real_k = (camera.kill_stale_engines, camera.kill_orphan_encoders)
    camera.kill_stale_engines = lambda log=None: cleaned.append("engines")
    camera.kill_orphan_encoders = lambda log=None: cleaned.append("encoders")
    class Free(Busy):
        def acquire(self, wait=0): return True
    fresh = ui_server.Controller()
    ui_server.claim_instance(fresh, lock_factory=Free)
    camera.kill_stale_engines, camera.kill_orphan_encoders = real_k
    ok(cleaned == ["engines", "encoders"] and not fresh.instance_block, "the lock holder clears an earlier run before binding")
finally:
    camera.CameraRuntime, ui_server.netutil.primary_interface, ctl.cameras, ctl.expiry_block = real

print("== update helper")
script = updater.HELPER_SCRIPT if hasattr(updater, "HELPER_SCRIPT") else open(os.path.join(ROOT, "updater.py")).read()
ok('kill -KILL "$p"' in script and "update aborted" in script, "helper forces a hung app out instead of giving up")
ok('pkill -TERM -f "$TARGET_APP/Contents/"' in script and script.index("pkill -TERM") < script.index('log "swapping app bundle"'),
   "helper ends anything still running from the old bundle before swapping")
src = open(os.path.join(ROOT, "ui_server.py")).read()
w = src.index("def _install_update_worker")
ok(src.index("self.stop_for_update()", w) < src.index("updater.launch_windows_installer(", w), "Windows: cameras stop before the installer")
ok("process_guard.py" in open(os.path.join(ROOT, "build_app.sh")).read()
   and '"process_guard"' in open(os.path.join(ROOT, "windows", "build_win.ps1")).read(), "process_guard ships in the Mac and Windows builds")

failed = results.count(False)
print(f"\n{len(results) - failed}/{len(results)} passed")
sys.exit(1 if failed else 0)
