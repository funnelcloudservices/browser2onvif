"""Windows 10/11 adapters for Browser2ONVIF (stdlib only: ctypes, winreg, subprocess).

Imports cleanly on macOS and Linux: every Windows API is loaded lazily inside the function that needs it,
and the API objects (advapi32, user32, shell32, the command runner) can be injected so the logic is tested
on any OS with mocks (tests/test_windows_port.py).

Covers: data folders, Credential Manager secrets, H.264 encoder probing (NVENC -> QuickSync -> AMF -> libx264),
Chrome / Edge discovery, netsh LAN IP aliases with administrator detection, display / window enumeration and
ffmpeg ddagrab / gdigrab capture, the HKCU Run login item, build_info.json and opening files / links.
"""
import ctypes
import functools
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import webbrowser

APP_NAME = "Browser2ONVIF"
CRED_PREFIX = APP_NAME + ":"
CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
CRED_MAX_BLOB = 5 * 512
ERROR_NOT_FOUND = 1168
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = APP_NAME
CREATE_NO_WINDOW = 0x08000000
NOT_ADMIN_HINT = ("Dedicated camera IP addresses need Browser2ONVIF to run as administrator on Windows. "
                  "Cameras will share this PC's address with their own ONVIF/RTSP ports instead. "
                  "To use dedicated addresses, right-click Browser2ONVIF and choose Run as administrator.")
HW_ENCODERS = ("h264_nvenc", "h264_qsv", "h264_amf")
SOFTWARE_ENCODERS = ("libx264", "libopenh264")   # GPL builds have libx264; the shipped LGPL build has OpenH264
ENCODER_PRIORITY = HW_ENCODERS + SOFTWARE_ENCODERS
CAPTURE_MARKER = "b2o-screencap"
_BROKEN = set()   # hardware encoders that failed at run time (this session)


def _no_window():
    return {"creationflags": CREATE_NO_WINDOW} if sys.platform == "win32" else {}


def _run(command, timeout=20, runner=None):
    """(returncode, stdout, stderr). Never raises for a missing tool."""
    runner = runner or subprocess.run
    try:
        result = runner(command, capture_output=True, text=True, timeout=timeout,
                        stdin=subprocess.DEVNULL, **_no_window())
    except (OSError, subprocess.SubprocessError) as error:
        return 1, "", str(error)
    return result.returncode, result.stdout or "", result.stderr or ""


# ---------------------------------------------------------------- paths
def local_appdata():
    return os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")


def support_dir_path():
    return os.path.join(local_appdata(), APP_NAME)


def logs_dir_path():
    return os.path.join(support_dir_path(), "Logs")


# ---------------------------------------------------------------- Credential Manager
class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]


class CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", ctypes.c_uint32),
        ("Type", ctypes.c_uint32),
        ("TargetName", ctypes.c_wchar_p),
        ("Comment", ctypes.c_wchar_p),
        ("LastWritten", FILETIME),
        ("CredentialBlobSize", ctypes.c_uint32),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", ctypes.c_uint32),
        ("AttributeCount", ctypes.c_uint32),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", ctypes.c_wchar_p),
        ("UserName", ctypes.c_wchar_p),
    ]


PCREDENTIALW = ctypes.POINTER(CREDENTIALW)
_ACCOUNT = re.compile(r"[A-Za-z0-9._-]{1,64}")


def target_name(account):
    return CRED_PREFIX + account


def _advapi():
    lib = ctypes.WinDLL("advapi32", use_last_error=True)
    lib.CredWriteW.argtypes = [PCREDENTIALW, ctypes.c_uint32]
    lib.CredWriteW.restype = ctypes.c_int
    lib.CredReadW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(PCREDENTIALW)]
    lib.CredReadW.restype = ctypes.c_int
    lib.CredDeleteW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32]
    lib.CredDeleteW.restype = ctypes.c_int
    lib.CredFree.argtypes = [ctypes.c_void_p]
    lib.CredFree.restype = None
    return lib


def _last_error():
    getter = getattr(ctypes, "get_last_error", None)
    return getter() if getter else 0


