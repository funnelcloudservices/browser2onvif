#!/usr/bin/env python3
"""Mock b2o-screencap for tests: same CLI and the same length-prefixed JPEG protocol on stdout."""
import json, os, signal, struct, sys, threading, time
D = os.environ["MOCK_DIR"]
def flag(name, default="1"):
    try: return open(os.path.join(D, name)).read().strip()
    except OSError: return default
args = sys.argv[1:]
with open(os.path.join(D, "calls.log"), "a") as f: f.write(json.dumps(args) + "\n")
cmd = args[0] if args else ""
granted = flag("permission") == "1"
if cmd == "--check-permission" or cmd == "--request-permission":
    if cmd == "--request-permission": open(os.path.join(D, "requested"), "w").write("1")
    print(json.dumps({"granted": granted})); sys.exit(0)
if cmd == "--list":
    if not granted:
        print(json.dumps({"permission": False, "displays": [], "windows": [], "error": "The user declined TCCs for application, window, display capture"})); sys.exit(4)
    print(json.dumps({"permission": True,
        "displays": [{"id": 1, "index": 1, "name": "Display 1 (2560\u00d71440)", "model": "Test Monitor", "main": True, "width": 2560, "height": 1440, "pixel_width": 5120, "pixel_height": 2880}],
        "windows": [{"id": 4242, "app": "Safari", "bundle_id": "com.apple.Safari", "title": "Radar", "width": 1400, "height": 900},
                    {"id": 77, "app": "Notes", "bundle_id": "com.apple.Notes", "title": "Shopping \x01list", "width": 800, "height": 600}]}))
    sys.exit(0)
if cmd not in ("--capture-window", "--capture-display"): sys.exit(2)
if not granted: print("b2o-screencap: Screen Recording permission is not granted.", file=sys.stderr, flush=True); sys.exit(4)
if args[1] == "999": print("b2o-screencap: Window 999 is not open.", file=sys.stderr, flush=True); sys.exit(3)
open(os.path.join(D, "pid-" + args[1]), "w").write(str(os.getpid()))
frames = [open(os.path.join(D, n), "rb").read() for n in ("a.jpg", "b.jpg")]
stop = threading.Event()
signal.signal(signal.SIGTERM, lambda *a: stop.set())
if "--exit-on-stdin-eof" in args:
    def watch():
        sys.stdin.buffer.read(); stop.set()
    threading.Thread(target=watch, daemon=True).start()
fps = int(args[args.index("--fps") + 1])
print(f"b2o-screencap: Capturing {cmd[10:]} {args[1]} at 1280x720, up to {fps} fps.", file=sys.stderr, flush=True)
out = sys.stdout.buffer; i = 0
try:
    while not stop.is_set():
        jpg = frames[(i // 5) % 2]; i += 1
        out.write(struct.pack(">I", len(jpg)) + jpg); out.flush()
        stop.wait(1.0 / fps)
except BrokenPipeError:
    pass
open(os.path.join(D, "exited-" + args[1]), "w").write("1")
