"""Page actions for webpage cameras (opt-in): a short ordered list of simple steps that run after every page load and
auto-refresh, over the camera's existing DevTools connection: click, scroll, wait, press a key, hide an element,
inject CSS. Think "dismiss the cookie banner, scroll to the map, hide the ad".

Saved per camera as spec["actions"] (only when the user saved some). There is no arbitrary JavaScript: every script
below is built here from validated fields, with each value embedded through json.dumps.

Safety, by construction:
* at most MAX_STEPS steps; every step has a timeout (click / scroll wait at most timeout_ms for their element, a wait
  step is its own timeout) and the whole run is capped at MAX_RUN_SECONDS;
* a step that fails or times out is logged and skipped, the run goes on;
* the run is a state machine advanced a little at a time (ActionRun.advance does at most one bounded DevTools
  round trip), so the capture loop keeps delivering frames while a run is in progress and nothing can wait forever.
ActionRun takes its clock and its DevTools call as arguments: tests use a fake clock and a fake DevTools.
"""
import json
import threading
import time

MAX_STEPS = 20
TYPES = ("click", "scroll", "wait", "key", "hide", "css")
MIN_WAIT_MS, MAX_WAIT_MS = 100, 30000
MIN_TIMEOUT_MS, MAX_TIMEOUT_MS, DEFAULT_TIMEOUT_MS = 500, 20000, 5000
MAX_SELECTOR, MAX_CSS, MAX_SCROLL = 200, 4000, 100000
MAX_RUN_SECONDS = 90.0        # the whole list, however the steps go
LOAD_WAIT_SECONDS = 15.0      # waiting for the page to finish loading before the steps run anyway
READY_HOLDOFF = 1.0           # after a reload was requested the old document still reads "complete" for a moment
RETRY_EVERY = 0.5             # how often a click / scroll looks again for an element that is not there yet
RERUN_GAP = 5.0               # a page that reloads itself does not restart the steps more often than this
SETTLE = 3.0                  # page loads this soon after a run (caused by its own clicks) are not a new page

KEYS = {   # name -> (key, code, windowsVirtualKeyCode, text)
    "Enter": ("Enter", "Enter", 13, "\r"), "Escape": ("Escape", "Escape", 27, ""), "Tab": ("Tab", "Tab", 9, ""),
    "Space": (" ", "Space", 32, " "), "Backspace": ("Backspace", "Backspace", 8, ""),
    "ArrowUp": ("ArrowUp", "ArrowUp", 38, ""), "ArrowDown": ("ArrowDown", "ArrowDown", 40, ""),
    "ArrowLeft": ("ArrowLeft", "ArrowLeft", 37, ""), "ArrowRight": ("ArrowRight", "ArrowRight", 39, ""),
    "PageUp": ("PageUp", "PageUp", 33, ""), "PageDown": ("PageDown", "PageDown", 34, ""),
    "Home": ("Home", "Home", 36, ""), "End": ("End", "End", 35, ""),
}
_CHARS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
FIELDS = {"click": ("selector", "timeout_ms"), "scroll": ("selector", "x", "y", "timeout_ms"), "wait": ("ms",),
          "key": ("key",), "hide": ("selector",), "css": ("css",)}
LABELS = {"click": "click", "scroll": "scroll", "wait": "wait", "key": "press key", "hide": "hide", "css": "CSS"}


# ---------------------------------------------------------------- validation

def _int(value, low, high, what, number):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"Step {number}: {what} must be a whole number.")
    try:
        number_value = float(value)
    except ValueError:
        raise ValueError(f"Step {number}: {what} must be a whole number.") from None
    if number_value != int(number_value):
        raise ValueError(f"Step {number}: {what} must be a whole number.")
    if not low <= number_value <= high:
        raise ValueError(f"Step {number}: {what} must be between {low} and {high}.")
    return int(number_value)