def set_secret(account, secret, api=None):
    """Store or replace one secret as a generic credential 'Browser2ONVIF:<account>'. Empty deletes.

    Same contract as unifi.save_secret on macOS: returns (ok, message) and never puts the secret in a message.
    """
    if not _ACCOUNT.fullmatch(str(account or "")):
        return False, "Credential account name is not valid."
    if not secret:
        delete_secret(account, api)
        return True, ""
    blob = secret.encode("utf-16-le")
    if len(blob) > CRED_MAX_BLOB:
        return False, "That secret is too long for Windows Credential Manager."
    api = api or _advapi()
    buffer = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    cred = CREDENTIALW()
    cred.Type = CRED_TYPE_GENERIC
    cred.TargetName = target_name(account)
    cred.Comment = "Browser2ONVIF"
    cred.CredentialBlobSize = len(blob)
    cred.CredentialBlob = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))
    cred.Persist = CRED_PERSIST_LOCAL_MACHINE
    cred.UserName = account
    if not api.CredWriteW(ctypes.byref(cred), 0):
        return False, f"Windows Credential Manager could not store the secret (error {_last_error()})."
    if get_secret(account, api) != secret:
        return False, "Windows Credential Manager did not keep the new secret. Try again."
    return True, ""


def get_secret(account, api=None):
    """The stored secret, or '' when there is none (same as unifi.load_secret)."""
    if not _ACCOUNT.fullmatch(str(account or "")):
        return ""
    api = api or _advapi()
    pointer = PCREDENTIALW()
    if not api.CredReadW(target_name(account), CRED_TYPE_GENERIC, 0, ctypes.byref(pointer)):
        return ""
    try:
        cred = pointer.contents
        size = int(cred.CredentialBlobSize)
        if not size or not cred.CredentialBlob:
            return ""
        raw = ctypes.string_at(cred.CredentialBlob, size)
        try:
            return raw.decode("utf-16-le")
        except UnicodeDecodeError:
            return raw.decode("utf-8", "replace")
    finally:
        api.CredFree(pointer)


def delete_secret(account, api=None):
    """True when a credential was removed (or none existed)."""
    if not _ACCOUNT.fullmatch(str(account or "")):
        return False
    api = api or _advapi()
    if api.CredDeleteW(target_name(account), CRED_TYPE_GENERIC, 0):
        return True
    return _last_error() in (0, ERROR_NOT_FOUND)


# ---------------------------------------------------------------- administrator / UAC
def is_admin(shell32=None):
    try:
        shell32 = shell32 or ctypes.windll.shell32
        return bool(shell32.IsUserAnAdmin())
    except Exception:
        return False


# ---------------------------------------------------------------- ffmpeg + encoders
def ffmpeg_candidates(here):
    return [
        os.environ.get("BROWSER2ONVIF_FFMPEG"),
        os.path.join(here, "ffmpeg.exe"),
        os.path.join(here, "vendor", "ffmpeg.exe"),
        os.path.join(os.path.dirname(sys.executable), "ffmpeg.exe"),
        os.path.join(support_dir_path(), "ffmpeg.exe"),
        shutil.which("ffmpeg.exe") or shutil.which("ffmpeg"),
    ]


def ffmpeg_path(here):
    for candidate in ffmpeg_candidates(here):
        if candidate and os.path.isfile(candidate):
            return candidate
    return None


def probe_command(binary, encoder):
    """A one-second synthetic encode that only succeeds when the GPU encoder really works."""
    return [binary, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
            "color=c=black:s=1280x720:r=10", "-frames:v", "5", "-pix_fmt",
            "nv12" if encoder == "h264_qsv" else "yuv420p", "-c:v", encoder, "-f", "null", "-"]


@functools.lru_cache(maxsize=16)
def _probe(binary, encoder):
    code, _out, _err = _run(probe_command(binary, encoder), timeout=20)
    return code == 0


