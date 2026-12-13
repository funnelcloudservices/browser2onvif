"""Keep one Browser2ONVIF engine per user and make sure nothing stale holds a camera's ports.

* InstanceLock: a lock file in the support folder, so two engines never fight over the same ports.
* stale engine / orphan encoder detection: a previous run (an old version that survived Update Now, a crash, a
  killed shell) can leave its ui_server.py engine or its ffmpeg encoders running; they are matched by path / args
  and ended before anything binds.
* prepare_listen_socket / bind_with_retry: SO_REUSEADDR (SO_EXCLUSIVEADDRUSE on Windows) plus a short backoff
  for ports the previous run is still releasing.
* port_holder / address_in_use_message: when a port really is taken, name the process that holds it.
"""
import os
import re
import socket
import subprocess
import sys
import time

ADDR_IN_USE_ERRNOS = {48, 98, 10048}   # macOS EADDRINUSE, Linux EADDRINUSE, Windows WSAEADDRINUSE
ENGINE_SCRIPT = "ui_server.py"


def _is_windows(windows=None):
    return sys.platform == "win32" if windows is None else bool(windows)


def is_addr_in_use(error):
    if not isinstance(error, OSError):
        return False
    return error.errno in ADDR_IN_USE_ERRNOS or getattr(error, "winerror", None) in ADDR_IN_USE_ERRNOS


def prepare_listen_socket(sock, windows=None):
    """Let a restarted camera rebind right away. On Windows SO_REUSEADDR would let another program bind the same
    port on top of ours, so SO_EXCLUSIVEADDRUSE is used there instead (Windows has no TIME_WAIT bind problem)."""
    try:
        if _is_windows(windows):
            sock.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", -5), 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    except OSError:
        pass


def bind_with_retry(bind, attempts=6, first_delay=0.25, max_delay=2.0, sleep=time.sleep, should_stop=None):
    """Run bind(); on 'address already in use' back off (0.25, 0.5, 1, 2, 2 s) and try again. Returns bind()'s value."""
    delay = first_delay
    for attempt in range(1, max(1, attempts) + 1):
        try:
            return bind()
        except OSError as error:
            if not is_addr_in_use(error) or attempt >= attempts or (should_stop is not None and should_stop()):
                raise
        sleep(delay)
        delay = min(delay * 2, max_delay)
    raise AssertionError("unreachable")


def _default_runner(argv, timeout):
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return result.returncode, result.stdout
    except (OSError, subprocess.SubprocessError, ValueError):
        return 1, ""


def _ip_matches(local_ip, ip):
    return ip is None or local_ip in (ip, "*", "0.0.0.0", "[::]", "::")


def parse_lsof(output, port, ip=None):
    """lsof -F pcn output -> first {"pid", "name"} listening on ip:port (or any address when ip is None)."""
    pid, name = None, ""
    for line in output.splitlines():
        if not line:
            continue
        tag, value = line[0], line[1:]
        if tag == "p":
            pid, name = (int(value) if value.isdigit() else None), ""
        elif tag == "c":
            name = value
        elif tag == "n" and pid is not None:
            local = value.split("->", 1)[0]
            host, _, local_port = local.rpartition(":")
            if local_port == str(port) and _ip_matches(host, ip):
                return {"pid": pid, "name": name or "unknown"}
    return None


def parse_netstat(output, port, ip=None):
    """netstat -ano -p TCP output -> PID listening on ip:port, or None."""
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() != "TCP" or parts[3].upper() != "LISTENING" or not parts[4].isdigit():
            continue
        host, _, local_port = parts[1].rpartition(":")
        if local_port == str(port) and _ip_matches(host, ip):
            return int(parts[4])
    return None


def port_holder(port, ip=None, runner=None, windows=None):
    """{"pid": int, "name": str} of the process listening on TCP ip:port, or None when it cannot be told."""
    runner = runner or _default_runner
    if _is_windows(windows):
        code, out = runner(["netstat", "-ano", "-p", "TCP"], 10)
        pid = parse_netstat(out, port, ip) if code == 0 else None
        if pid is None:
            return None
        name = "unknown"
        code, out = runner(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], 10)
        if code == 0 and out.strip().startswith('"'):
            name = out.strip().splitlines()[0].split('","', 1)[0].strip('"') or name
        return {"pid": pid, "name": name}
    code, out = runner(["lsof", "-nP", f"-iTCP:{int(port)}", "-sTCP:LISTEN", "-Fpcn"], 10)
    return parse_lsof(out, port, ip) if out else None


