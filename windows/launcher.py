#!/usr/bin/env python3
"""Browser2ONVIF for Windows: native app window + optional system tray around ui_server.py.

    Browser2ONVIF.exe              open the app (starts the local engine, then a native window)
    Browser2ONVIF.exe --server     run only the engine (used internally; same flags as ui_server.py)

Window: pywebview (Microsoft Edge WebView2) when installed, else Microsoft Edge / Chrome in --app mode with
its own profile, so the window behaves like a native app and closing it is detected.
Tray: when pystray + Pillow are installed, closing the window keeps cameras running in the tray
(Open / Quit). Without them, closing the window quits and cleans up (IP aliases, Chrome, ffmpeg).

Imports cleanly on macOS and Linux (nothing Windows-only is imported at module level).
"""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = getattr(sys, "_MEIPASS", os.path.dirname(HERE))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

APP_TITLE = "Browser2ONVIF"
CREATE_NO_WINDOW = 0x08000000
HANDOFF_SECONDS = 5      # an app window that exits this fast handed off to another instance (or failed to start)
WATCH_INTERVAL = 2       # seconds between checks while the app window is open


def server_command(frozen=None, executable=None):
    """How to start the engine as a child process (frozen exe or python + ui_server.py)."""
    frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    executable = executable or sys.executable
    if frozen:
        return [executable, "--server", "--exit-with-parent"]
    return [executable, os.path.join(ROOT, "ui_server.py"), "--exit-with-parent"]


def parse_handshake(line):
    """The first stdout line of ui_server.py: {"port": N, "token": "..."} -> (port, token)."""
    data = json.loads(line)
    port, token = int(data["port"]), str(data["token"])
    if not 0 < port < 65536 or not token:
        raise ValueError("bad handshake")
    return port, token


def app_url(port, token):
    return f"http://127.0.0.1:{port}/?token={token}"


def browser_app_command(browser, url, profile):
    return [browser, f"--app={url}", f"--user-data-dir={profile}", "--no-first-run",
            "--no-default-browser-check", "--disable-extensions", "--window-size=1280,860", "--new-window"]


def _norm(text):
    return str(text).replace('"', "").replace("/", "\\").lower()


def app_window_pids(rows, profile, own_pid=None):
    """PIDs in [(pid, command_line)] whose command line uses exactly our app-window --user-data-dir.
    Matching the full profile path means the user's own Edge / Chrome windows are never touched."""
    needle = "--user-data-dir=" + _norm(profile).rstrip("\\")
    pids = set()
    for pid, command in rows:
        command = _norm(command)
        at = command.find(needle)
        while at != -1:
            rest = command[at + len(needle):].lstrip("\\")   # allow a trailing backslash
            if (rest == "" or rest[0] == " ") and pid != own_pid:
                pids.add(int(pid))
                break
            at = command.find(needle, at + 1)
    return sorted(pids)


def find_app_windows(profile, process_list=None):
    """PIDs of browser processes (any Edge/Chrome process type) holding our app-window profile."""
    if process_list is None:
        import platform_win
        process_list = platform_win.process_list
    try:
        return app_window_pids(process_list(), profile, os.getpid())
    except Exception:
        return []


def close_app_windows(profile, process_list=None, kill_tree=None):
    """End app windows left by a crashed or killed run (or still open when we quit). Returns the PIDs ended."""
    pids = find_app_windows(profile, process_list)
    if pids:
        if kill_tree is None:
            import platform_win
            kill_tree = platform_win.kill_tree
        for pid in pids:
            try:
                kill_tree(pid)
            except Exception:
                pass
    return pids


def find_app_browser():
    """Prefer Edge (always present on Windows 10/11) for the app window, then Chrome."""
    import platform_win
    candidates = platform_win.browser_candidates()
    edge = [c for c in candidates if c.lower().endswith("msedge.exe")]
    for candidate in edge + [c for c in candidates if c not in edge]:
        if os.path.isfile(candidate):
            return candidate
    return None