def pick_encoder(binary, available, forced="", prober=None):
    """NVENC (NVIDIA) -> QuickSync (Intel) -> AMF (AMD) -> libx264 (GPL builds) or libopenh264 (LGPL builds). 'available' is ffmpeg -encoders."""
    prober = prober or _probe
    if forced in ENCODER_PRIORITY and forced in available:
        return forced
    for name in HW_ENCODERS:
        if name in available and name not in _BROKEN and prober(binary, name):
            return name
    for name in SOFTWARE_ENCODERS:
        if name in available:
            return name
    return "libx264"


def mark_encoder_broken(name):
    if name in HW_ENCODERS:
        _BROKEN.add(name)


def encoder_args(encoder, fps, bitrate="2500k", level="3.1"):
    """Low-latency, B-frame-free H.264 flags; SPS/PPS repeated on every keyframe for RTSP clients."""
    kbps = int(str(bitrate)[:-1]) if str(bitrate).lower().endswith("k") and str(bitrate)[:-1].isdigit() else 2500
    bufsize = f"{max(1, int(round(kbps * 0.4)))}k"   # 1000k at the default 2500k
    gop = str(fps)
    repeat = ["-bsf:v", "dump_extra=freq=keyframe"]
    if encoder == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p1", "-tune", "ull", "-zerolatency", "1", "-rc", "cbr",
                "-pix_fmt", "yuv420p", "-profile:v", "baseline", "-g", gop, "-bf", "0", "-forced-idr", "1",
                "-b:v", bitrate, "-maxrate", bitrate, "-bufsize", bufsize] + repeat
    if encoder == "h264_qsv":
        return ["-c:v", "h264_qsv", "-preset", "veryfast", "-look_ahead", "0", "-async_depth", "1",
                "-pix_fmt", "nv12", "-profile:v", "main", "-g", gop, "-bf", "0",
                "-b:v", bitrate, "-maxrate", bitrate, "-bufsize", bufsize] + repeat
    if encoder == "h264_amf":
        return ["-c:v", "h264_amf", "-usage", "ultralowlatency", "-quality", "speed", "-rc", "cbr",
                "-pix_fmt", "yuv420p", "-profile:v", "main", "-g", gop, "-bf", "0",
                "-b:v", bitrate, "-maxrate", bitrate, "-bufsize", bufsize] + repeat
    if encoder == "libopenh264":
        import platform_compat
        return platform_compat.openh264_args(fps, bitrate)
    return ["-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-pix_fmt", "yuv420p",
            "-profile:v", "baseline", "-level", level, "-g", gop, "-keyint_min", gop, "-sc_threshold", "0",
            "-b:v", bitrate, "-maxrate", bitrate, "-bufsize", bufsize,
            "-x264-params", "repeat-headers=1:annexb=1:sliced-threads=0:slices=1"]


# ---------------------------------------------------------------- Chrome / Edge
def browser_candidates(env=None):
    env = os.environ if env is None else env
    roots = [env.get("ProgramFiles"), env.get("ProgramFiles(x86)"), env.get("ProgramW6432"), env.get("LOCALAPPDATA")]
    roots = [r for r in roots if r]
    found = []
    for rel in (("Google", "Chrome", "Application", "chrome.exe"),
                ("Microsoft", "Edge", "Application", "msedge.exe"),
                ("Chromium", "Application", "chrome.exe")):
        for root in roots:
            path = os.path.join(root, *rel)
            if path not in found:
                found.append(path)
    return found


def chrome_path(env=None, exists=os.path.isfile):
    for candidate in browser_candidates(env):
        if exists(candidate):
            return candidate
    return None


# ---------------------------------------------------------------- network (PowerShell + netsh)
_PS_NET = (
    "$ErrorActionPreference='SilentlyContinue';"
    "$r=Get-NetRoute -DestinationPrefix '0.0.0.0/0'|Sort-Object RouteMetric|Select-Object -First 1;"
    "$a=Get-NetIPAddress -AddressFamily IPv4|ForEach-Object{$n=Get-NetAdapter -InterfaceIndex $_.InterfaceIndex;"
    "[pscustomobject]@{alias=$_.InterfaceAlias;index=$_.InterfaceIndex;ip=$_.IPAddress;prefix=$_.PrefixLength;"
    "mac=$n.MacAddress;dhcp=[string]$_.PrefixOrigin}};"
    "[pscustomobject]@{default_index=$r.ifIndex;addresses=@($a)}|ConvertTo-Json -Depth 4 -Compress"
)


