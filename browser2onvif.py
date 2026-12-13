#!/usr/bin/python3
"""Browser2ONVIF: turn webpages into ONVIF cameras for UniFi Protect."""

import atexit
import ctypes
import json
import os
import queue
import threading
import tkinter as tk
import uuid
from tkinter import messagebox, ttk

import camera
import discovery
import netutil
import unifi
import window_state

CONFIG_NAME = "cameras.json"


class App:
    def __init__(self, root):
        self.root = root
        self.root.title("Browser2ONVIF")
        self.root.geometry("900x700")
        self.root.minsize(760, 560)
        self._restore_window()
        self.events = queue.Queue()
        self.discovery = discovery.Discovery(self.log)
        self.runtimes = {}
        # Chrome left behind by a crashed run would hold the profiles and break launches.
        camera.kill_orphan_profile_chrome(self.log)
        self.config = _load_config()
        self._build()
        self._refresh()
        self.root.after(200, self._drain)
        self.root.protocol("WM_DELETE_WINDOW", self._close)
        if self.config.get("start_on_open", True) and self.config.get("cameras"):
            self.root.after(600, self.start_all)

    def _build(self):
        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill="both", expand=True)
        ttk.Label(
            outer,
            text="Each webpage becomes a camera UniFi Protect can discover on this network.",
        ).pack(anchor="w")

        columns = ("name", "url", "mode", "address", "state")
        self.tree = ttk.Treeview(outer, columns=columns, show="headings", height=8)
        self.tree.heading("name", text="Name")
        self.tree.heading("url", text="Webpage")
        self.tree.heading("mode", text="Window")
        self.tree.heading("address", text="Address")
        self.tree.heading("state", text="State")
        self.tree.column("name", width=120, stretch=False)
        self.tree.column("url", width=280)
        self.tree.column("mode", width=140, stretch=False)
        self.tree.column("address", width=180, stretch=False)
        self.tree.column("state", width=80, stretch=False)
        self.tree.pack(fill="both", expand=True, pady=(8, 4))
        self.tree.bind("<<TreeviewSelect>>", lambda _event: self._show_urls())

        address_row = ttk.Frame(outer)
        address_row.pack(fill="x", pady=(0, 8))
        self.url_text = tk.StringVar(value="Select a camera and start it to see its ONVIF and RTSP addresses.")
        ttk.Label(address_row, textvariable=self.url_text).pack(side="left", fill="x", expand=True)
        ttk.Button(address_row, text="Copy addresses", command=self._copy_urls).pack(side="right")

        buttons = ttk.Frame(outer)
        buttons.pack(fill="x")
        for label, command in (
            ("Add", self.add_camera),
            ("Edit", self.edit_camera),
            ("Remove", self.remove_camera),
            ("Start", self.start_selected),
            ("Stop", self.stop_selected),
            ("Start all", self.start_all),
            ("Stop all", self.stop_all),
        ):
            ttk.Button(buttons, text=label, command=command).pack(side="left", padx=(0, 6))

        options = ttk.Frame(outer)
        options.pack(fill="x", pady=(8, 0))
        self.open_at_login = tk.BooleanVar(value=bool(self.config.get("open_at_login")))
        self.start_on_open = tk.BooleanVar(value=bool(self.config.get("start_on_open", True)))
        ttk.Checkbutton(
            options, text="Open at login", variable=self.open_at_login, command=self._login_item
        ).pack(side="left")
        ttk.Checkbutton(
            options,
            text="Start cameras when the app opens",
            variable=self.start_on_open,
            command=self._save_flags,
        ).pack(side="left", padx=(16, 0))

        console = ttk.LabelFrame(outer, text="UniFi console", padding=8)
        console.pack(fill="x", pady=(8, 0))
        self.unifi_host = tk.StringVar(value=self.config.get("unifi_host", ""))
        self.unifi_user = tk.StringVar(value=self.config.get("unifi_username", ""))
        ttk.Label(console, text="Address").grid(row=0, column=0, sticky="w")
        ttk.Entry(console, textvariable=self.unifi_host, width=28).grid(row=0, column=1, sticky="we", padx=(6, 12))
        ttk.Label(console, text="Local user").grid(row=0, column=2, sticky="w")
        ttk.Entry(console, textvariable=self.unifi_user, width=22).grid(row=0, column=3, sticky="we", padx=(6, 0))
        ttk.Label(console, text="Password").grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.unifi_password = ttk.Entry(console, width=28, show="*")
        self.unifi_password.grid(row=1, column=1, sticky="we", padx=(6, 12), pady=(6, 0))
        ttk.Label(console, text="API key").grid(row=1, column=2, sticky="w", pady=(6, 0))
        self.unifi_key = ttk.Entry(console, width=22, show="*")
        self.unifi_key.grid(row=1, column=3, sticky="we", padx=(6, 0), pady=(6, 0))
        actions = ttk.Frame(console)
        actions.grid(row=2, column=0, columnspan=4, sticky="w", pady=(8, 0))
        ttk.Button(actions, text="Save console login", command=self._save_unifi).pack(side="left")
        ttk.Button(actions, text="Check Protect", command=self._check_unifi).pack(side="left", padx=(8, 0))
        saved = []
        if self.config.get("unifi_password_saved"):
            saved.append("password")
        if self.config.get("unifi_api_key_saved"):
            saved.append("API key")
        saved_text = "Saved in Keychain: " + " and ".join(saved) + "." if saved else "Nothing saved yet."
        ttk.Label(actions, text="  " + saved_text + " Leave a box blank to keep what is saved.").pack(side="left")
        ttk.Label(
            console,
            text="Use a local admin, and an API key created on this console under Settings → Control Plane → Integrations.",
        ).grid(row=3, column=0, columnspan=4, sticky="w", pady=(8, 0))
        console.columnconfigure(1, weight=1)
        console.columnconfigure(3, weight=1)

        ttk.Label(
            outer,
            text="Protect discovers cameras on its own. A dedicated address asks for your Mac password once.",
        ).pack(anchor="w", pady=(8, 0))
        ttk.Label(
            outer,
            text="Screen Recording is not required. Headless is best-effort for live map and dashboard pages.",
        ).pack(anchor="w", pady=(0, 4))

        self.log_box = tk.Listbox(outer, height=8)
        self.log_box.pack(fill="both", expand=True)

    def log(self, text):
        self.events.put(("log", text))
        path = os.path.expanduser("~/Library/Logs/Browser2ONVIF")
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, "browser2onvif.log"), "a", encoding="utf-8") as handle:
            handle.write(text + "\n")

    def _drain(self):
        while True:
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self.log_box.insert("end", payload)
                self.log_box.see("end")
                if self.log_box.size() > 200:
                    self.log_box.delete(0)
        self._refresh()
        self.root.after(400, self._drain)

    def _refresh(self):
        selected = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        for spec in self.config.get("cameras", []):
            runtime = self.runtimes.get(spec["id"])
            state = runtime.state if runtime else "stopped"
            address = runtime.detail if runtime else ""
            mode = _mode_text(spec)
            self.tree.insert("", "end", iid=spec["id"], values=(spec["name"], spec["url"], mode, address, state))
        if selected and self.tree.exists(selected[0]):
            self.tree.selection_set(selected[0])
        self._show_urls()

    def add_camera(self):
        spec = self._dialog()
        if not spec:
            return
        self.config.setdefault("cameras", []).append(spec)
        _save_config(self.config)
        self._refresh()

    def edit_camera(self):
        spec = self._selected()
        if not spec:
            return
        runtime = self.runtimes.get(spec["id"])
        if runtime and runtime.state in ("starting", "running"):
            messagebox.showinfo("Browser2ONVIF", "Stop this camera before editing it.")
            return
        updated = self._dialog(spec)
        if not updated:
            return
        updated["id"] = spec["id"]
        cameras = self.config["cameras"]
        for index, item in enumerate(cameras):
            if item["id"] == spec["id"]:
                cameras[index] = updated
        _save_config(self.config)
        self._refresh()

    def remove_camera(self):
        spec = self._selected()
        if not spec:
            return
        if not messagebox.askyesno("Browser2ONVIF", f"Remove {spec['name']}?"):
            return
        self._stop_spec(spec)
        self.config["cameras"] = [item for item in self.config["cameras"] if item["id"] != spec["id"]]
        _save_config(self.config)
        self._refresh()

    def start_selected(self):
        spec = self._selected()
        if spec:
            self._start_many([spec])

    def stop_selected(self):
        spec = self._selected()
        if spec:
            self._stop_spec(spec)

    def start_all(self):
        self._start_many(list(self.config.get("cameras", [])))

    def stop_all(self):
        self._stop_many(list(self.config.get("cameras", [])))

    def _start_many(self, specs):
        pending = []
        for spec in specs:
            runtime = self.runtimes.get(spec["id"])
            if runtime and runtime.state in ("starting", "running"):
                continue
            pending.append(spec)
        if not pending:
            return
        iface, primary = netutil.primary_interface()
        assignments = {}
        wanted = [spec for spec in pending if spec.get("dedicated_ip", True)]
        if wanted and primary:
            ids = {spec["id"] for spec in wanted}
            reserved = {spec.get("assigned_ip") for spec in self.config.get("cameras", [])
                        if spec.get("id") not in ids and spec.get("assigned_ip")}
            reserved |= {rt.advertised_ip for cid, rt in self.runtimes.items()
                         if cid not in ids and rt.owns_alias and rt.state in ("starting", "running") and rt.advertised_ip}
            self.root.update_idletasks()
            assignments = netutil.allocate_dedicated(iface, primary, wanted, reserved, self.log)
            if len(assignments) < len(wanted):
                self.log("Not enough reachable addresses. The rest share this Mac's address.")
            changed = False
            for item in self.config.get("cameras", []):
                ip = assignments.get(item.get("id"))
                if ip and item.get("assigned_ip") != ip:
                    item["assigned_ip"] = ip
                    changed = True
            if changed:
                _save_config(self.config)
        order = {item["id"]: index for index, item in enumerate(self.config.get("cameras", []))}
        for spec in pending:
            ip = assignments.get(spec["id"], primary)
            owns = spec["id"] in assignments
            index = order.get(spec["id"], 0)
            runtime = camera.CameraRuntime(spec, self.log)
            runtime.onvif_port = 8100 + index
            runtime.rtsp_port = 8600 + index
            runtime.cdp_port = 9300 + index
            self.runtimes[spec["id"]] = runtime
            runtime.start(self.discovery, ip, owns, iface)

    def _stop_spec(self, spec):
        self._stop_many([spec])

    def _stop_many(self, specs):
        aliases = {}
        stopped = []
        for spec in specs:
            runtime = self.runtimes.get(spec["id"])
            if not runtime:
                continue
            if runtime.owns_alias and runtime.alias_iface and runtime.advertised_ip:
                aliases.setdefault(runtime.alias_iface, []).append(runtime.advertised_ip)
            runtime.stop(self.discovery, release_alias=False)
            stopped.append(spec["name"])
        for iface, addresses in aliases.items():
            ok, message = netutil.remove_aliases(iface, addresses)
            if ok:
                self.log(f"Removed dedicated addresses: {', '.join(addresses)}")
            else:
                self.log(f"Could not remove dedicated addresses ({message}).")
        for name in stopped:
            self.log(f"{name} stopped.")

    def _show_urls(self):
        selection = self.tree.selection()
        runtime = self.runtimes.get(selection[0]) if selection else None
        if runtime and runtime.device_xaddr:
            self.url_text.set(f"ONVIF  {runtime.device_xaddr}     RTSP  {runtime.rtsp_url}")
        else:
            self.url_text.set("Select a camera and start it to see its ONVIF and RTSP addresses.")

    def _copy_urls(self):
        selection = self.tree.selection()
        runtime = self.runtimes.get(selection[0]) if selection else None
        if not runtime or not runtime.device_xaddr:
            messagebox.showinfo("Browser2ONVIF", "Start the camera first. Protect discovers it on its own.")
            return
        text = runtime.device_xaddr + "\n" + runtime.rtsp_url
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.log("Copied the ONVIF and RTSP addresses.")

    def _selected(self):
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo("Browser2ONVIF", "Select a camera first.")
            return None
        for spec in self.config.get("cameras", []):
            if spec["id"] == selection[0]:
                return spec
        return None

    def _dialog(self, existing=None):
        dialog = tk.Toplevel(self.root)
        dialog.withdraw()
        dialog.title("Camera")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Name").grid(row=0, column=0, sticky="w")
        name = ttk.Entry(frame, width=42)
        name.grid(row=0, column=1, pady=4)
        ttk.Label(frame, text="Webpage").grid(row=1, column=0, sticky="w")
        url = ttk.Entry(frame, width=42)
        url.grid(row=1, column=1, pady=4)
        headless = tk.BooleanVar(value=False)
        view_only = tk.BooleanVar(value=False)
        dedicated = tk.BooleanVar(value=True)
        ttk.Checkbutton(frame, text="Headless (no window)", variable=headless).grid(
            row=2, column=1, sticky="w"
        )
        ttk.Checkbutton(frame, text="View only (block clicks in the window)", variable=view_only).grid(
            row=3, column=1, sticky="w"
        )
        ttk.Checkbutton(frame, text="Try a dedicated IP address", variable=dedicated).grid(
            row=4, column=1, sticky="w", pady=(0, 8)
        )
        if existing:
            name.insert(0, existing["name"])
            url.insert(0, existing["url"])
            headless.set(bool(existing.get("headless")))
            view_only.set(bool(existing.get("view_only")))
            dedicated.set(bool(existing.get("dedicated_ip", True)))
        result = {}

        def save():
            cleaned_name = name.get().strip()
            cleaned_url = url.get().strip()
            if not cleaned_name or not cleaned_url:
                messagebox.showerror("Browser2ONVIF", "Name and webpage are both required.", parent=dialog)
                return
            if "://" not in cleaned_url:
                cleaned_url = "https://" + cleaned_url
            result["spec"] = {
                "id": str(uuid.uuid4()),
                "name": cleaned_name,
                "url": cleaned_url,
                "headless": bool(headless.get()),
                "view_only": bool(view_only.get()),
                "dedicated_ip": bool(dedicated.get()),
            }
            dialog.destroy()

        buttons = ttk.Frame(frame)
        buttons.grid(row=5, column=1, sticky="e")
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="left", padx=(0, 6))
        ttk.Button(buttons, text="Save", command=save).pack(side="left")
        name.focus_set()
        _show_window(dialog)
        dialog.grab_set()
        self.root.wait_window(dialog)
        return result.get("spec")

    def _save_flags(self):
        self.config["start_on_open"] = bool(self.start_on_open.get())
        self.config["open_at_login"] = bool(self.open_at_login.get())
        _save_config(self.config)

    def _save_unifi(self):
        self.config["unifi_host"] = self.unifi_host.get().strip()
        self.config["unifi_username"] = self.unifi_user.get().strip()
        password = self.unifi_password.get()
        api_key = self.unifi_key.get()
        if password:
            ok, message = unifi.save_secret(unifi.PASSWORD_ACCOUNT, password)
            if not ok:
                self.log(f"Could not save the UniFi password. {message}")
                return False
            self.config["unifi_password_saved"] = True
            self.unifi_password.delete(0, "end")
        if api_key:
            ok, message = unifi.save_secret(unifi.API_KEY_ACCOUNT, api_key)
            if not ok:
                self.log(f"Could not save the UniFi API key. {message}")
                return False
            self.config["unifi_api_key_saved"] = True
            self.unifi_key.delete(0, "end")
        _save_config(self.config)
        self.log("Saved the UniFi console address. The password and API key stay in Keychain.")
        return True

    def _check_unifi(self):
        if not self._save_unifi():
            return
        host = self.config.get("unifi_host", "")
        username = self.config.get("unifi_username", "")

        def work():
            password = unifi.load_secret(unifi.PASSWORD_ACCOUNT) if self.config.get("unifi_password_saved") else ""
            api_key = unifi.load_secret(unifi.API_KEY_ACCOUNT) if self.config.get("unifi_api_key_saved") else ""
            self.log(unifi.check(host, username, password, api_key))

        threading.Thread(target=work, name="unifi-check", daemon=True).start()

    def _login_item(self):
        self._save_flags()
        path = os.path.expanduser("~/Library/LaunchAgents/com.browser2onvif.app.plist")
        if not self.open_at_login.get():
            _bootout(path)
            if os.path.exists(path):
                os.remove(path)
            self.log("Removed the login item.")
            return
        app_path = os.path.expanduser("~/Applications/Browser2ONVIF.app")
        if os.path.isdir(app_path):
            program = ["/usr/bin/open", "-a", app_path]
        else:
            program = ["/usr/bin/python3", os.path.abspath(__file__)]
        plist = _plist(program)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(plist)
        if _bootstrap(path):
            self.log("This app will open at login.")
        else:
            self.log(f"Saved the login item at {path}. Load it from System Settings if it does not start.")

    # ---- remembered window placement (shared window_state.json, "tk" section; same clamping as the other shells) ----
    def _restore_window(self):
        self._win_normal, self._win_timer = None, None
        try:
            saved = window_state.load(os.path.dirname(_config_path()), key="tk")
            if saved:
                monitors = [(self.root.winfo_vrootx(), self.root.winfo_vrooty(),
                             self.root.winfo_vrootx() + self.root.winfo_vrootwidth(),
                             self.root.winfo_vrooty() + self.root.winfo_vrootheight())]
                rect = window_state.clamp_rect(saved, monitors, min_size=(760, 560), default_size=(900, 700))
                self.root.geometry("%dx%d%+d%+d" % (rect["width"], rect["height"], rect["x"], rect["y"]))
                self._win_normal = rect
                if saved.get("maximized"):
                    self.root.after(100, lambda: self._try_zoom())
        except Exception:
            pass   # window memory is a convenience; never block startup
        self.root.bind("<Configure>", self._on_configure, add="+")

    def _try_zoom(self):
        try:
            self.root.state("zoomed")
        except tk.TclError:
            pass

    def _on_configure(self, event):
        if event.widget is not self.root:
            return
        if self._win_timer:
            self.root.after_cancel(self._win_timer)
        self._win_timer = self.root.after(500, self._save_window)   # debounced: dragging fires continuously

    def _save_window(self):
        self._win_timer = None
        try:
            zoomed = self.root.state() == "zoomed"
            if not zoomed:
                self._win_normal = {"x": self.root.winfo_x(), "y": self.root.winfo_y(),
                                    "width": self.root.winfo_width(), "height": self.root.winfo_height()}
            if self._win_normal:
                window_state.save(os.path.dirname(_config_path()), self._win_normal, maximized=zoomed, key="tk")
        except Exception:
            pass

    def _close(self):
        self._save_window()
        self._stop_many(list(self.config.get("cameras", [])))
        self.discovery.stop()
        self.root.destroy()