def _selector(value, number):
    text = str(value or "").strip() if isinstance(value, str) else ""
    if not text:
        raise ValueError(f"Step {number}: enter a CSS selector.")
    if len(text) > MAX_SELECTOR:
        raise ValueError(f"Step {number}: the CSS selector can be at most {MAX_SELECTOR} characters.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text) or any(ch in text for ch in "{}<"):
        raise ValueError(f"Step {number}: the CSS selector cannot contain line breaks, braces or <.")
    return text


def clean_actions(value):
    """The validated list of steps, or None when there are none. Raises ValueError ("Step 3: ...") otherwise."""
    if value in (None, False, [], ()):
        return None
    if not isinstance(value, (list, tuple)):
        raise ValueError("Page actions must be a list of steps.")
    if len(value) > MAX_STEPS:
        raise ValueError(f"At most {MAX_STEPS} page-action steps.")
    steps = []
    for index, raw in enumerate(value, 1):
        if not isinstance(raw, dict):
            raise ValueError(f"Step {index}: not a valid step.")
        kind = raw.get("type")
        if kind not in TYPES:
            raise ValueError(f"Step {index}: unknown step type.")
        step = {"type": kind}
        if kind in ("click", "hide"):
            step["selector"] = _selector(raw.get("selector"), index)
        elif kind == "scroll":
            if raw.get("selector") not in (None, ""):
                step["selector"] = _selector(raw.get("selector"), index)
            elif raw.get("x") in (None, "") and raw.get("y") in (None, ""):
                raise ValueError(f"Step {index}: scroll needs a CSS selector or x and y.")
            else:
                step["x"] = _int(raw.get("x", 0) if raw.get("x") not in (None, "") else 0, 0, MAX_SCROLL, "x", index)
                step["y"] = _int(raw.get("y", 0) if raw.get("y") not in (None, "") else 0, 0, MAX_SCROLL, "y", index)
        elif kind == "wait":
            step["ms"] = _int(raw.get("ms"), MIN_WAIT_MS, MAX_WAIT_MS, "wait (ms)", index)
        elif kind == "key":
            key = raw.get("key")
            if not isinstance(key, str) or not (key in KEYS or (len(key) == 1 and key in _CHARS)):
                raise ValueError(f"Step {index}: unknown key (use Enter, Escape, Tab, Space, arrows, PageUp/PageDown, Home, End, Backspace, or one letter or digit).")
            step["key"] = key
        elif kind == "css":
            css = raw.get("css")
            if not isinstance(css, str) or not css.strip():
                raise ValueError(f"Step {index}: enter some CSS.")
            if len(css) > MAX_CSS:
                raise ValueError(f"Step {index}: the CSS can be at most {MAX_CSS} characters.")
            if any((ord(ch) < 32 and ch not in "\n\r\t") or ord(ch) == 127 for ch in css):
                raise ValueError(f"Step {index}: the CSS contains control characters.")
            step["css"] = css
        if kind in ("click", "scroll") and "selector" in step and raw.get("timeout_ms") not in (None, ""):
            step["timeout_ms"] = _int(raw.get("timeout_ms"), MIN_TIMEOUT_MS, MAX_TIMEOUT_MS, "timeout (ms)", index)
        steps.append(step)
    return steps


def safe_actions(value):
    """clean_actions for a hand-edited cameras.json entry: a bad list means no actions, never a crash."""
    try:
        return clean_actions(value)
    except ValueError:
        return None


def summary(value):
    """Step types only, for the diagnostics bundle: selectors and CSS can name the site."""
    if not isinstance(value, (list, tuple)):
        return []
    return [{"type": str(item.get("type"))[:12]} for item in value if isinstance(item, dict)][:MAX_STEPS]


def describe(steps):
    return ", ".join(LABELS[s["type"]] for s in steps) if steps else "off"


# ---------------------------------------------------------------- scripts (all values go through json.dumps)

def locate_expression(selector):
    """[centreX, centreY] of the first match, scrolled into view; null when missing or empty; "invalid" for a bad selector."""
    return ("(function(){try{var e=document.querySelector(" + json.dumps(selector) + ");if(!e)return null;"
            "e.scrollIntoView({block:'center',inline:'center'});var r=e.getBoundingClientRect();"
            "if(r.width<1||r.height<1)return null;return [r.left+r.width/2,r.top+r.height/2];}"
            "catch(x){return 'invalid';}})()")


def scroll_expression(step):
    if step.get("selector"):
        return ("(function(){try{var e=document.querySelector(" + json.dumps(step["selector"]) + ");if(!e)return null;"
                "e.scrollIntoView({block:'center',inline:'center'});return true;}catch(x){return 'invalid';}})()")
    return "(function(){window.scrollTo(" + str(int(step.get("x", 0))) + "," + str(int(step.get("y", 0))) + ");return true;})()"


def style_expression(index, selector=None, css=None):
    """Creates or updates <style id="b2o-action-N">: hides the selector's elements, or holds the custom CSS."""
    if selector is not None:
        body = ("document.querySelector(" + json.dumps(selector) + ");s.textContent=" + json.dumps(selector)
                + "+'{display:none !important}';")
    else:
        body = "s.textContent=" + json.dumps(css or "") + ";"
    return ("(function(){try{var id=" + json.dumps("b2o-action-%d" % int(index)) + ";var s=document.getElementById(id);"
            "if(!s){s=document.createElement('style');s.id=id;(document.head||document.documentElement).appendChild(s);}"
            + body + "return true;}catch(x){return 'invalid';}})()")


def key_events(key):
    name, code, vk, text = KEYS[key] if key in KEYS else (key, ("Key" + key.upper()) if key.isalpha() else ("Digit" + key),
                                                          ord(key.upper()), key)
    down = {"type": "keyDown", "key": name, "code": code, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk}
    if text:
        down["text"] = text
    up = {"type": "keyUp", "key": name, "code": code, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk}
    return [("Input.dispatchKeyEvent", down), ("Input.dispatchKeyEvent", up)]


def mouse_events(x, y):
    base = {"x": float(x), "y": float(y), "button": "left", "clickCount": 1}
    return [("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": float(x), "y": float(y)}),
            ("Input.dispatchMouseEvent", dict(base, type="mousePressed")),
            ("Input.dispatchMouseEvent", dict(base, type="mouseReleased"))]