def _is_ipv4(value):
    try:
        ipaddress.IPv4Address(str(value))
        return bool(re.fullmatch(r"[0-9]{1,3}(\.[0-9]{1,3}){3}", str(value)))
    except ValueError:
        return False


def is_iface(value):
    """Windows interface aliases ('Ethernet', 'Wi-Fi 2', 'vEthernet (LAN)'): printable, no quotes."""
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._()#-]{0,79}", value))


def network_snapshot(runner=None):
    code, out, _err = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", _PS_NET], 30, runner)
    try:
        data = json.loads(out) if code == 0 and out.strip() else {}
    except ValueError:
        data = {}
    addresses = data.get("addresses") or []
    if isinstance(addresses, dict):
        addresses = [addresses]
    clean = [a for a in addresses if isinstance(a, dict) and _is_ipv4(a.get("ip"))]
    return {"default_index": data.get("default_index"), "addresses": clean}


def prefix_to_mask(prefix):
    try:
        return str(ipaddress.IPv4Network(f"0.0.0.0/{int(prefix)}").netmask)
    except (TypeError, ValueError):
        return "255.255.255.0"


def primary_interface(snapshot=None):
    snap = snapshot or network_snapshot()
    rows = snap["addresses"]
    best = [a for a in rows if a.get("index") == snap.get("default_index") and not str(a["ip"]).startswith("169.254.")]
    best = best or [a for a in rows if not str(a["ip"]).startswith(("127.", "169.254."))]
    if not best:
        return "Ethernet", None
    best.sort(key=lambda a: str(a.get("dhcp", "")).lower() != "dhcp")   # the DHCP/primary address first
    return best[0].get("alias") or "Ethernet", best[0]["ip"]


def subnet_mask(iface, snapshot=None):
    snap = snapshot or network_snapshot()
    for row in snap["addresses"]:
        if row.get("alias") == iface:
            return prefix_to_mask(row.get("prefix"))
    return "255.255.255.0"


def mac_address(iface, snapshot=None):
    snap = snapshot or network_snapshot()
    for row in snap["addresses"]:
        if row.get("alias") == iface and row.get("mac"):
            return str(row["mac"]).replace("-", ":").upper()
    return "00:00:00:00:00:00"


def interface_addresses(iface, snapshot=None):
    snap = snapshot or network_snapshot()
    return [row["ip"] for row in snap["addresses"] if row.get("alias") == iface]


def all_interfaces(snapshot=None):
    snap = snapshot or network_snapshot()
    names = []
    for row in snap["addresses"]:
        if row.get("alias") and row["alias"] not in names:
            names.append(row["alias"])
    return names


def address_is_local(ip, snapshot=None):
    snap = snapshot or network_snapshot()
    return _is_ipv4(ip) and any(row["ip"] == ip for row in snap["addresses"])


def ping_command(ip):
    return ["ping", "-n", "1", "-w", "300", ip]


def ip_in_use(ip, runner=None):
    if not _is_ipv4(ip):
        return True
    code, out, _err = _run(ping_command(ip), 5, runner)
    # Windows ping exits 0 for "Destination host unreachable" replies from our own host; require a TTL.
    return code == 0 and "TTL=" in out.upper()


def netsh_add_command(iface, ip, netmask):
    return ["netsh", "interface", "ipv4", "add", "address", f"name={iface}", f"address={ip}",
            f"mask={netmask}", "skipassource=true"]


def netsh_delete_command(iface, ip):
    return ["netsh", "interface", "ipv4", "delete", "address", f"name={iface}", f"address={ip}"]