def describe_holder(holder, own_pid=None):
    own_pid = os.getpid() if own_pid is None else own_pid
    if not holder:
        return "another program"
    if holder.get("pid") == own_pid:
        return "Browser2ONVIF itself (an earlier run of this camera that did not stop)"
    return f"{holder.get('name') or 'unknown'} (PID {holder.get('pid')})"


def address_in_use_message(port, ip, holder, own_pid=None):
    return (f"Port {port} on {ip or 'this computer'} is already in use by {describe_holder(holder, own_pid)}. "
            "Quit that program or pick another port, then press Start.")


# ---------------------------------------------------------------- stale processes
def list_processes(windows=None, runner=None):
    """[(pid, ppid, command_line)]. ppid is None on Windows (CIM gives it, but a stale PID there is reused)."""
    if _is_windows(windows):
        import platform_win
        return [(pid, None, command) for pid, command in platform_win.process_list(runner)]
    code, out = (runner or _default_runner)(["ps", "-axo", "pid=,ppid=,command="], 10)
    rows = []
    for line in out.splitlines() if code == 0 else []:
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            rows.append((int(parts[0]), int(parts[1]), parts[2]))
    return rows


_ENCODER_SIGNATURE = re.compile(r"-f image2pipe\b.*-i pipe:0\b.*-f h264 pipe:1\b")


def is_engine_command(command):
    """Our engine: the bundled ui_server.py (macOS / source) or the frozen Windows exe started with --server."""
    if re.search(r"(^|[\\/\s])" + re.escape(ENGINE_SCRIPT) + r"(\s|$)", command) and "Browser2ONVIF" in command:
        return True
    return bool(re.search(r"Browser2ONVIF\.exe\"?\s+--server\b", command, re.IGNORECASE))


def is_encoder_command(command):
    """Our ffmpeg encoder (MJPEG frames on stdin -> raw H.264 on stdout), whichever ffmpeg binary ran it."""
    return "ffmpeg" in command.lower() and bool(_ENCODER_SIGNATURE.search(command))


def find_stale_engines(rows, own_pid=None, parent_pid=None):
    """Other Browser2ONVIF engines. Only called while holding the instance lock, so any other engine is left over
    from an earlier run (versions before the lock existed, or one whose shell died) and would hold camera ports."""
    own_pid = os.getpid() if own_pid is None else own_pid
    parent_pid = os.getppid() if parent_pid is None else parent_pid
    return sorted(pid for pid, _ppid, command in rows
                  if pid not in (own_pid, parent_pid) and is_engine_command(command))


def find_orphan_encoders(rows, own_pid=None, live_engines=()):
    """Encoders whose engine is gone (re-parented to launchd / init, or a parent that is not a live engine).
    On Windows (no ppid) every encoder counts: this runs at engine start, before this engine has any."""
    own_pid = os.getpid() if own_pid is None else own_pid
    keep = set(live_engines)
    return sorted(pid for pid, ppid, command in rows
                  if is_encoder_command(command) and ppid != own_pid and (ppid is None or ppid not in keep))


# ---------------------------------------------------------------- single instance
class InstanceLock:
    """An exclusive lock on <support>/instance.lock that lives as long as this engine (the OS drops it on exit)."""

    def __init__(self, path):
        self.path = path
        self._handle = None

    @property
    def held(self):
        return self._handle is not None

    def _try_lock(self, handle):
        if _is_windows():
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def acquire(self, wait=0.0, poll=0.25, sleep=time.sleep, clock=time.monotonic):
        if self._handle is not None:
            return True
        deadline = clock() + max(0.0, wait)
        while True:
            handle = None
            try:
                handle = open(self.path, "a+")
                self._try_lock(handle)
            except OSError:
                if handle is not None:
                    handle.close()
                if clock() >= deadline:
                    return False
                sleep(poll)
                continue
            try:
                handle.seek(0)
                handle.truncate()
                handle.write(str(os.getpid()))
                handle.flush()
            except OSError:
                pass
            self._handle = handle
            return True

    def holder_pid(self):
        try:
            with open(self.path) as handle:
                text = handle.read().strip()
            return int(text) if text.isdigit() else None
        except OSError:
            return None

    def release(self):
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            if _is_windows():
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            handle.close()
        except OSError:
            pass
