#!/usr/bin/env python3
"""Adopt flow on the camera cards: Checking Protect… -> Adopting… -> Verifying… Ns -> ✓ In Protect / Not confirmed yet.

Static checks on ui/app.js + ui/styles.css, plus a node unit test of the pure adoptView / adoptClickAllowed
code between the /* adopt-flow:begin */ and /* adopt-flow:end */ markers (skipped when node is missing).
"""
import json, os, re, shutil, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

results = []
def ok(cond, msg):
    results.append(bool(cond)); print(("PASS " if cond else "FAIL ") + msg, flush=True)

js = open(os.path.join(ROOT, "ui", "app.js"), encoding="utf-8").read()
css = open(os.path.join(ROOT, "ui", "styles.css"), encoding="utf-8").read()

print("== state labels and timing")
for label in ("'Checking Protect\\u2026'", "'Adopting\\u2026'", "'Verifying\\u2026 '", "'Not confirmed yet \\u00B7 Check again'",
              "Verifying ' + done + ' of ' + adoptAll.ids.length"):
    ok(label in js, "label " + label)
ok("const VERIFY_MS = 45000;" in js and "const VERIFY_POLL_MS = 3000;" in js, "45 s countdown, 3 s verify polling")
ok("loadAdoption(true)" in js and "now - adoptPollAt >= VERIFY_POLL_MS" in js, "verify polls ?refresh=1 (loadAdoption(true)) every 3 s")
ok("'/api/unifi/adoption-status' + (force ? '?refresh=1' : '')" in js, "forced polls bypass the server cache")
ok("It can take up to a minute" in js and "device list before adopting again" in js, "timeout tooltip: up to a minute, check Protect's device list")
ok("el('button', 'btn btn-adopt adopt-btn', 'Checking Protect\\u2026')" in js, "new cards start as Checking Protect…, not Adopt in Protect")

print("== flows survive re-renders; no double submits")
ok("const adoptFlows = {};" in js and "adoptView(info, adoptFlows[cam.id], Date.now(), adoptionLoaded(cam))" in js,
   "buttons render from the per-camera flow map (re-render / 30 s poll can't reset them)")
ok("if (!button || button.disabled) return;" not in js, "no early return that skipped repainting busy buttons")
ok("if (!adoptClickAllowed(flow, Date.now())) return;" in js, "adoptCamera ignores clicks while Adopting… / Verifying…")
ok("if (adoptAllPosting || adoptAll) return;" in js, "Adopt Running Cameras ignores clicks while posting / verifying")
ok("button.disabled = view.busy;" in js and "aria-busy" in js, "busy states disable the button and set aria-busy")
ok("else delete adoptFlows[cam.id];   // error" in js, "POST error re-enables Adopt")
ok("if (!adoption) adoptionFailed = true;" in js, "a failed first status call falls back instead of 'Checking' forever")

print("== styles")
for sel in (".adopt-spin {", "@keyframes adopt-spin", ".adopt-progress {", ".adopt-progress > i", ".adopt-btn.adopt-checking",
            ".adopt-btn.adopt-busy", ".adopt-btn.adopt-timeout", ".adopt-btn.adopt-flash", "@keyframes adopt-flash"):
    ok(sel in css, "css " + sel)
m = re.search(r"@media \(prefers-reduced-motion: reduce\) \{\s*\.adopt-spin \{ display: none; animation: none; \}(.*?)\n\}", css, re.S)
ok(bool(m) and ".adopt-flash" in m.group(1), "reduced motion: no spinner, no flash")
ok("var(--adopt" in css and "var(--warn-soft)" in css and "var(--border-strong)" in css, "uses theme variables (both themes)")

print("== adoptView / adoptClickAllowed (node)")
node = shutil.which("node")
if not node:
    print("SKIP node not installed")