def add_aliases(iface, addresses, netmask, runner=None, admin=None):
    """Add LAN addresses with netsh. Needs an elevated (administrator) process. Returns (ok, message)."""
    if not addresses:
        return True, ""
    if not is_iface(iface) or not _is_ipv4(netmask) or not all(_is_ipv4(ip) for ip in addresses):
        return False, "refusing to change an unexpected network address"
    if not (is_admin() if admin is None else admin):
        return False, NOT_ADMIN_HINT
    for ip in addresses:
        code, out, err = _run(netsh_add_command(iface, ip, netmask), 20, runner)
        if code != 0:
            detail = (err or out or "netsh failed").strip().splitlines()
            hint = " If this adapter gets its address from DHCP, give it a static address or use shared-IP cameras."
            return False, f"netsh could not add {ip}: {detail[-1] if detail else 'failed'}.{hint}"
    return True, ""


def remove_aliases(iface, addresses, runner=None, admin=None, present=None):
    present = set(interface_addresses(iface) if present is None else present)
    addresses = [ip for ip in addresses if ip in present and _is_ipv4(ip)]
    if not addresses:
        return True, ""
    if not is_iface(iface):
        return False, "refusing to change an unexpected network address"
    if not (is_admin() if admin is None else admin):
        return False, NOT_ADMIN_HINT
    for ip in addresses:
        code, out, err = _run(netsh_delete_command(iface, ip), 20, runner)
        if code != 0:
            return False, f"netsh could not remove {ip}: {(err or out or 'failed').strip()[:200]}"
    return True, ""


# ---------------------------------------------------------------- displays + windows
def _enum_monitors_raw():
    """[{'device', 'left', 'top', 'right', 'bottom', 'primary'}] via EnumDisplayMonitors / GetMonitorInfoW."""
    from ctypes import wintypes
    user32 = ctypes.windll.user32

    class MONITORINFOEXW(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                    ("dwFlags", wintypes.DWORD), ("szDevice", wintypes.WCHAR * 32)]

    found = []
    proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT),
                                   wintypes.LPARAM)

    def callback(hmon, _hdc, _rect, _data):
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            r = info.rcMonitor
            found.append({"device": info.szDevice, "left": r.left, "top": r.top, "right": r.right,
                          "bottom": r.bottom, "primary": bool(info.dwFlags & 1)})
        return True

    user32.EnumDisplayMonitors(None, None, proc_type(callback), 0)
    return found


def _process_image(pid):
    from ctypes import wintypes
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buffer = ctypes.create_unicode_buffer(1024)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return buffer.value
        return ""
    finally:
        kernel32.CloseHandle(handle)


def _enum_windows_raw():
    """[{'hwnd', 'title', 'exe', 'pid', 'left', 'top', 'right', 'bottom', 'tool', 'cloaked'}] via EnumWindows."""
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    try:
        dwmapi = ctypes.windll.dwmapi
    except OSError:
        dwmapi = None
    found = []
    proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def callback(hwnd, _data):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        cloaked = ctypes.c_int(0)
        if dwmapi is not None:
            dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
        exstyle = user32.GetWindowLongW(hwnd, -20)
        found.append({"hwnd": int(hwnd or 0), "title": buffer.value, "exe": _process_image(pid.value),
                      "pid": pid.value, "left": rect.left, "top": rect.top, "right": rect.right,
                      "bottom": rect.bottom, "tool": bool(exstyle & 0x80), "cloaked": bool(cloaked.value)})
        return True

    user32.EnumWindows(proc_type(callback), 0)
    return found


def displays_from_raw(monitors):
    displays = []
    for index, mon in enumerate(monitors[:32]):
        width, height = int(mon["right"] - mon["left"]), int(mon["bottom"] - mon["top"])
        device = str(mon.get("device") or "").replace("\\\\.\\", "")
        displays.append({"id": index + 1, "name": f"Display {index + 1}" + (" (main)" if mon.get("primary") else ""),
                         "model": device, "main": bool(mon.get("primary")), "width": width, "height": height,
                         "left": int(mon["left"]), "top": int(mon["top"]), "output_idx": index})
    return displays