def _value(reply):
    """(ok, value) from a Runtime.evaluate reply. ok False: no answer or the script threw."""
    if not isinstance(reply, dict) or "error" in reply:
        return False, None
    result = reply.get("result") or {}
    if result.get("exceptionDetails"):
        return False, None
    return True, (result.get("result") or {}).get("value")


# ---------------------------------------------------------------- the run

class ActionRun:
    """One camera's steps and where a run is. advance() does at most one bounded unit of work per call."""

    def __init__(self, steps=None, clock=time.monotonic, log=None):
        self.clock = clock
        self.log = log or (lambda message: None)
        self._lock = threading.RLock()
        self.steps = list(steps or [])
        self.state = "idle"            # idle | loading | running | done
        self.armed = False             # a run has been started at least once (page loads may re-run it)
        self.started_at = self.finished_at = None
        self.results = []              # (step number, type, "ok" | reason skipped), for tests and the camera note
        self._reset()

    def _reset(self):
        self.index = 0
        self._began = None
        self._next_try = 0.0
        self._loaded = False
        self._not_before = 0.0
        self._phase = 0
        self._point = None

    def configure(self, steps):
        """New steps (an edit on a live camera). A run in progress stops; the caller starts a new one."""
        with self._lock:
            self.steps = list(steps or [])
            self.state = "idle"
            self._reset()

    @property
    def active(self):
        return self.state in ("loading", "running")

    def start(self):
        """A page is loading (first load, reload, relaunch): run the steps once it has loaded. No steps: nothing."""
        with self._lock:
            self._reset()
            self.results = []
            if not self.steps:
                self.state = "idle"
                return
            now = self.clock()
            self.armed = True
            self.state = "loading"
            self.started_at = now
            self._not_before = now + READY_HOLDOFF

    def note_load(self):
        """Page.loadEventFired. Finishes the wait for a page that is loading; a page that loaded by itself (not
        because of this run's own clicks) starts a new run, at most every RERUN_GAP seconds."""
        with self._lock:
            if not self.steps or not self.armed:
                return
            now = self.clock()
            if self.state == "loading":
                if now >= self._not_before:
                    self._loaded = True
            elif self.state == "done" and now - (self.finished_at or 0) >= SETTLE and now - (self.started_at or 0) >= RERUN_GAP:
                self.start()
                self._loaded = True
                self._not_before = 0.0

    def _finish(self, note=""):
        self.state = "done"
        self.finished_at = self.clock()
        skipped = [r for r in self.results if r[2] != "ok"]
        if note or skipped:
            self.log("page actions: %d of %d steps ran%s." % (len(self.results) - len(skipped), len(self.steps),
                                                               ("; " + note) if note else ""))

    def _next(self, outcome):
        step = self.steps[self.index]
        self.results.append((self.index + 1, step["type"], outcome))
        if outcome != "ok":
            self.log("page actions: step %d (%s) skipped: %s." % (self.index + 1, LABELS[step["type"]], outcome))
        self.index += 1
        self._began = None
        self._phase = 0
        self._point = None

    def advance(self, call):
        """Do the next small piece. call(method, params, timeout_seconds) -> the DevTools reply dict, or None."""
        with self._lock:
            if not self.active:
                return
            try:
                self._advance(call)
            except Exception as error:   # a step must never take the camera down
                if self.state == "running" and self.index < len(self.steps):
                    self._next("error (%s)" % (str(error)[:60] or type(error).__name__))
                else:
                    self._finish("error")

    def _advance(self, call):
        now = self.clock()
        if now - self.started_at >= MAX_RUN_SECONDS:
            self._finish("time limit reached, the rest were skipped")
            return
        if self.state == "loading":
            if now - self.started_at >= LOAD_WAIT_SECONDS:
                self.log("page actions: the page is still loading; running the steps anyway.")
                self.state = "running"
            elif self._loaded:
                self.state = "running"
            elif now >= self._not_before and now >= self._next_try:
                self._next_try = now + RETRY_EVERY
                ok, value = _value(call("Runtime.evaluate", {"expression": "document.readyState", "returnByValue": True}, 1.5))
                if ok and value == "complete":
                    self.state = "running"
            return
        if self.index >= len(self.steps):
            self._finish()
            return
        step = self.steps[self.index]
        kind = step["type"]
        if self._began is None:
            self._began = now
            self._next_try = now
        if kind == "wait":
            if now - self._began >= step["ms"] / 1000.0:
                self._next("ok")
            return
        if kind in ("hide", "css"):
            expression = style_expression(self.index, selector=step.get("selector"), css=step.get("css"))
            ok, value = _value(call("Runtime.evaluate", {"expression": expression, "returnByValue": True}, 2.0))
            self._next("ok" if ok and value is True else ("the selector is not valid" if value == "invalid" else "the page did not answer"))
            return
        if kind == "key":
            events = key_events(step["key"])
            for method, params in events:
                reply = call(method, params, 1.0)
                if not isinstance(reply, dict) or "error" in reply:
                    self._next("the page did not take the key")
                    return
            self._next("ok")
            return
        if kind == "scroll" and not step.get("selector"):
            ok, value = _value(call("Runtime.evaluate", {"expression": scroll_expression(step), "returnByValue": True}, 2.0))
            self._next("ok" if ok and value is True else "the page did not answer")
            return
        # click / scroll to an element: look for it until the step's timeout
        if now < self._next_try:
            return
        timeout = step.get("timeout_ms", DEFAULT_TIMEOUT_MS) / 1000.0
        expression = locate_expression(step["selector"]) if kind == "click" else scroll_expression(step)
        ok, value = _value(call("Runtime.evaluate", {"expression": expression, "returnByValue": True}, 2.0))
        if ok and value == "invalid":
            self._next("the selector is not valid")
            return
        if ok and value:
            if kind == "scroll":
                self._next("ok")
                return
            if isinstance(value, list) and len(value) == 2:
                for method, params in mouse_events(value[0], value[1]):
                    reply = call(method, params, 1.0)
                    if not isinstance(reply, dict) or "error" in reply:
                        self._next("the page did not take the click")
                        return
                self._next("ok")
                return
        if now - self._began >= timeout:
            self._next("not found within %g s" % timeout)
            return
        self._next_try = now + RETRY_EVERY
