"""Windows: remember and restore the app window (pywebview or Edge --app) across launches, multi-monitor safe.

A background thread finds the window by title, restores the saved placement once (clamped to the monitors connected
now, so a window saved on an unplugged monitor reopens on the primary one), then saves changes after they hold still for
one poll (so dragging does not spam the disk) to <support dir>/window_state.json. The Win32 calls live in Win32Backend
(ctypes, imported lazily, so this module imports on macOS/Linux); the logic is tested with a fake backend.
All coordinates are physical screen pixels: the tracker thread opts into per-monitor DPI awareness so reading and
placing agree whatever the launcher process' own awareness is. Coordinates may be negative (monitors left of / above
the primary). Structure drafted on aiserver (qwen2.5-coder:14b); the Win32 layer and loop were rewritten after review.
"""
import threading
import time

import window_state

TITLE = "Browser2ONVIF"
SKIP_CLASSES = ("ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS", "CabinetWClass")   # console, Terminal, Explorer folder
SWP_NOZORDER, SWP_NOACTIVATE = 0x0004, 0x0010
SW_MAXIMIZE, SW_SHOWMAXIMIZED = 3, 3
MONITOR_DEFAULTTONEAREST = 2
MONITORINFOF_PRIMARY = 1


class Win32Backend:
    """Thin ctypes wrapper (Windows only). Every method returns plain Python values."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self.ctypes, self.wt = ctypes, wintypes
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        u = self.user32

        class RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

        class POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        class WINDOWPLACEMENT(ctypes.Structure):
            _fields_ = [("length", wintypes.UINT), ("flags", wintypes.UINT), ("showCmd", wintypes.UINT),
                        ("ptMinPosition", POINT), ("ptMaxPosition", POINT), ("rcNormalPosition", RECT)]

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", wintypes.DWORD)]

        self.RECT, self.WINDOWPLACEMENT, self.MONITORINFO = RECT, WINDOWPLACEMENT, MONITORINFO
        self.ENUMWINDOWS = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        self.ENUMMONITORS = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(RECT), wintypes.LPARAM)
        u.EnumWindows.argtypes = [self.ENUMWINDOWS, wintypes.LPARAM]
        u.EnumDisplayMonitors.argtypes = [wintypes.HDC, ctypes.POINTER(RECT), self.ENUMMONITORS, wintypes.LPARAM]
        u.IsWindowVisible.argtypes = [wintypes.HWND]
        u.IsIconic.argtypes = [wintypes.HWND]
        u.IsWindow.argtypes = [wintypes.HWND]
        u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
        u.GetWindowPlacement.argtypes = [wintypes.HWND, ctypes.POINTER(WINDOWPLACEMENT)]
        u.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        u.MonitorFromWindow.restype = wintypes.HMONITOR
        u.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
        u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
        u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        self.console = ctypes.windll.kernel32.GetConsoleWindow()

    def _dpi_aware(self):
        """Per-monitor v2 for the calling thread (physical pixels); harmless when unsupported (older Windows)."""
        try:
            self.user32.SetThreadDpiAwarenessContext(self.ctypes.c_void_p(-4))
        except Exception:
            pass

    def _text(self, fn, hwnd):
        buffer = self.ctypes.create_unicode_buffer(256)
        fn(hwnd, buffer, 256)
        return buffer.value

    def find_window(self, title):
        self._dpi_aware()
        found = []

        def visit(hwnd, _lparam):
            if self.user32.IsWindowVisible(hwnd) and hwnd != self.console:
                text = self._text(self.user32.GetWindowTextW, hwnd)
                if (text == title or text.startswith(title + " ")) and \
                        self._text(self.user32.GetClassNameW, hwnd) not in SKIP_CLASSES:
                    found.append(hwnd)
                    return False
            return True

        self.user32.EnumWindows(self.ENUMWINDOWS(visit), 0)
        return found[0] if found else None

    def _monitor_info(self, hwnd):
        info = self.MONITORINFO()
        info.cbSize = self.ctypes.sizeof(self.MONITORINFO)
        monitor = self.user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
        return info if monitor and self.user32.GetMonitorInfoW(monitor, self.ctypes.byref(info)) else None

    def get_rect(self, hwnd):
        """(x, y, width, height, maximized) in screen pixels, or None while minimized / gone. A maximized window
        reports its restored (normal) rectangle, converted from work-area to screen coordinates."""
        self._dpi_aware()
        if not self.user32.IsWindow(hwnd) or self.user32.IsIconic(hwnd):
            return None
        placement = self.WINDOWPLACEMENT()
        placement.length = self.ctypes.sizeof(self.WINDOWPLACEMENT)
        if not self.user32.GetWindowPlacement(hwnd, self.ctypes.byref(placement)):
            return None
        if placement.showCmd == SW_SHOWMAXIMIZED:
            r, dx, dy = placement.rcNormalPosition, 0, 0
            info = self._monitor_info(hwnd)
            if info:
                dx, dy = info.rcWork.left - info.rcMonitor.left, info.rcWork.top - info.rcMonitor.top
            return (r.left + dx, r.top + dy, r.right - r.left, r.bottom - r.top, True)
        r = self.RECT()
        if not self.user32.GetWindowRect(hwnd, self.ctypes.byref(r)):
            return None
        return (r.left, r.top, r.right - r.left, r.bottom - r.top, False)

    def monitors(self):
        """Work areas (left, top, right, bottom), primary first."""
        self._dpi_aware()
        found = []

        def visit(hmonitor, _hdc, _rect, _lparam):
            info = self.MONITORINFO()
            info.cbSize = self.ctypes.sizeof(self.MONITORINFO)
            if self.user32.GetMonitorInfoW(hmonitor, self.ctypes.byref(info)):
                w = info.rcWork
                found.append((bool(info.dwFlags & MONITORINFOF_PRIMARY), (w.left, w.top, w.right, w.bottom)))
            return True

        self.user32.EnumDisplayMonitors(None, None, self.ENUMMONITORS(visit), 0)
        found.sort(key=lambda item: not item[0])
        return [area for _primary, area in found]

    def place(self, hwnd, x, y, width, height, maximized):
        self._dpi_aware()
        self.user32.SetWindowPos(hwnd, None, int(x), int(y), int(width), int(height), SWP_NOZORDER | SWP_NOACTIVATE)
        if maximized:
            self.user32.ShowWindow(hwnd, SW_MAXIMIZE)


class WindowTracker:
    def __init__(self, directory, title=TITLE, backend=None, interval=1.0, sleep=None):
        self.directory = directory
        self.title = title
        self.backend = backend
        self.interval = interval
        self.stop_event = threading.Event()
        self._sleep = sleep or (lambda seconds: self.stop_event.wait(seconds))
        self._pending = None    # last reading, saved once it repeats
        self._saved = None
        self._seen = False

    def restore_once(self, hwnd=None):
        """Place the window where it was (clamped to the connected monitors). True when a window was found."""
        hwnd = hwnd or self.backend.find_window(self.title)
        if not hwnd:
            return False
        saved = window_state.load(self.directory)
        if saved:
            rect = window_state.clamp_rect(saved, self.backend.monitors())
            self.backend.place(hwnd, rect["x"], rect["y"], rect["width"], rect["height"], bool(saved.get("maximized")))
        self._pending = self._saved = self.backend.get_rect(hwnd)
        return True

    def _save(self, reading):
        try:
            window_state.save(self.directory, {"x": reading[0], "y": reading[1], "width": reading[2], "height": reading[3]},
                              maximized=reading[4])
            self._saved = reading
        except (OSError, ValueError):
            pass   # never disturb the app over a failed save

    def poll_once(self):
        """One look at the window. Returns False while there is no window."""
        hwnd = self.backend.find_window(self.title)
        if not hwnd:
            self._seen = False
            return False
        if not self._seen:
            self._seen = True
            self.restore_once(hwnd)
            return True
        reading = self.backend.get_rect(hwnd)
        if reading is None:   # minimized: keep the last good placement
            return True
        if reading == self._pending and reading != self._saved:   # unchanged for a whole poll: not mid-drag
            self._save(reading)
        self._pending = reading
        return True

    def run(self):
        while not self.stop_event.is_set():
            try:
                found = self.poll_once()
            except Exception:
                found = False   # a Win32 hiccup must never kill the tracker
            self._sleep(self.interval if found else 0.25)

    def stop(self):
        """Stop polling; save the last reading if it had not been written yet."""
        self.stop_event.set()
        if self._pending is not None and self._pending != self._saved:
            self._save(self._pending)

    def start(self):
        if self.backend is None:
            self.backend = Win32Backend()
        thread = threading.Thread(target=self.run, name="window-tracker", daemon=True)
        thread.start()
        return thread