def windows_from_raw(rows, own_pid=None):
    own_pid = os.getpid() if own_pid is None else own_pid
    windows = []
    for row in rows:
        width, height = int(row["right"] - row["left"]), int(row["bottom"] - row["top"])
        if (not row.get("title") or row.get("tool") or row.get("cloaked") or row.get("pid") == own_pid
                or width < 50 or height < 50 or int(row.get("hwnd") or 0) <= 0):
            continue
        exe = str(row.get("exe") or "")
        base = os.path.basename(exe.replace("\\", "/"))
        app = base[:-4] if base.lower().endswith(".exe") else base
        windows.append({"id": int(row["hwnd"]), "app": app or "Window", "bundle_id": base,
                        "title": row["title"], "width": width, "height": height})
    return windows[:500]


def list_capture_sources(monitor_source=None, window_source=None):
    """Same JSON schema as the macOS helper's '--list': {permission, displays[], windows[]}."""
    try:
        displays = displays_from_raw((monitor_source or _enum_monitors_raw)())
        windows = windows_from_raw((window_source or _enum_windows_raw)())
    except Exception as error:
        return {"permission": True, "displays": [], "windows": [], "error": f"Could not list windows ({type(error).__name__})."}
    return {"permission": True, "displays": displays, "windows": windows}


def window_title(hwnd):
    """The current title of a window handle ('' when the window is gone)."""
    try:
        user32 = ctypes.windll.user32
        if not user32.IsWindow(hwnd):
            return ""
        length = user32.GetWindowTextLengthW(hwnd)
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        return buffer.value
    except Exception:
        return ""


@functools.lru_cache(maxsize=4)
def has_ddagrab(binary):
    code, out, _err = _run([binary, "-hide_banner", "-filters"], 15)
    return code == 0 and " ddagrab " in out


def capture_command(binary, spec, fps, width, height, use_ddagrab=False, monitors=None, title_lookup=None, fit="fit"):
    """ffmpeg command that captures a display or window and writes a stream of JPEG frames to stdout.

    Display: ddagrab (Desktop Duplication, GPU) when available, else gdigrab on the monitor rectangle.
    Window: gdigrab title=<current window title>. Output is letterboxed to width x height like the Mac helper.
    """
    kind = spec.get("source_type")
    if fit == "stretch":
        fit = f"scale={width}:{height},format=yuvj420p"
    else:
        fit = (f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
               f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,format=yuvj420p")
    command = [binary, "-hide_banner", "-nostats", "-loglevel", "error"]
    if kind == "display":
        index = max(1, int(spec.get("display_id") or 1)) - 1
        if use_ddagrab:
            command += ["-f", "lavfi", "-i",
                        f"ddagrab=output_idx={index}:framerate={fps}:draw_mouse=0,hwdownload,format=bgra"]
        else:
            mons = monitors if monitors is not None else displays_from_raw(_enum_monitors_raw())
            mon = mons[index] if index < len(mons) else None
            command += ["-f", "gdigrab", "-framerate", str(fps), "-draw_mouse", "0"]
            if mon:
                command += ["-offset_x", str(mon["left"]), "-offset_y", str(mon["top"]),
                            "-video_size", f"{mon['width']}x{mon['height']}"]
            command += ["-i", "desktop"]
    else:
        hwnd = int(spec.get("window_id") or 0)
        title = (title_lookup or window_title)(hwnd) or str(spec.get("window_title") or "")
        if not title:
            raise RuntimeError("the window or display is not available (closed, minimized away, or unplugged)")
        command += ["-f", "gdigrab", "-framerate", str(fps), "-draw_mouse", "0", "-i", f"title={title}"]
    command += ["-vf", fit, "-an", "-c:v", "mjpeg", "-q:v", "5", "-metadata", f"comment={CAPTURE_MARKER}",
                "-f", "image2pipe", "pipe:1"]
    return command


def split_jpegs(buffer):
    """Split a concatenated MJPEG byte stream into complete JPEG frames. -> (frames, remaining_bytes)."""
    frames = []
    data = bytes(buffer)
    while True:
        start = data.find(b"\xff\xd8")
        if start < 0:
            return frames, b""
        end = data.find(b"\xff\xd9", start + 2)
        if end < 0:
            return frames, data[start:]
        frames.append(data[start:end + 2])
        data = data[end + 2:]


# ---------------------------------------------------------------- processes
def process_list(runner=None):
    """[(pid, command_line)] for every process (PowerShell CIM, locale independent)."""
    script = ("Get-CimInstance Win32_Process | Select-Object ProcessId,CommandLine | "
              "ConvertTo-Json -Compress")
    code, out, _err = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], 30, runner)
    try:
        rows = json.loads(out) if code == 0 and out.strip() else []
    except ValueError:
        return []
    if isinstance(rows, dict):
        rows = [rows]
    return [(int(r["ProcessId"]), str(r.get("CommandLine") or "")) for r in rows
            if isinstance(r, dict) and str(r.get("ProcessId", "")).isdigit()]