else:
    block = js.split("/* adopt-flow:begin */", 1)[1].split("/* adopt-flow:end */", 1)[0]
    harness = block + r"""
const now = 1000000;
const ver = (left, total) => ({ phase: 'verifying', started: now + left - total, until: now + left });
const out = {
  checking: adoptView({ state: 'unknown' }, undefined, now, false),
  adopting: adoptView({ state: 'not_adopted' }, { phase: 'adopting', started: now }, now, true),
  adoptingUnloaded: adoptView({ state: 'unknown' }, { phase: 'adopting', started: now }, now, false),
  verifying: adoptView({ state: 'not_adopted' }, ver(10000, 45000), now, true),
  expired: adoptView({ state: 'not_adopted' }, ver(-1, 45000), now, true),
  timeout: adoptView({ state: 'pending' }, { phase: 'timeout' }, now, true),
  success: adoptView({ state: 'adopted' }, { phase: 'success', started: now, until: now + 1600 }, now, true),
  successOver: adoptView({ state: 'adopted' }, { phase: 'success', started: now, until: now - 1 }, now, true),
  adopted: adoptView({ state: 'adopted', protect_name: 'AirNav' }, undefined, now, true),
  offline: adoptView({ state: 'adopted_offline' }, undefined, now, true),
  pending: adoptView({ state: 'pending' }, undefined, now, true),
  bogus: adoptView({ state: 'weird' }, undefined, now, true),
  click: {
    none: adoptClickAllowed(undefined, now),
    adopting: adoptClickAllowed({ phase: 'adopting' }, now),
    verifying: adoptClickAllowed(ver(5000, 45000), now),
    expired: adoptClickAllowed(ver(-1, 45000), now),
    timeout: adoptClickAllowed({ phase: 'timeout' }, now),
    success: adoptClickAllowed({ phase: 'success', until: now + 100 }, now),
  },
};
process.stdout.write(JSON.stringify(out));
"""
    p = subprocess.run([node, "-"], input=harness, capture_output=True, text=True, timeout=30)
    ok(p.returncode == 0, "harness runs" + ("" if p.returncode == 0 else ": " + p.stderr[-400:]))
    o = json.loads(p.stdout or "{}") if p.returncode == 0 else {}
    g = lambda k: o.get(k, {})
    ok(g("checking").get("key") == "checking" and g("checking").get("busy") and g("checking").get("spinner")
       and g("checking").get("label") == "Checking Protect\u2026" and "adopt-checking" in g("checking").get("cls", ""),
       "no status yet: Checking Protect…, spinner, disabled, neutral")
    ok(g("adopting").get("label") == "Adopting\u2026" and g("adopting").get("busy") and g("adopting").get("spinner"), "Adopting…: spinner, disabled")
    ok(g("adoptingUnloaded").get("key") == "adopting", "an in-flight adopt beats 'Checking'")
    v = g("verifying")
    ok(v.get("label") == "Verifying\u2026 10s" and v.get("busy") and abs((v.get("progress") or 0) - 10 / 45) < 0.01, "Verifying… 10s with progress 10/45")
    ok(g("expired").get("key") == "timeout" and not g("expired").get("busy"), "countdown over: Not confirmed yet, clickable")
    t = g("timeout")
    ok(t.get("label") == "Not confirmed yet \u00B7 Check again" and "up to a minute" in t.get("title", "") and "adopt-timeout" in t.get("cls", ""),
       "timeout label + tooltip")
    ok(g("success").get("label") == "\u2713 In Protect" and "adopt-flash" in g("success").get("cls", "") and "adopt-in" in g("success").get("cls", ""),
       "confirmed: ✓ In Protect with a success flash")
    ok(g("successOver").get("key") == "adopted" and "adopt-flash" not in g("successOver").get("cls", ""), "flash ends, plain In Protect")
    ok(g("adopted").get("label") == "\u2713 In Protect" and "AirNav" in g("adopted").get("title", "") and not g("adopted").get("busy"), "adopted")
    ok("adopt-offline" in g("offline").get("cls", "") and "Offline" in g("offline").get("label", ""), "adopted_offline is amber")
    ok(g("pending").get("label") == "Needs Adoption" and "adopt-needed" in g("pending").get("cls", ""), "pending: Needs Adoption (cyan pulse)")
    ok(g("bogus").get("key") == "unknown", "unknown state falls back to grey")
    c = o.get("click", {})
    ok(c.get("none") is True and c.get("adopting") is False and c.get("verifying") is False, "no double submit while Adopting… / Verifying…")
    ok(c.get("expired") is True and c.get("timeout") is True and c.get("success") is True, "clickable again after the countdown / once confirmed")

wf = open(os.path.join(ROOT, ".github", "workflows", "build-release.yml"), encoding="utf-8").read()
ok("tests/test_unifi_adopt_verifying.py" in wf, "CI runs this suite")

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
