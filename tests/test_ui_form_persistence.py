"""Regression: typed-but-unsaved UniFi / Blue Iris / ONVIF form values must survive background state refreshes.

Bug (v2.0.0-alpha.3, macOS): renderUnifi() only protected the focused input, so as soon as focus moved from the
Console Address to the next field the next state heartbeat (SSE 'state' event -> applyState) reset it to the saved
(empty) value. The fix is a dirty flag, like Blue Iris / ONVIF credentials already had.

Part 1 is a static check of ui/app.js (always runs). Part 2 drives the real UI in headless Chrome against a live
ui_server with a fresh empty config dir; it is skipped when playwright or Chrome is not installed.
"""
import json, os, re, shutil, sys, tempfile, threading, time
tmp = tempfile.mkdtemp(); os.environ["HOME"] = tmp
D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [D]
import ui_server, camera, netutil, app_core, unifi
from http.server import ThreadingHTTPServer

results = []
def ok(cond, msg):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + msg)

# ---- Part 1: static ----
js = open(os.path.join(D, "ui", "app.js"), encoding="utf-8").read()
m = re.search(r"function renderUnifi\(force\) \{(.*?)\n  \}\n", js, re.S)
body = m.group(1) if m else ""
ok(m is not None, "renderUnifi found")
ok("unifiDirty" in body and "document.activeElement" not in body, "renderUnifi guards typed values with a dirty flag, not focus")
ok(re.search(r"\['#unifiHost', '#unifiUser'\]\.forEach", js) is not None and "unifiDirty = true" in js, "UniFi inputs mark the form dirty")
ok(js.count("unifiDirty = false") >= 3, "dirty flag cleared on render-after-save, save and test")

# ---- Part 2: headless Chrome ----
try:
    from playwright.sync_api import sync_playwright
except Exception:
    sync_playwright = None
chrome = os.environ.get("CHROME_BIN") or next((p for p in (shutil.which("google-chrome"), shutil.which("chromium"), shutil.which("chromium-browser"),
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome") if p and os.path.exists(p)), None)
if sync_playwright is None or not chrome:
    print("SKIP browser checks (playwright or Chrome not available)")
else:
    class FakeRuntime:
        def __init__(self, spec, log): self.spec = spec; self.state = "stopped"
    camera.CameraRuntime = FakeRuntime
    netutil.primary_interface = lambda: ("en0", "192.168.1.10")
    saved = {}
    unifi.save_secret = lambda account, secret: (saved.__setitem__(account, secret) or (True, ""))
    unifi.load_secret = lambda account: saved.get(account, "")
    unifi.check = lambda host, user, pw, key: "Connected to UniFi Protect (test)"
    ui_server.STATE_HEARTBEAT = 0.5     # many background state events during the test

    ctl = ui_server.Controller()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), ui_server.Handler)
    httpd.daemon_threads = True
    H = ui_server.Handler; H.controller, H.token, H.httpd = ctl, "tok123", httpd
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    stop = threading.Event()
    threading.Thread(target=ctl.state_pump, args=(stop,), daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}/?token=tok123"
    wait = float(os.environ.get("B2O_TEST_WAIT", "9"))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=chrome, headless=True, args=["--no-sandbox"])
        page = browser.new_page()
        errors = []
        page.on("console", lambda msg: msg.type == "error" and errors.append(msg.text + " " + str(msg.location.get("url", ""))))
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(url); page.wait_for_selector("#unifiHost", state="attached"); time.sleep(1)
        page.evaluate("() => { const b = document.querySelector('[data-view=nvrs]'); if (b) b.click(); }")
        page.click("[data-nvr-tab=unifi]")
        page.click("#unifiHost"); page.keyboard.type("192.168.1.20")
        page.click("#unifiUser"); page.keyboard.type("admin")
        page.click("#unifiPassword"); page.keyboard.type("S3cret-pass!")
        time.sleep(1.2)   # moving between fields: the next state event used to blank the address here
        ok(page.input_value("#unifiHost") == "192.168.1.20", "console address survives moving focus to the next field")
        # Blue Iris form too
        page.click("[data-nvr-tab=blueiris]")
        page.click("#biHost"); page.keyboard.type("192.168.1.60:81")
        page.click("#biUser"); page.keyboard.type("biuser")
        page.click("#biPassword"); page.keyboard.type("bipass")
        page.click("[data-nvr-tab=unifi]")
        time.sleep(wait)   # many background state events (heartbeat is 0.5s here)
        ok(page.input_value("#unifiHost") == "192.168.1.20", "console address intact after background refreshes")
        ok(page.input_value("#unifiUser") == "admin", "username intact after background refreshes")
        ok(page.input_value("#unifiPassword") == "S3cret-pass!", "password intact after background refreshes")
        page.click("[data-nvr-tab=blueiris]")
        ok((page.input_value("#biHost"), page.input_value("#biUser"), page.input_value("#biPassword")) == ("192.168.1.60:81", "biuser", "bipass"),
           "Blue Iris fields intact after background refreshes")
        page.click("[data-nvr-tab=unifi]")
        page.click("#unifiSave"); time.sleep(1)
        cfg = json.load(open(app_core.config_path()))
        ok(cfg.get("unifi_host") == "192.168.1.20" and cfg.get("unifi_username") == "admin", "Save persists host + username to config")
        ok(saved.get(unifi.PASSWORD_ACCOUNT) == "S3cret-pass!" and cfg.get("unifi_password_saved") is True, "Save stores the password secret")
        ok(page.input_value("#unifiPassword") == "" and page.input_value("#unifiHost") == "192.168.1.20", "after Save: secret cleared, address kept")
        time.sleep(1.5)
        ok(page.input_value("#unifiHost") == "192.168.1.20", "address still shown after save + refresh")
        page.reload(); page.wait_for_selector("#unifiHost", state="attached"); time.sleep(1)
        page.evaluate("() => { const b = document.querySelector('[data-view=nvrs]'); if (b) b.click(); }")
        page.click("[data-nvr-tab=unifi]")
        ok(page.input_value("#unifiHost") == "192.168.1.20" and page.input_value("#unifiUser") == "admin", "values persist across a page reload")
        # edit then Test Connection (saves the typed values)
        page.fill("#unifiHost", "192.168.1.21"); page.click("#unifiUser"); time.sleep(1.2)
        ok(page.input_value("#unifiHost") == "192.168.1.21", "edited address survives refresh after focus moves")
        page.click("#unifiCheck"); time.sleep(1.5)
        ok(json.load(open(app_core.config_path())).get("unifi_host") == "192.168.1.21", "Test Connection saves the typed address")
        ok(page.input_value("#unifiHost") == "192.168.1.21", "address kept after Test Connection")
        errors = [e for e in errors if "favicon.ico" not in e]   # browsers always probe /favicon.ico; the app has none
        ok(not errors, "no JS console errors" + (": " + "; ".join(errors) if errors else ""))
        browser.close()
    stop.set(); httpd.shutdown()

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