class Launcher:
    def __init__(self):
        self.server = None
        self.port = 0
        self.token = ""
        self.window = None
        self.tracker = None
        self.quitting = threading.Event()
        self.profile = None

    def start_server(self):
        kwargs = {"creationflags": CREATE_NO_WINDOW} if sys.platform == "win32" else {}
        self.server = subprocess.Popen(server_command(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                       stdin=subprocess.DEVNULL, text=True, **kwargs)
        line = self.server.stdout.readline()
        self.port, self.token = parse_handshake(line)

    def shutdown_server(self):
        """Ask the engine to stop cleanly (cameras, aliases, Chrome), then make sure it is gone."""
        if not self.server or self.server.poll() is not None:
            return
        try:
            request = urllib.request.Request(
                f"http://127.0.0.1:{self.port}/api/shutdown", data=b"{}", method="POST",
                headers={"Content-Type": "application/json", "X-Auth-Token": self.token})
            urllib.request.urlopen(request, timeout=5).read()
        except Exception:
            pass
        try:
            self.server.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.server.kill()

    def open_window(self):
        url = app_url(self.port, self.token)
        try:
            import webview  # pywebview -> Edge WebView2
        except ImportError:
            webview = None
        if webview is not None and threading.current_thread() is threading.main_thread():
            webview.create_window(APP_TITLE, url, width=1280, height=860, min_size=(900, 600))
            webview.start()
            return
        browser = find_app_browser()
        if browser:
            import platform_win
            profile = os.path.join(platform_win.support_dir_path(), "app-window")
            os.makedirs(profile, exist_ok=True)
            self.profile = profile
            self.run_app_window(browser_app_command(browser, url, profile), profile)
            return
        import webbrowser
        webbrowser.open(url)
        while not self.quitting.is_set() and self.server.poll() is None:
            time.sleep(1)

    def run_app_window(self, command, profile, popen=None, clock=None, sleep=None, find=None, close=None):
        """Open the Edge/Chrome --app window and return once the user has closed it (or the engine stopped).
        A window that exits within HANDOFF_SECONDS handed its URL to another instance on the same profile
        (e.g. one left by a crash), so that is not the user closing it: watch that instance instead, or, if
        none is left, clear the profile and try once more."""
        popen = popen or subprocess.Popen
        clock = clock or time.monotonic
        sleep = sleep or time.sleep
        find = find or find_app_windows
        close = close or close_app_windows
        for attempt in range(2):
            started = clock()
            self.window = popen(command)
            while self.window.poll() is None:
                if self.engine_stopped():
                    close(profile)     # the engine quit (/api/shutdown or a crash): take its window with it
                    return
                sleep(WATCH_INTERVAL / 4)
            if clock() - started >= HANDOFF_SECONDS:
                return                 # the user closed the window
            if find(profile):          # handed off: the window lives on in that instance, so watch it
                while find(profile):
                    if self.engine_stopped():
                        close(profile)
                        return
                    sleep(WATCH_INTERVAL)
                return
            if attempt == 0:           # exited at once and left nothing behind: clear the profile, retry once
                close(profile)
                continue
            return

    def engine_stopped(self):
        return self.quitting.is_set() or (self.server is not None and self.server.poll() is not None)

    def run_tray(self):
        try:
            import pystray
            from PIL import Image
        except ImportError:
            return False
        icon_path = os.path.join(ROOT, "assets", "AppIcon.png")
        image = Image.open(icon_path) if os.path.isfile(icon_path) else Image.new("RGB", (64, 64), (21, 94, 99))

        def on_open(_icon, _item):
            threading.Thread(target=self.open_window, daemon=True).start()

        def on_quit(icon, _item):
            self.quitting.set()
            icon.stop()

        menu = pystray.Menu(pystray.MenuItem("Open Browser2ONVIF", on_open, default=True),
                            pystray.MenuItem("Quit", on_quit))
        icon = pystray.Icon(APP_TITLE, image, APP_TITLE + " (cameras keep running)", menu)
        threading.Thread(target=self.open_window, daemon=True).start()
        icon.run()
        return True

    def start_window_tracker(self):
        """Remember the window's position, size and maximized state (window_state.json), restoring it when it opens."""
        try:
            import platform_win
            import window_tracker
            self.tracker = window_tracker.WindowTracker(platform_win.support_dir_path(), title=APP_TITLE)
            self.tracker.start()
        except Exception:
            self.tracker = None   # window memory is a convenience; never block the app

    def app_window_profile(self):
        try:
            import platform_win
            return os.path.join(platform_win.support_dir_path(), "app-window")
        except Exception:
            return None

    def run(self):
        profile = self.app_window_profile()
        if profile and sys.platform == "win32":
            close_app_windows(profile)   # a crashed/killed run's window would swallow ours and end this launch
        self.start_server()
        self.start_window_tracker()
        try:
            if not self.run_tray():
                self.open_window()
        finally:
            if self.tracker:
                self.tracker.stop()
            self.shutdown_server()
            if self.profile:
                close_app_windows(self.profile)   # e.g. tray Quit with the window still open


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "--server":
        import ui_server
        return ui_server.main(argv[1:])
    Launcher().run()
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
