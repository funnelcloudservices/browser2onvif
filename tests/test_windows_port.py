#!/usr/bin/env python3
"""Windows 10/11 port tests (run on Linux / macOS with mocks; no Windows needed).

Covers platform_compat.py / platform_win.py (paths, Credential Manager via a fake advapi32, admin detection,
netsh command generation, PowerShell network parsing, NVENC -> QSV -> AMF -> libx264 priority, Chrome / Edge
discovery, display + window enumeration schema, ddagrab / gdigrab commands, MJPEG splitting, HKCU Run login item,
build_info.json), the Windows branches of camera.py / updater.py / build_expiry.py / unifi.py / app_core.py /
ui_server.py, windows/launcher.py, and the packaging files (installer.iss, build_win.ps1, the GitHub Actions
workflow and assets/AppIcon.ico). macOS behaviour is checked to be unchanged when no override is set.

    python3 tests/test_windows_port.py
"""
import ctypes, datetime, json, os, struct, subprocess, sys, tempfile, types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="b2o-win-")
os.environ["HOME"] = TMP
os.environ["USERPROFILE"] = TMP   # expanduser("~") on a real Windows host
os.environ["LOCALAPPDATA"] = os.path.join(TMP, "AppData", "Local")
sys.path[:0] = [ROOT, os.path.join(ROOT, "windows")]

import platform_compat, platform_win  # noqa: E402
import app_core, build_expiry, camera, netutil, unifi, updater, ui_server  # noqa: E402
import launcher  # noqa: E402

results = []


def ok(cond, label):
    results.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + label, flush=True)


def section(name):
    print("== " + name, flush=True)


REAL_WIN = sys.platform == "win32"   # True on the windows-latest CI runner; the suite must pass there too
HOST = "windows" if REAL_WIN else ("macos" if sys.platform == "darwin" else "linux")


class _Override:
    """Force platform_compat onto one OS for a block, restoring whatever was set before."""
    value = None

    def __enter__(self):
        self._prev = platform_compat.OVERRIDE
        platform_compat.OVERRIDE = self.value
        return self

    def __exit__(self, *exc):
        platform_compat.OVERRIDE = self._prev


class Windows(_Override):
    value = "windows"


class Mac(_Override):
    """macOS code paths (the shipped Mac behaviour), even when the suite runs on a real Windows host."""
    value = "macos"


class Linux(_Override):
    value = "linux"


def same_path(a, b):
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as handle:
        return handle.read()


# ------------------------------------------------------------------ fakes
class FakeAdvapi:
    """Credential Manager stand-in that reads/writes the real CREDENTIALW structures."""

    def __init__(self, fail_write=False):
        self.store = {}
        self.fail_write = fail_write
        self.freed = 0

    def CredWriteW(self, cred_ref, flags):
        if self.fail_write:
            return 0
        cred = cred_ref._obj
        blob = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize)
        self.store[(cred.TargetName, cred.Type)] = {"blob": blob, "user": cred.UserName, "persist": cred.Persist}
        return 1

    def CredReadW(self, target, ctype, flags, out_ref):
        item = self.store.get((target, ctype))
        if not item:
            return 0
        cred = platform_win.CREDENTIALW()
        buf = (ctypes.c_ubyte * len(item["blob"])).from_buffer_copy(item["blob"])
        self._keep = (cred, buf)
        cred.TargetName = target
        cred.Type = ctype
        cred.CredentialBlobSize = len(item["blob"])
        cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
        out_ref._obj.contents = cred
        return 1

    def CredDeleteW(self, target, ctype, flags):
        return 1 if self.store.pop((target, ctype), None) else 0

    def CredFree(self, pointer):
        self.freed += 1