def _mode_text(spec):
    parts = ["Headless" if spec.get("headless") else "Window"]
    parts.append("view only" if spec.get("view_only") else "interactive")
    return ", ".join(parts)


def _config_path():
    folder = os.path.expanduser("~/Library/Application Support/Browser2ONVIF")
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, CONFIG_NAME)


def _load_config():
    path = _config_path()
    if not os.path.exists(path):
        return {"cameras": [], "start_on_open": True, "open_at_login": False}
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {"cameras": [], "start_on_open": True, "open_at_login": False}
    data.setdefault("cameras", [])
    return data


def _save_config(config):
    path = _config_path()
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(config, handle, indent=2)
    os.chmod(path, 0o600)


def _plist(program):
    args = "\n".join(f"    <string>{item}</string>" for item in program)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.browser2onvif.app</string>
  <key>ProgramArguments</key>
  <array>
{args}
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>LimitLoadToSessionType</key>
  <string>Aqua</string>
</dict>
</plist>
"""


def _bootstrap(path):
    import subprocess

    uid = str(os.getuid())
    subprocess.run(["launchctl", "bootout", f"gui/{uid}", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    result = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", path])
    return result.returncode == 0


def _bootout(path):
    import subprocess

    uid = str(os.getuid())
    subprocess.run(["launchctl", "bootout", f"gui/{uid}", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _content_view(title):
    # winfo_id is not an NSView on Tk 9. Find the AppKit window by its title.
    objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
    objc.sel_registerName.restype = ctypes.c_void_p
    objc.sel_registerName.argtypes = [ctypes.c_char_p]
    objc.objc_getClass.restype = ctypes.c_void_p
    objc.objc_getClass.argtypes = [ctypes.c_char_p]
    send = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
    send_idx = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong)(
        ("objc_msgSend", objc)
    )
    send_len = ctypes.CFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
    text_of = ctypes.CFUNCTYPE(ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))

    def sel(name):
        return objc.sel_registerName(name)

    app = send(objc.objc_getClass(b"NSApplication"), sel(b"sharedApplication"))
    if not app:
        return None, None
    windows = send(app, sel(b"windows"))
    count = send_len(windows, sel(b"count")) if windows else 0
    for index in range(count):
        window = send_idx(windows, sel(b"objectAtIndex:"), index)
        raw = text_of(send(window, sel(b"title")), sel(b"UTF8String"))
        if raw and raw.decode() == title:
            return window, send(window, sel(b"contentView"))
    return None, None


def _force_layer(window):
    # Tk 9.1 snapshots an empty bitmap the first time a window appears.
    # displayIfNeeded while it is still hidden fills that bitmap.
    try:
        _window, view = _content_view(window.title())
    except Exception:
        return
    if not view:
        return
    objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
    objc.sel_registerName.restype = ctypes.c_void_p
    objc.sel_registerName.argtypes = [ctypes.c_char_p]
    send = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
    send_bool = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool)(
        ("objc_msgSend", objc)
    )
    send_bool(view, objc.sel_registerName(b"setNeedsDisplay:"), True)
    send(view, objc.sel_registerName(b"displayIfNeeded"))


def _nudge(window, restore=None):
    # Tk 9.1 on macOS 26 keeps the first frame blank until the window size
    # changes. Grow it, let AppKit draw, then put the old size back. Doing
    # both in one turn gets coalesced and the window stays grey.
    try:
        window.update_idletasks()
    except tk.TclError:
        return
    if restore is None:
        width = window.winfo_width()
        height = window.winfo_height()
        if width < 2 or height < 2:
            return
        window.geometry(f"{width}x{height + 8}")
        _force_layer(window)
        window.after(100, lambda: _nudge(window, (width, height)))
        return
    width, height = restore
    window.geometry(f"{width}x{height}")
    _force_layer(window)


def _show_window(window):
    window.update_idletasks()
    _force_layer(window)
    window.deiconify()
    window.lift()
    window.after(150, lambda: _nudge(window))
    window.after(500, lambda: _nudge(window))


def main():
    atexit.register(camera.kill_orphan_profile_chrome)
    root = tk.Tk()
    root.withdraw()
    App(root)
    _show_window(root)
    root.attributes("-topmost", True)
    root.after(800, lambda: root.attributes("-topmost", False))
    root.mainloop()


if __name__ == "__main__":
    main()