def kill_tree_command(pid, force=True):
    return ["taskkill", "/PID", str(int(pid)), "/T"] + (["/F"] if force else [])


def kill_tree(pid, runner=None):
    code, _out, _err = _run(kill_tree_command(pid), 15, runner)
    return code == 0


def pid_alive(pid):
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return code.value == 259   # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return False


def open_target(target):
    """Open a downloaded installer or a link: os.startfile for files, the default browser for URLs."""
    text = str(target)
    if re.match(r"^https?://", text, re.I):
        return webbrowser.open(text)
    starter = getattr(os, "startfile", None)
    if starter is None:
        raise RuntimeError("Opening files needs Windows.")
    starter(text)
    return True


# ---------------------------------------------------------------- login item (HKCU Run)
def login_command(executable=None, frozen=None, script=None):
    frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    executable = executable or sys.executable
    if frozen:
        return f'"{executable}"'
    pythonw = os.path.join(os.path.dirname(executable), "pythonw.exe")
    launcher = script or os.path.join(os.path.dirname(os.path.abspath(__file__)), "windows", "launcher.py")
    return f'"{pythonw if os.path.isfile(pythonw) else executable}" "{launcher}"'


def set_login_item(enabled, log, registry=None, command=None):
    """Write or remove HKCU\\...\\Run\\Browser2ONVIF (the Windows counterpart of the macOS LaunchAgent)."""
    try:
        registry = registry or __import__("winreg")
    except ImportError:
        log("Open at login is only available on Windows and macOS.")
        return False
    try:
        key = registry.CreateKeyEx(registry.HKEY_CURRENT_USER, RUN_KEY, 0, registry.KEY_SET_VALUE)
        try:
            if enabled:
                registry.SetValueEx(key, RUN_VALUE, 0, registry.REG_SZ, command or login_command())
            else:
                try:
                    registry.DeleteValue(key, RUN_VALUE)
                except FileNotFoundError:
                    pass
        finally:
            registry.CloseKey(key)
    except OSError as error:
        log(f"Could not change the open-at-login setting ({error}).")
        return False
    log("This app will open at login." if enabled else "Removed the login item.")
    return True


def login_item_enabled(registry=None):
    try:
        registry = registry or __import__("winreg")
        key = registry.OpenKey(registry.HKEY_CURRENT_USER, RUN_KEY, 0, registry.KEY_READ)
        try:
            registry.QueryValueEx(key, RUN_VALUE)
            return True
        finally:
            registry.CloseKey(key)
    except (ImportError, OSError):
        return False


# ---------------------------------------------------------------- build_info.json
def build_info_candidates(module_dir=None):
    module_dir = module_dir or os.path.dirname(os.path.abspath(__file__))
    folders = [os.path.dirname(os.path.abspath(sys.executable)) if getattr(sys, "frozen", False) else None,
               getattr(sys, "_MEIPASS", None), module_dir, os.path.dirname(module_dir)]
    return [os.path.join(f, "build_info.json") for f in folders if f]


def find_build_info(module_dir=None):
    for path in build_info_candidates(module_dir):
        if os.path.isfile(path):
            return path
    return None


def read_build_info_json(path):
    """{'version', 'channel', 'build_date', 'expires_at'} from build_info.json; {} when missing/damaged."""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}