class Result:
    def __init__(self, code=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = code, out, err


class Runner:
    def __init__(self, code=0, out="", err=""):
        self.calls = []
        self.code, self.out, self.err = code, out, err

    def __call__(self, command, **kwargs):
        self.calls.append(command)
        return Result(self.code, self.out, self.err)


class FakeWinreg:
    HKEY_CURRENT_USER = "HKCU"
    KEY_SET_VALUE = KEY_READ = 1
    REG_SZ = 1

    def __init__(self):
        self.values = {}

    def CreateKeyEx(self, root, sub, reserved, access):
        return (root, sub)

    OpenKey = CreateKeyEx

    def SetValueEx(self, key, name, reserved, kind, value):
        self.values[(key, name)] = value

    def DeleteValue(self, key, name):
        if (key, name) not in self.values:
            raise FileNotFoundError(name)
        del self.values[(key, name)]

    def QueryValueEx(self, key, name):
        if (key, name) not in self.values:
            raise FileNotFoundError(name)
        return self.values[(key, name)], 1

    def CloseKey(self, key):
        pass


# ------------------------------------------------------------------ tests
section("imports + platform detection")
ok(platform_compat.system() == HOST, "auto-detect matches this host")
ok(platform_compat.is_windows() == REAL_WIN, "is_windows() matches the host without override")
with Mac():
    ok(not platform_compat.is_windows(), "macos override -> not windows")
with Windows():
    ok(platform_compat.is_windows() and platform_compat.host_label() == "PC", "override -> windows / PC")
with Mac():
    ok(platform_compat.host_label() == "Mac", "host label Mac on macOS/Linux paths")
    ok(platform_compat.installer_extension() == ".dmg", "installer extension .dmg (macOS)")
with Windows():
    ok(platform_compat.installer_extension() == ".exe", "installer extension .exe (Windows)")
with Mac():
    ok(platform_compat.popen_kwargs() == {}, "no creationflags on macOS")
with Windows():
    ok(platform_compat.popen_kwargs() == ({"creationflags": 0x08000000} if REAL_WIN else {}),
       "CREATE_NO_WINDOW only on a real Windows host (safe on Linux)")
with Mac():
    ok(platform_compat.secret_store_name() == "macOS Keychain", "secret store name macOS")
with Windows():
    ok(platform_compat.secret_store_name() == "Windows Credential Manager", "secret store name Windows")
ok(hasattr(launcher, "main") and hasattr(platform_win, "set_secret"), "platform_win + launcher import on Linux")

section("paths")
with Mac():
    ok(same_path(platform_compat.support_dir_path(), os.path.join(TMP, "Library", "Application Support", "Browser2ONVIF")), "macOS support dir unchanged")
    ok(same_path(platform_compat.logs_dir_path(), os.path.join(TMP, "Library", "Logs", "Browser2ONVIF")), "macOS logs dir unchanged")
    ok(same_path(app_core.support_dir(), os.path.join(TMP, "Library", "Application Support", "Browser2ONVIF")), "app_core.support_dir macOS unchanged")
    ok(same_path(unifi.pin_path(), os.path.join(TMP, "Library", "Application Support", "Browser2ONVIF", "unifi_cert_pin.json")), "unifi pin path macOS unchanged")
with Windows():
    local = os.environ["LOCALAPPDATA"]
    ok(platform_compat.support_dir_path() == os.path.join(local, "Browser2ONVIF"), "Windows support dir %LOCALAPPDATA%\\Browser2ONVIF")
    ok(platform_compat.logs_dir_path() == os.path.join(local, "Browser2ONVIF", "Logs"), "Windows logs dir ...\\Browser2ONVIF\\Logs")
    ok(app_core.config_path() == os.path.join(local, "Browser2ONVIF", "cameras.json"), "cameras.json under LOCALAPPDATA")
    ok(app_core.log_path() == os.path.join(local, "Browser2ONVIF", "Logs", "browser2onvif.log"), "log file under Logs")
    ok(os.path.isdir(os.path.join(local, "Browser2ONVIF", "Logs")), "Windows folders created")
    ok(camera._support_dir() == os.path.join(local, "Browser2ONVIF"), "camera support dir follows the adapter")
    ok(unifi.pin_path() == os.path.join(local, "Browser2ONVIF", "unifi_cert_pin.json"), "unifi pin path on Windows")
saved = os.environ.pop("LOCALAPPDATA")
ok(platform_win.local_appdata().endswith(os.path.join("AppData", "Local")), "LOCALAPPDATA fallback")
os.environ["LOCALAPPDATA"] = saved

section("Credential Manager (ctypes CREDENTIALW, fake advapi32)")
api = FakeAdvapi()
ok(platform_win.target_name("unifi-password") == "Browser2ONVIF:unifi-password", "target name prefix")
good, msg = platform_win.set_secret("unifi-password", "pä$$ wörd!", api)
ok(good and msg == "", "set_secret stores")
item = api.store.get(("Browser2ONVIF:unifi-password", 1))
ok(item is not None and item["persist"] == platform_win.CRED_PERSIST_LOCAL_MACHINE, "generic credential, persisted locally")
ok(item and item["blob"] == "pä$$ wörd!".encode("utf-16-le"), "blob is UTF-16LE")
ok(item and item["user"] == "unifi-password", "UserName is the account")
ok(platform_win.get_secret("unifi-password", api) == "pä$$ wörd!", "get_secret round trip")
ok(api.freed >= 1, "CredFree called")
good, _ = platform_win.set_secret("unifi-password", "second", api)
ok(good and platform_win.get_secret("unifi-password", api) == "second", "replace secret")
ok(platform_win.get_secret("missing", api) == "", "missing secret -> ''")
good, _ = platform_win.set_secret("unifi-password", "", api)
ok(good and ("Browser2ONVIF:unifi-password", 1) not in api.store, "empty secret deletes")
ok(platform_win.delete_secret("never-there", api) in (True, False), "delete missing does not raise")
good, msg = platform_win.set_secret("bad account!", "x", api)
ok(not good and "not valid" in msg, "invalid account rejected")
good, msg = platform_win.set_secret("acct", "x" * 2000, api)
ok(not good and "too long" in msg, "oversized secret rejected")
good, msg = platform_win.set_secret("acct", "topsecret", FakeAdvapi(fail_write=True))
ok(not good and "topsecret" not in msg, "write failure reported without leaking the secret")
ok(platform_win.get_secret("bad account!", api) == "", "invalid account read -> ''")

section("unifi / ONVIF / Blue Iris secrets route to Credential Manager on Windows")
calls = []
orig_set, orig_get = platform_win.set_secret, platform_win.get_secret
platform_win.set_secret = lambda account, secret, api_=None: calls.append(("set", account, secret)) or (True, "")
platform_win.get_secret = lambda account, api_=None: calls.append(("get", account)) or "s3cret"
try:
    with Windows():
        import onvif_credentials, nvr_integrations
        ok(unifi.save_secret(unifi.API_KEY_ACCOUNT, "k") == (True, ""), "unifi.save_secret -> platform_win")
        ok(unifi.load_secret(unifi.PASSWORD_ACCOUNT) == "s3cret", "unifi.load_secret -> platform_win")
        onvif_credentials.save_password("onvifpw")
        nvr_integrations.save_password("bipw")
        ok(onvif_credentials.load_password() == "s3cret" and nvr_integrations.load_password() == "s3cret", "ONVIF + Blue Iris load via Credential Manager")
        ok(("set", onvif_credentials.KEYCHAIN_ACCOUNT, "onvifpw") in calls, "ONVIF password account reused")
        ok(("set", nvr_integrations.KEYCHAIN_ACCOUNT, "bipw") in calls, "Blue Iris password account reused")
finally:
    platform_win.set_secret, platform_win.get_secret = orig_set, orig_get

section("administrator detection")
ok(platform_win.is_admin(types.SimpleNamespace(IsUserAnAdmin=lambda: 1)) is True, "IsUserAnAdmin 1 -> admin")
ok(platform_win.is_admin(types.SimpleNamespace(IsUserAnAdmin=lambda: 0)) is False, "IsUserAnAdmin 0 -> not admin")
def boom():
    raise OSError("no shell32")
ok(platform_win.is_admin(types.SimpleNamespace(IsUserAnAdmin=boom)) is False, "error -> not admin")
if REAL_WIN:   # CI runners are elevated; just make sure the real shell32 call answers
    ok(isinstance(platform_win.is_admin(), bool), "real Windows: is_admin() answers True/False")
else:
    ok(platform_win.is_admin() is False, "no windll on Linux -> not admin (fails safe)")
orig_is_admin = platform_win.is_admin
platform_win.is_admin = lambda shell32=None: False   # simulate a normal (non-elevated) user on every host
try:
    with Windows():
        info = platform_compat.platform_info()
        ok(info["os"] == "windows" and info["is_admin"] is False and "administrator" in info["dedicated_ip_hint"], "platform_info carries the UAC hint")
finally:
    platform_win.is_admin = orig_is_admin
with Mac():
    ok(platform_compat.platform_info()["dedicated_ip_hint"] == "", "no hint on macOS")

section("netsh LAN IP aliases")
cmd = platform_win.netsh_add_command("Ethernet 2", "192.168.1.200", "255.255.255.0")
ok(cmd == ["netsh", "interface", "ipv4", "add", "address", "name=Ethernet 2", "address=192.168.1.200", "mask=255.255.255.0", "skipassource=true"], "netsh add command")
ok(platform_win.netsh_delete_command("Ethernet", "192.168.1.201") == ["netsh", "interface", "ipv4", "delete", "address", "name=Ethernet", "address=192.168.1.201"], "netsh delete command")
runner = Runner()
good, msg = platform_win.add_aliases("Ethernet", ["192.168.1.200"], "255.255.255.0", runner=runner, admin=False)
ok(not good and msg == platform_win.NOT_ADMIN_HINT and runner.calls == [], "non-admin: no netsh, friendly hint")
good, msg = platform_win.add_aliases("Ethernet", ["192.168.1.200", "192.168.1.201"], "255.255.255.0", runner=runner, admin=True)
ok(good and len(runner.calls) == 2 and runner.calls[1][6] == "address=192.168.1.201", "admin: one netsh per address")
good, msg = platform_win.add_aliases('Eth"; calc', ["192.168.1.200"], "255.255.255.0", runner=Runner(), admin=True)
ok(not good and "unexpected" in msg, "hostile interface name refused")
good, msg = platform_win.add_aliases("Ethernet", ["192.168.1.300"], "255.255.255.0", runner=Runner(), admin=True)
ok(not good, "invalid IP refused")
good, msg = platform_win.add_aliases("Ethernet", ["192.168.1.200"], "255.255.255.0", runner=Runner(1, "", "The object already exists."), admin=True)
ok(not good and "DHCP" in msg, "netsh failure explains the DHCP caveat")
ok(platform_win.add_aliases("Ethernet", [], "255.255.255.0") == (True, ""), "nothing to add")
runner = Runner()
good, _ = platform_win.remove_aliases("Ethernet", ["192.168.1.200", "192.168.1.250"], runner=runner, admin=True, present=["192.168.1.200"])
ok(good and len(runner.calls) == 1 and "address=192.168.1.200" in runner.calls[0], "remove only present addresses")
good, msg = platform_win.remove_aliases("Ethernet", ["192.168.1.200"], runner=Runner(), admin=False, present=["192.168.1.200"])
ok(not good and "administrator" in msg, "remove needs admin")
ok(platform_win.is_iface("vEthernet (LAN)") and platform_win.is_iface("Wi-Fi 2") and not platform_win.is_iface("a&b"), "Windows interface alias validation")

section("network snapshot (PowerShell JSON)")
snap_json = json.dumps({"default_index": 7, "addresses": [
    {"alias": "Ethernet", "index": 7, "ip": "192.168.1.50", "prefix": 24, "mac": "AA-BB-CC-DD-EE-FF", "dhcp": "Dhcp"},
    {"alias": "Ethernet", "index": 7, "ip": "192.168.1.200", "prefix": 24, "mac": "AA-BB-CC-DD-EE-FF", "dhcp": "Manual"},
    {"alias": "Loopback Pseudo-Interface 1", "index": 1, "ip": "127.0.0.1", "prefix": 8, "mac": None, "dhcp": "WellKnown"},
    {"alias": "Bad", "index": 9, "ip": "not-an-ip", "prefix": 24}]})
snap = platform_win.network_snapshot(Runner(0, snap_json))
ok(len(snap["addresses"]) == 3, "invalid rows dropped")
ok(platform_win.primary_interface(snap) == ("Ethernet", "192.168.1.50"), "primary interface = default route, DHCP address")
ok(platform_win.subnet_mask("Ethernet", snap) == "255.255.255.0", "prefix -> mask")
ok(platform_win.mac_address("Ethernet", snap) == "AA:BB:CC:DD:EE:FF", "MAC normalised")
ok(platform_win.interface_addresses("Ethernet", snap) == ["192.168.1.50", "192.168.1.200"], "interface addresses")
ok(platform_win.address_is_local("192.168.1.200", snap) and not platform_win.address_is_local("192.168.1.201", snap), "address_is_local")
ok(platform_win.all_interfaces(snap)[0] == "Ethernet", "all interfaces")
ok(platform_win.network_snapshot(Runner(1, "")) == {"default_index": None, "addresses": []}, "PowerShell failure -> empty snapshot")
ok(platform_win.primary_interface({"default_index": None, "addresses": []}) == ("Ethernet", None), "no address -> None")
ok(platform_win.prefix_to_mask(22) == "255.255.252.0" and platform_win.prefix_to_mask("x") == "255.255.255.0", "prefix_to_mask")
ok(platform_win.ping_command("192.168.1.9") == ["ping", "-n", "1", "-w", "300", "192.168.1.9"], "ping command")
ok(platform_win.ip_in_use("192.168.1.9", Runner(0, "Reply from 192.168.1.9: bytes=32 time<1ms TTL=64")), "TTL reply -> in use")
ok(not platform_win.ip_in_use("192.168.1.9", Runner(0, "Reply from 192.168.1.50: Destination host unreachable.")), "unreachable -> free")
ok(platform_win.ip_in_use("bogus"), "invalid ip treated as unusable")
orig_snapshot, orig_is_admin = platform_win.network_snapshot, platform_win.is_admin
platform_win.network_snapshot = lambda runner=None: snap
platform_win.is_admin = lambda shell32=None: False   # never run real netsh on an elevated CI runner
try:
    with Windows():
        ok(netutil.primary_interface() == ("Ethernet", "192.168.1.50"), "netutil.primary_interface -> Windows")
        ok(netutil.subnet_mask("Ethernet") == "255.255.255.0", "netutil.subnet_mask -> Windows")
        ok(netutil.reusable_addresses("Ethernet", "192.168.1.50", 3) == ["192.168.1.200"], "netutil.reusable_addresses -> Windows")
        ok(netutil.address_is_local("192.168.1.200"), "netutil.address_is_local -> Windows")
        good, msg = netutil.add_aliases("Ethernet", ["192.168.1.201"], "255.255.255.0")
        ok(not good and "administrator" in msg, "netutil.add_aliases falls back (not elevated)")
finally:
    platform_win.network_snapshot, platform_win.is_admin = orig_snapshot, orig_is_admin

section("H.264 encoder priority (NVENC -> QSV -> AMF -> libx264)")
allhw = frozenset({"h264_nvenc", "h264_qsv", "h264_amf", "libx264", "h264_videotoolbox"})
ok(platform_win.pick_encoder("ff", allhw, prober=lambda b, e: True) == "h264_nvenc", "NVIDIA first")
ok(platform_win.pick_encoder("ff", allhw, prober=lambda b, e: e != "h264_nvenc") == "h264_qsv", "Intel QuickSync second")
ok(platform_win.pick_encoder("ff", allhw, prober=lambda b, e: e == "h264_amf") == "h264_amf", "AMD AMF third")
ok(platform_win.pick_encoder("ff", allhw, prober=lambda b, e: False) == "libx264", "libx264 fallback when no GPU works")
ok(platform_win.pick_encoder("ff", frozenset({"libx264"}), prober=lambda b, e: True) == "libx264", "not in ffmpeg build -> skipped")
ok(platform_win.pick_encoder("ff", allhw, forced="h264_amf", prober=lambda b, e: False) == "h264_amf", "BROWSER2ONVIF_ENCODER override")
platform_win.mark_encoder_broken("h264_nvenc")
ok(platform_win.pick_encoder("ff", allhw, prober=lambda b, e: True) == "h264_qsv", "broken NVENC skipped next time")
platform_win._BROKEN.clear()
probe = platform_win.probe_command("ffmpeg.exe", "h264_qsv")
ok("lavfi" in probe and "h264_qsv" in probe and "nv12" in probe and probe[-1] == "-", "probe command is a synthetic null encode")
for enc in platform_win.HW_ENCODERS:
    args = platform_win.encoder_args(enc, 15)
    ok(args[1] == enc and "-bf" in args and args[args.index("-bf") + 1] == "0" and "dump_extra=freq=keyframe" in args, f"{enc}: low latency, no B-frames, SPS/PPS per keyframe")
ok("-zerolatency" in platform_win.encoder_args("h264_nvenc", 10) and "ull" in platform_win.encoder_args("h264_nvenc", 10), "nvenc ultra-low-latency flags")
ok("ultralowlatency" in platform_win.encoder_args("h264_amf", 10), "amf ultralowlatency usage")
ok("repeat-headers=1:annexb=1:sliced-threads=0:slices=1" in platform_win.encoder_args("libx264", 10), "libx264 args match macOS fallback")
orig_names, orig_probe = camera.encoder_names, platform_win._probe
camera.encoder_names = lambda binary: allhw
platform_win._probe = lambda b, e: e == "h264_qsv"
try:
    os.environ.pop("BROWSER2ONVIF_ENCODER", None)
    with Linux():
        ok(camera.pick_encoder("ff") == ("h264_videotoolbox" if sys.platform == "darwin" else "libx264"), "macOS path unchanged off darwin (videotoolbox only on macOS)")
    with Windows():
        ok(camera.pick_encoder("ff") == "h264_qsv", "camera.pick_encoder uses the Windows probe order")
finally:
    camera.encoder_names, platform_win._probe = orig_names, orig_probe

section("ffmpeg command uses the GPU encoder args")
class FakePopen:
    last = None
    def __init__(self, command, **kwargs):
        FakePopen.last = command
        self.stdin = self.stdout = self.stderr = None
orig_popen = subprocess.Popen
subprocess.Popen = FakePopen
camera.encoder_names = lambda binary: allhw
platform_win._probe = lambda b, e: e == "h264_nvenc"
try:
    with Windows():
        rt = camera.CameraRuntime({"id": "12345678-aaaa", "name": "Cam", "url": "https://example.com"}, lambda m: None)
        rt._start_ffmpeg("ffmpeg.exe")
        ok(rt.encoder == "h264_nvenc" and "h264_nvenc" in FakePopen.last and "p1" in FakePopen.last, "ffmpeg launched with h264_nvenc")
        ok(FakePopen.last[-1] == "pipe:1" and "image2pipe" in FakePopen.last, "same input/output pipeline as macOS")
    with Linux():
        rt2 = camera.CameraRuntime({"id": "12345678-bbbb", "name": "Cam2", "url": "https://example.com"}, lambda m: None)
        rt2._start_ffmpeg("ffmpeg")
        want = "h264_videotoolbox" if sys.platform == "darwin" else "libx264"
        ok(rt2.encoder == want and want in FakePopen.last, "macOS/Linux path still libx264/videotoolbox only")
finally:
    subprocess.Popen = orig_popen
    camera.encoder_names, platform_win._probe = orig_names, orig_probe
    platform_win._BROKEN.clear()

section("Chrome / Edge discovery")
env = {"ProgramFiles": r"C:\Program Files", "ProgramFiles(x86)": r"C:\Program Files (x86)", "LOCALAPPDATA": r"C:\Users\m\AppData\Local"}
cands = platform_win.browser_candidates(env)
ok(any("Chrome" in c and c.startswith(env["ProgramFiles"]) for c in cands), "Chrome in Program Files")
ok(any(c.endswith("msedge.exe") and "(x86)" in c for c in cands), "Edge in Program Files (x86)")
ok(any(c.startswith(env["LOCALAPPDATA"]) for c in cands), "per-user LOCALAPPDATA install")
edge = [c for c in cands if c.endswith("msedge.exe")][0]
ok(platform_win.chrome_path(env, exists=lambda p: p == edge) == edge, "falls back to Edge when Chrome is absent")
ok(platform_win.chrome_path(env, exists=lambda p: False) is None, "nothing installed -> None")
ok(cands.index([c for c in cands if "Chrome" in c and "Chromium" not in c][0]) < cands.index(edge), "Chrome preferred over Edge for capture")

section("display + window enumeration (UI JSON schema)")
monitors = [{"device": "\\\\.\\DISPLAY1", "left": 0, "top": 0, "right": 2560, "bottom": 1440, "primary": True},
            {"device": "\\\\.\\DISPLAY2", "left": 2560, "top": 0, "right": 4480, "bottom": 1080, "primary": False}]
rows = [{"hwnd": 1001, "title": "Weather Radar - Chrome", "exe": r"C:\Program Files\Google\Chrome\Application\chrome.exe", "pid": 50, "left": 0, "top": 0, "right": 1280, "bottom": 720, "tool": False, "cloaked": False},
        {"hwnd": 1002, "title": "Ghost", "exe": "x.exe", "pid": 51, "left": 0, "top": 0, "right": 800, "bottom": 600, "tool": False, "cloaked": True},
        {"hwnd": 1003, "title": "Tooltip", "exe": "x.exe", "pid": 51, "left": 0, "top": 0, "right": 800, "bottom": 600, "tool": True, "cloaked": False},
        {"hwnd": 1004, "title": "Tiny", "exe": "x.exe", "pid": 51, "left": 0, "top": 0, "right": 20, "bottom": 20, "tool": False, "cloaked": False},
        {"hwnd": 1005, "title": "Me", "exe": "b.exe", "pid": os.getpid(), "left": 0, "top": 0, "right": 800, "bottom": 600, "tool": False, "cloaked": False}]
sources = platform_win.list_capture_sources(lambda: monitors, lambda: rows)
ok(sources["permission"] is True and len(sources["displays"]) == 2, "two displays")
d1 = sources["displays"][0]
ok(d1["id"] == 1 and d1["main"] and d1["width"] == 2560 and d1["height"] == 1440 and d1["model"] == "DISPLAY1", "display fields")
ok(sources["displays"][1]["left"] == 2560 and sources["displays"][1]["output_idx"] == 1, "display offsets for gdigrab / ddagrab")
ok(len(sources["windows"]) == 1, "cloaked, tool, tiny and own windows skipped")
w = sources["windows"][0]
ok(w == {"id": 1001, "app": "chrome", "bundle_id": "chrome.exe", "title": "Weather Radar - Chrome", "width": 1280, "height": 720}, "window fields match the macOS helper schema")
ok(set(d1) >= {"id", "name", "model", "main", "width", "height"}, "display keys match the macOS helper schema")
def broken():
    raise OSError("user32")
ok(platform_win.list_capture_sources(broken, lambda: rows)["displays"] == [] and "error" in platform_win.list_capture_sources(broken, lambda: rows), "enumeration failure -> error, no crash")
orig_list = platform_win.list_capture_sources
platform_win.list_capture_sources = lambda: sources
try:
    with Windows():
        dummy = types.SimpleNamespace(log=lambda m: None)
        dummy._run_helper = lambda *a, **k: ui_server.Controller._run_helper(dummy, *a, **k)
        api_result = ui_server.Controller.capture_sources(dummy)
        ok(api_result["available"] and api_result["displays"][0]["id"] == 1 and api_result["windows"][0]["id"] == 1001, "/api/capture/sources works on Windows")
        perm = ui_server.Controller.request_capture_permission(dummy)
        ok(perm["granted"] is True and perm["opened_settings"] is False, "no Screen Recording permission needed on Windows")
finally:
    platform_win.list_capture_sources = orig_list
with Windows():
    camera_ff = camera.ffmpeg_path
    camera.ffmpeg_path = lambda: r"C:\B2O\vendor\ffmpeg.exe"
    try:
        ok(camera.screencap_supported() == (True, "") and camera.screencap_path() == r"C:\B2O\vendor\ffmpeg.exe", "Windows capture helper is ffmpeg")
    finally:
        camera.ffmpeg_path = camera_ff
    orig_wff = platform_win.ffmpeg_path
    platform_win.ffmpeg_path = lambda here: None
    try:
        ok(camera.screencap_supported()[0] is False and "ffmpeg.exe" in camera.screencap_supported()[1], "missing ffmpeg.exe -> capture unavailable with a reason")
    finally:
        platform_win.ffmpeg_path = orig_wff
if sys.platform != "darwin":
    with Linux():
        ok(camera.screencap_supported() == (False, "Mac window and display cameras only work on macOS."), "Linux message unchanged")

section("ddagrab / gdigrab capture commands")
disp = platform_win.displays_from_raw(monitors)
c = platform_win.capture_command("ffmpeg.exe", {"source_type": "display", "display_id": 2}, 15, 1280, 720, use_ddagrab=True)
ok("lavfi" in c and any(a.startswith("ddagrab=output_idx=1:framerate=15") and "hwdownload,format=bgra" in a for a in c), "display via ddagrab")
c = platform_win.capture_command("ffmpeg.exe", {"source_type": "display", "display_id": 2}, 15, 1280, 720, use_ddagrab=False, monitors=disp)
ok("gdigrab" in c and c[c.index("-offset_x") + 1] == "2560" and c[c.index("-video_size") + 1] == "1920x1080" and c[c.index("-i") + 1] == "desktop", "display via gdigrab on the monitor rectangle")
c = platform_win.capture_command("ffmpeg.exe", {"source_type": "window", "window_id": 1001, "window_title": "Old"}, 10, 1280, 720, title_lookup=lambda h: "Weather Radar - Chrome")
ok(c[c.index("-i") + 1] == "title=Weather Radar - Chrome", "window via gdigrab title (current title)")
c = platform_win.capture_command("ffmpeg.exe", {"source_type": "window", "window_id": 1001, "window_title": "Saved"}, 10, 1280, 720, title_lookup=lambda h: "")
ok(c[c.index("-i") + 1] == "title=Saved", "falls back to the saved title")
try:
    platform_win.capture_command("ffmpeg.exe", {"source_type": "window", "window_id": 5}, 10, 1280, 720, title_lookup=lambda h: "")
    ok(False, "window without title raises")
except RuntimeError:
    ok(True, "window without title raises")
ok("image2pipe" in c and "mjpeg" in c and c[-1] == "pipe:1" and "comment=b2o-screencap" in c, "JPEG frames on stdout, tagged for orphan cleanup")
ok(any(a.startswith("scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720") for a in c), "letterboxed like the macOS helper")
j1 = b"\xff\xd8" + b"a" * 10 + b"\xff\xd9"
j2 = b"\xff\xd8" + b"b" * 5 + b"\xff\xd9"
frames, rest = platform_win.split_jpegs(j1 + j2 + b"\xff\xd8partial")
ok(frames == [j1, j2] and rest == b"\xff\xd8partial", "MJPEG stream split into JPEG frames")
frames, rest = platform_win.split_jpegs(rest + b"\xff\xd9")
ok(frames == [b"\xff\xd8partial\xff\xd9"] and rest == b"", "partial frame completed by the next chunk")
ok(platform_win.split_jpegs(b"junk") == ([], b""), "junk discarded")

section("Windows process helpers")
plist = json.dumps([{"ProcessId": 10, "CommandLine": 'chrome.exe --user-data-dir="C:\\x"'}, {"ProcessId": "bad"}])
ok(platform_win.process_list(Runner(0, plist)) == [(10, 'chrome.exe --user-data-dir="C:\\x"')], "process list parsing")
ok(platform_win.process_list(Runner(0, json.dumps({"ProcessId": 3, "CommandLine": None}))) == [(3, "")], "single process object")
ok(platform_win.kill_tree_command(42) == ["taskkill", "/PID", "42", "/T", "/F"], "taskkill tree")
ok(platform_win.pid_alive(os.getpid()) is REAL_WIN, "pid_alive: own process alive on Windows, fails safe elsewhere")

section("open files / links")
opened = []
orig_wb = platform_win.webbrowser.open
platform_win.webbrowser.open = lambda url: opened.append(url) or True
try:
    platform_win.open_target("https://github.com/funnelcloudservices/browser2onvif/releases")
    ok(opened == ["https://github.com/funnelcloudservices/browser2onvif/releases"], "links -> default browser")
    if not hasattr(os, "startfile"):
        os.startfile = lambda p: opened.append(("file", p))
        try:
            platform_win.open_target(r"C:\Users\m\Downloads\Setup.exe")
        finally:
            del os.startfile
        ok(opened[-1] == ("file", r"C:\Users\m\Downloads\Setup.exe"), "files -> os.startfile")
    with Windows():
        ui_server.Controller._launch_open("https://example.com/x")
        ok(opened[-1] == "https://example.com/x", "ui_server._launch_open uses the Windows opener")
finally:
    platform_win.webbrowser.open = orig_wb

section("auto-start at login (HKCU Run)")
reg = FakeWinreg()
logs = []
ok(platform_win.set_login_item(True, logs.append, registry=reg, command='"C:\\B2O\\Browser2ONVIF.exe"'), "enable login item")
ok(reg.values.get((("HKCU", platform_win.RUN_KEY), "Browser2ONVIF")) == '"C:\\B2O\\Browser2ONVIF.exe"', "Run value written")
ok(platform_win.RUN_KEY == r"Software\Microsoft\Windows\CurrentVersion\Run", "Run key path")
ok(platform_win.login_item_enabled(reg), "login_item_enabled")
ok(platform_win.set_login_item(False, logs.append, registry=reg) and not reg.values, "disable removes value")
ok(platform_win.set_login_item(False, logs.append, registry=reg), "disable when absent is fine")
ok(logs[0] == "This app will open at login." and logs[1] == "Removed the login item.", "same log lines as macOS")
ok(platform_win.login_command(r"C:\B2O\Browser2ONVIF.exe", frozen=True) == '"C:\\B2O\\Browser2ONVIF.exe"', "frozen exe command")
ok("launcher.py" in platform_win.login_command("/usr/bin/python3", frozen=False), "source run uses windows/launcher.py")
_had_winreg, _winreg = "winreg" in sys.modules, sys.modules.get("winreg")
sys.modules["winreg"] = None   # simulate a host without winreg (never touch the real HKCU Run key on Windows)
try:
    ok(platform_win.set_login_item(True, logs.append) is False and "only available" in logs[-1], "no winreg -> graceful")
finally:
    if _had_winreg:
        sys.modules["winreg"] = _winreg
    else:
        del sys.modules["winreg"]
with Windows():
    seen = []
    orig_sli = platform_win.set_login_item
    platform_win.set_login_item = lambda enabled, log: seen.append(enabled)
    try:
        app_core.set_login_item(True, lambda m: None)
        ok(seen == [True], "app_core.set_login_item -> HKCU Run on Windows")
        ok(not hasattr(app_core, "migrate_login_item") and not hasattr(app_core, "LEGACY_LABELS"), "no legacy login-item migration left")
    finally:
        platform_win.set_login_item = orig_sli

section("build_info.json (version / channel / expiry)")
UTC = datetime.timezone.utc
now = datetime.datetime(2027, 3, 1, 12, tzinfo=UTC)
bi = os.path.join(TMP, "build_info.json")
with open(bi, "w") as h:
    json.dump({"version": "2.1.0-beta.1", "channel": "beta", "build_date": "2027-01-01T00:00:00Z", "expires_at": "2027-03-05T00:00:00Z"}, h)
st = build_expiry.get_build_expiry_status(now, build_info_json=bi)
ok(st["channel"] == "beta" and st["warning"] and not st["expired"] and st["days_remaining"] == 4, "beta build: 7-day warning")
ok(build_expiry.get_build_expiry_status(datetime.datetime(2027, 4, 1, tzinfo=UTC), build_info_json=bi)["expired"], "beta build expired")
ok(updater.get_current_version(build_info_json=bi) == "2.1.0-beta.1", "version from build_info.json")
with open(bi, "w") as h:
    json.dump({"version": "2.0.0", "channel": "release", "build_date": "2027-01-01T00:00:00Z", "expires_at": None}, h)
ok(build_expiry.get_build_expiry_status(now, build_info_json=bi)["expires_at"] is None, "release build never expires")
with open(bi, "w") as h:
    h.write("{damaged")
ok(build_expiry.get_build_expiry_status(now, build_info_json=bi)["expired"] is False, "damaged build_info.json fails open")
ok(updater.get_current_version(build_info_json=bi) == updater.APP_VERSION, "damaged -> APP_VERSION")
with Windows():
    orig_find = platform_win.find_build_info
    platform_win.find_build_info = lambda module_dir=None: None
    try:
        ok(build_expiry.get_build_expiry_status(now)["channel"] == "release", "no build_info.json (source run) -> release, never expires")
        ok(updater.get_current_version() == updater.APP_VERSION, "no build_info.json -> APP_VERSION")
    finally:
        platform_win.find_build_info = orig_find
ok(any(p.endswith("build_info.json") for p in platform_win.build_info_candidates()), "build_info.json search path")
ok(build_expiry.get_build_expiry_status(now)["channel"] == "release", "macOS/source behaviour unchanged")

section("updater: .exe on Windows, .dmg on macOS")
release = {"tag_name": "v2.1.0", "html_url": "https://github.com/funnelcloudservices/browser2onvif/releases/tag/v2.1.0", "body": "notes",
           "assets": [{"name": n, "browser_download_url": "https://github.com/funnelcloudservices/browser2onvif/releases/download/v2.1.0/" + n}
                      for n in ("Browser2ONVIF-2.1.0-macOS.dmg", "Browser2ONVIF-2.1.0-macOS.dmg.sha256",
                                "Browser2ONVIF-2.1.0-Windows-Setup.exe", "Browser2ONVIF-2.1.0-Windows-Setup.exe.sha256")]}
with Mac():
    mac = updater.parse_feed(release)
ok(mac["download_url"].endswith("-macOS.dmg") and mac["sha256_url"].endswith(".dmg.sha256"), "macOS picks .dmg + .dmg.sha256")
with Windows():
    win = updater.parse_feed(release)
    ok(win["download_url"].endswith("-Windows-Setup.exe") and win["sha256_url"].endswith("Setup.exe.sha256"), "Windows picks .exe + .exe.sha256")
    only_mac = dict(release, assets=release["assets"][:2])
    ok(updater.parse_feed(only_mac)["download_url"] == "", "Windows never offered a .dmg")
    ok(updater.sanitize_filename("https://x/y/Browser2ONVIF-2.1.0-Windows-Setup.exe") == "Browser2ONVIF-2.1.0-Windows-Setup.exe", "sanitize keeps .exe")
    ok(updater.sanitize_filename("evil.dmg") == "evil.dmg.exe" or updater.sanitize_filename("evil.dmg").endswith(".exe"), "Windows downloads always end in .exe")
    sha = "a" * 64
    custom = {"version": "2.1.0", "download_url": "https://example.com/B.dmg", "sha256": "b" * 64,
              "platforms": {"windows": {"download_url": "https://example.com/B-Setup.exe", "sha256": sha}}}
    parsed = updater.parse_feed(custom)
    ok(parsed["download_url"] == "https://example.com/B-Setup.exe" and parsed["sha256"] == sha, "custom feed platforms.windows")
    parsed = updater.parse_feed({"version": "2.1.0", "download_url": "https://example.com/B.dmg", "windows_download_url": "https://example.com/W.exe", "windows_sha256": sha})
    ok(parsed["download_url"] == "https://example.com/W.exe" and parsed["sha256"] == sha, "custom feed windows_download_url")
    parsed = updater.parse_feed({"version": "2.1.0", "download_url": "https://example.com/B.dmg", "sha256": sha})
    ok(parsed["download_url"] == "" and parsed["sha256"] is None, "custom feed .dmg not handed to Windows")
    orig_find2 = platform_win.find_build_info
    platform_win.find_build_info = lambda module_dir=None: None
    try:
        ok(updater.user_agent().endswith("(Windows)"), "user agent names Windows")
    finally:
        platform_win.find_build_info = orig_find2
with Mac():
    ok(updater.user_agent().endswith("(macOS)"), "macOS user agent unchanged")
    ok(updater.sanitize_filename("Browser2ONVIF-2.1.0-macOS.dmg") == "Browser2ONVIF-2.1.0-macOS.dmg", "macOS sanitize unchanged")
    ok(updater.parse_feed({"version": "2.1.0", "download_url": "https://example.com/B.dmg"})["download_url"] == "https://example.com/B.dmg", "macOS custom feed unchanged")

section("ui_server state + launcher")
ok("platform" in ui_server.Controller.state.__code__.co_names or "platform_compat" in read("ui_server.py"), "state() reports platform info")
ok(launcher.parse_handshake('{"port": 51234, "token": "abc"}') == (51234, "abc"), "handshake parsing")
try:
    launcher.parse_handshake('{"port": 0, "token": ""}')
    ok(False, "bad handshake rejected")
except ValueError:
    ok(True, "bad handshake rejected")
ok(launcher.server_command(frozen=True, executable=r"C:\B2O\Browser2ONVIF.exe") == [r"C:\B2O\Browser2ONVIF.exe", "--server", "--exit-with-parent"], "frozen server command")
ok(launcher.server_command(frozen=False, executable="python")[1].endswith("ui_server.py"), "source server command")
ok(launcher.app_url(5000, "t") == "http://127.0.0.1:5000/?token=t", "app URL is loopback only")
bc = launcher.browser_app_command("msedge.exe", "http://127.0.0.1:1/?token=t", r"C:\p")
ok(bc[1] == "--app=http://127.0.0.1:1/?token=t" and "--user-data-dir=C:\\p" in bc, "Edge --app window with its own profile")
called = []
orig_main = ui_server.main
ui_server.main = lambda argv: called.append(argv) or 0
try:
    launcher.main(["--server", "--no-autostart"])
    ok(called == [["--no-autostart"]], "--server runs ui_server.main")
finally:
    ui_server.main = orig_main
ok("X-Auth-Token" in read("windows/launcher.py") and "/api/shutdown" in read("windows/launcher.py"), "window close -> clean /api/shutdown")
ok("_parent_alive" in read("ui_server.py"), "engine exits when the Windows launcher dies")

section("launcher: leftover app window after a crash")
_prof = r"C:\Users\u\AppData\Local\Browser2ONVIF\app-window"
_rows = [
    (101, r'"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --app=http://127.0.0.1:1/?token=t --user-data-dir=C:\Users\u\AppData\Local\Browser2ONVIF\app-window --new-window'),
    (102, r'"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --type=renderer --user-data-dir="C:\Users\U\AppData\Local\Browser2ONVIF\app-window" --lang=en-US'),
    (103, r'"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --profile-directory=Default'),
    (104, r'"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --user-data-dir=C:\Users\u\AppData\Local\Browser2ONVIF\app-window2'),
    (105, r'"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --user-data-dir="C:\Users\u\AppData\Local\Browser2ONVIF\profiles\cam1"'),
    (106, r'msedge.exe --user-data-dir=C:/Users/u/AppData/Local/Browser2ONVIF/app-window\ --type=gpu-process'),
    (107, ""),
]
ok(launcher.app_window_pids(_rows, _prof) == [101, 102, 106], "app-window processes matched by exact profile (quotes, case, slashes)")
ok(launcher.app_window_pids(_rows, _prof, own_pid=101) == [102, 106], "own PID never matched")
_killed = []
ok(launcher.close_app_windows(_prof, process_list=lambda: _rows, kill_tree=_killed.append) == [101, 102, 106] and _killed == [101, 102, 106],
   "leftover app window processes are ended; the user's Edge and camera profiles are left alone")
ok(launcher.close_app_windows(_prof, process_list=lambda: 1 / 0, kill_tree=_killed.append) == [], "process lookup failure never blocks launch")


class _FakeProc:
    def __init__(self, polls, clock):
        self.polls, self.clock = list(polls), clock

    def poll(self):
        self.clock.t += 0.5
        return self.polls.pop(0) if self.polls else 0


class _Clock:
    t = 0.0

    def __call__(self):
        return self.t


def _launch(window_polls, find_results, server_alive=True):
    L = launcher.Launcher()
    clk = _Clock()
    L.server = types.SimpleNamespace(poll=lambda: None if server_alive else 0)
    procs, finds, closed = [], list(find_results), []

    def popen(cmd):
        procs.append(_FakeProc(window_polls.pop(0), clk))
        return procs[-1]

    def find(profile):
        clk.t += 2
        return finds.pop(0) if finds else []

    L.run_app_window(["msedge"], _prof, popen=popen, clock=clk, sleep=lambda s: None, find=find, close=closed.append)
    return len(procs), closed, finds


n, closed, _ = _launch([[None] * 20 + [0]], [])
ok(n == 1 and closed == [], "window open > a few seconds then closed: treated as the user closing it")
n, closed, left = _launch([[0]], [[9], [9], [9], []])
ok(n == 1 and closed == [] and left == [], "instant exit that handed off: launcher watches the other instance instead of quitting")
n, closed, _ = _launch([[0], [None] * 20 + [0]], [[]])
ok(n == 2 and closed == [_prof], "instant exit with nothing left: profile cleared and the window retried once")
n, closed, _ = _launch([[0], [0]], [[], []])
ok(n == 2, "retry happens only once")
n, closed, _ = _launch([[None] * 50], [], server_alive=False)
ok(n == 1 and closed == [_prof], "engine stopped (/api/shutdown or crash): its app window is closed too")
_lsrc = read("windows/launcher.py")
ok("close_app_windows(profile)" in _lsrc.split("def run(self):", 1)[1].split("self.start_server()", 1)[0],
   "launcher clears a crashed run's app window before starting")
ok("close_app_windows(self.profile)" in _lsrc.split("def run(self):", 1)[1], "launcher closes its app window on exit")

section("packaging files")
iss = read("windows/installer.iss")
for needle, label in (("[Setup]", "Setup section"), ("{autopf}\\{#AppName}", "Program Files install"), ("SetupIconFile={#IconFile}", "icon"),
                      ("Name: \"desktopicon\"", "desktop shortcut task"), ("Name: \"runatlogin\"", "run-at-login task"),
                      ("CurrentVersion\\Run", "HKCU Run value"), ("localport=3702", "firewall UDP 3702"), ("8600-8699", "firewall RTSP ports"),
                      ("[UninstallRun]", "uninstaller cleanup"), ("firewall delete rule", "firewall rules removed on uninstall"),
                      ("OutputBaseFilename={#OutputBaseName}", "output name from build script"), ("{group}\\{#AppName}", "Start Menu shortcut")):
    ok(needle in iss, f"installer.iss: {label}")
ok(iss.count("[") >= 8 and "#ifndef AppVersion" in iss, "installer.iss defines are overridable")
_run = iss.split("[Run]", 1)[1].split("[UninstallRun]", 1)[0]
_uninst = iss.split("[UninstallRun]", 1)[1].split("[UninstallDelete]", 1)[0]
_adds = [l for l in _run.splitlines() if "firewall add rule" in l]
ok(len(_adds) == 3 and all("profile=any" in l for l in _adds) and "profile=private" not in iss,
   "installer.iss: firewall rules cover every network profile (Public is the Windows default for new networks)")
ok('program=""{app}\\{#AppExe}""' in _adds[0] and "protocol=UDP localport=3702" in _adds[1] and "localport=8100-8199,8600-8699" in _adds[2],
   "installer.iss: firewall rules stay scoped to the app program and its ports")
_names = ["Browser2ONVIF", "Browser2ONVIF ONVIF discovery", "Browser2ONVIF ONVIF and RTSP"]
for _n in _names:
    _del = f'firewall delete rule name=""{_n}"""'
    ok(_del in _run and _run.index(_del) < _run.index("firewall add rule") and _del in _uninst and f'add rule name=""{_n}""' in _run,
       f"installer.iss: '{_n}' rule replaced on upgrade and removed on uninstall")
ps = read("windows/build_win.ps1")
for needle, label in (('[ValidateSet("release", "beta", "alpha")][string]$Channel', "-Channel"), ("$ExpiresDays", "-ExpiresDays"), ("$Version", "-Version"),
                      ("'^--channel$'", "--Channel GNU style"), ("build_info.json", "build_info.json stamp"), ("PyInstaller", "PyInstaller"),
                      ("--windowed", "windowed exe"), ("installer.iss", "Inno Setup"), ("-Windows-Setup", "Setup.exe naming"),
                      ("Get-FileHash", "SHA-256"), (".sha256", ".sha256 file"), ('"beta" { 60 } "alpha" { 30 }', "60/30-day defaults"),
                      ("generate_win_icon.py", "icon generation"), ("ffmpeg.exe", "bundled ffmpeg")):
    ok(needle in ps, f"build_win.ps1: {label}")
ok(ps.count("{") == ps.count("}") and ps.count("(") == ps.count(")"), "build_win.ps1 braces/parens balanced")
import shutil as _sh
if _sh.which("pwsh"):
    r = subprocess.run(["pwsh", "-NoProfile", "-Command", "$e=$null;[System.Management.Automation.Language.Parser]::ParseFile('%s',[ref]$null,[ref]$e)|Out-Null;$e.Count" % os.path.join(ROOT, "windows", "build_win.ps1")], capture_output=True, text=True)
    ok(r.stdout.strip() == "0", "build_win.ps1 parses in PowerShell")
try:
    import yaml
except ImportError:
    yaml = None
wf_text = read(".github/workflows/build-release.yml")
if yaml:
    wf = yaml.safe_load(wf_text)
    on = wf.get(True) or wf.get("on")
    ok(isinstance(wf, dict) and set(wf["jobs"]) == {"test", "build-macos", "build-windows", "build-docker", "publish-docker", "release", "release-windows"}, "workflow YAML valid with 7 jobs (incl. Docker)")
    ok(on["workflow_dispatch"]["inputs"]["channel"]["options"] == ["release", "beta", "alpha"], "workflow_dispatch channel input")
    ok("expires_days" in on["workflow_dispatch"]["inputs"], "workflow_dispatch expires_days input")
    ok(on["push"]["tags"] == ["v*"], "v* tags trigger")
    ok(wf["jobs"]["build-macos"]["runs-on"] == "macos-latest" and wf["jobs"]["build-windows"]["runs-on"] == "windows-latest", "macos-latest (arm64) + windows-latest runners")
    ok(wf["jobs"]["build-macos"]["needs"] == "test" and wf["jobs"]["build-windows"]["needs"] == "test", "both builds gated on tests")
    ok(wf["jobs"]["release"]["needs"] == ["test", "build-macos"] and "refs/tags/v" in wf["jobs"]["release"]["if"], "macOS-first release on tags waits only for tests + macOS")
    ok(wf["jobs"]["release-windows"]["needs"] == ["release", "build-windows"] and "refs/tags/v" in wf["jobs"]["release-windows"]["if"], "Windows assets attached to the release afterwards")
    ok(wf["jobs"]["publish-docker"]["needs"] == "build-docker" and "release" not in str(wf["jobs"]["build-docker"].get("needs")), "Docker runs independently of the release jobs")
    ok(wf["permissions"]["contents"] == "read" and wf["jobs"]["release"]["permissions"]["contents"] == "write" and wf["jobs"]["release-windows"]["permissions"]["contents"] == "write", "contents: read by default, write only for the release jobs")
else:
    ok(False, "PyYAML available for workflow validation")
ok("build_dmg.sh" in wf_text and "windows/build_win.ps1" in wf_text and "gh release create" in wf_text and "--draft" not in wf_text and "gh release upload" in wf_text, "workflow runs both builders + publishes macOS first, then uploads Windows")
ok("tests/test_windows_port.py" in wf_text and "test_dmg_packaging" in wf_text, "workflow runs all suites")
ok("upload-artifact" in wf_text and "*.dmg.sha256" in wf_text and "Setup.exe.sha256" in wf_text, "artifacts include checksums")

section("assets/AppIcon.ico")
ico_path = os.path.join(ROOT, "assets", "AppIcon.ico")
ok(os.path.isfile(ico_path), "AppIcon.ico exists")
with open(ico_path, "rb") as h:
    data = h.read()
reserved, kind, count = struct.unpack("<HHH", data[:6])
ok(reserved == 0 and kind == 1, "ICO header")
sizes = []
for i in range(count):
    w_, h_, _c, _r, planes, bpp, size, offset = struct.unpack("<BBBBHHII", data[6 + i * 16: 22 + i * 16])
    sizes.append(w_ or 256)
    ok(offset + size <= len(data), f"ICO entry {w_ or 256}px inside the file")
for s in (16, 24, 32, 48, 64, 128, 256):
    ok(s in sizes, f"ICO has {s}x{s}")
ok("sizes=" in read("scripts/generate_win_icon.py"), "generate_win_icon.py writes multi-size ICO")

section("macOS code paths untouched")
src = read("netutil.py")
ok('IFCONFIG = "/sbin/ifconfig"' in src and "with administrator privileges" in src, "macOS ifconfig/osascript alias code kept")
ok('"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"' in read("camera.py"), "macOS Chrome path kept")
ok('SECURITY = "/usr/bin/security"' in read("unifi.py"), "macOS Keychain code kept")
ok("/bin/launchctl" in read("app_core.py"), "macOS LaunchAgent code kept")
with Mac():
    ok(camera.chrome_path() in (None, "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "/Applications/Chromium.app/Contents/MacOS/Chromium"), "chrome_path macOS behaviour")

ba = read("build_app.sh")
ok("platform_compat.py" in ba and "platform_win.py" in ba, "macOS build_app.sh bundles the adapter modules (no ImportError in the .app)")
passed = sum(results)
print(f"{passed}/{len(results)} passed")
sys.exit(0 if passed == len(results) else 1)
