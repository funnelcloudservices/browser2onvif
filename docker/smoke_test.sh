#!/usr/bin/env bash
# Container smoke test for CI (and anyone with Docker): ./docker/smoke_test.sh <image>
# Starts the image, waits for the Docker HEALTHCHECK, checks auth / Host guards, non-root, chromium + ffmpeg,
# runs one real webpage camera end to end (headless Chromium -> ffmpeg -> RTSP), then checks a clean SIGTERM stop.
set -euo pipefail
IMAGE="${1:?usage: smoke_test.sh <image>}"
NAME="b2o-smoke-$$"
PORT="${SMOKE_PORT:-18090}"
TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
WRONG="wrong-$(date +%s%N)-token"
URL="http://127.0.0.1:${PORT}"
diagnose() {
  echo "== diagnostics: Chromium processes, Chromium log, live CDP probe" >&2
  docker exec "$NAME" sh -c 'ps -eo pid,args | grep -E "[c]hromium.*remote-debugging-port" | cut -c1-300 | head -n 3' >&2 || true
  docker exec "$NAME" sh -c 'for f in /data/profiles/*/chrome.log; do [ -f "$f" ] && { echo "--- $f"; grep -v -i dbus "$f" | tail -n 40; }; done' >&2 || true
  docker exec -i "$NAME" python3 - >&2 <<'PY' || true
import json, re, subprocess, sys, time, urllib.request
sys.path.insert(0, "/app")
import cdp
args = subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True).stdout
ports = sorted(set(re.findall(r"--remote-debugging-port=(\d+)", args)))
print("debug ports:", ports)
for port in ports:
    targets = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=3).read())
    print("targets:", [(t.get("type"), t.get("url")) for t in targets])
    sock = cdp.CdpSocket(cdp.page_websocket(int(port)))
    ids = {sock.send("Runtime.evaluate", {"expression": "location.href + ' ' + document.readyState"}): "evaluate",
           sock.send("Page.captureScreenshot", {"format": "jpeg", "quality": 60}): "screenshot"}
    deadline = time.monotonic() + 10
    while ids and time.monotonic() < deadline:
        m = sock.recv_json()
        if not m:
            continue
        if m.get("id") in ids:
            name = ids.pop(m["id"])
            print(name, "->", (json.dumps(m)[:160] if name == "evaluate" else ("ok" if (m.get("result") or {}).get("data") else m)))
        elif m.get("method"):
            print("event", m["method"], json.dumps(m.get("params"))[:160])
    print("no reply for:", list(ids.values()) or "none")
PY
}
fail() { echo "SMOKE FAIL: $*" >&2; docker logs "$NAME" 2>&1 | tail -n 80 >&2 || true; diagnose || true; exit 1; }
cleanup() { docker rm -f "$NAME" >/dev/null 2>&1 || true; }
trap cleanup EXIT

docker run -d --name "$NAME" -p "127.0.0.1:${PORT}:8090" --shm-size=256m -e B2O_UI_TOKEN="$TOKEN" "$IMAGE" >/dev/null

echo "== waiting for the HEALTHCHECK"
status=""
for i in $(seq 1 60); do
  status="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$NAME")"
  [[ "$status" == "healthy" ]] && break
  [[ "$(docker inspect --format '{{.State.Running}}' "$NAME")" == "true" ]] || fail "container exited"
  sleep 2
done
[[ "$status" == "healthy" ]] || fail "container never became healthy (status: $status)"
curl -fsS "$URL/api/health" | grep -q '"status": "ok"' || fail "/api/health did not answer ok"
echo "PASS healthy, /api/health ok"

echo "== auth and Host guards"
code="$(curl -s -o /dev/null -w '%{http_code}' "$URL/api/state")"; [[ "$code" == "401" ]] || fail "/api/state without a token gave $code"
code="$(curl -s -o /dev/null -w '%{http_code}' -H "X-Auth-Token: $WRONG" "$URL/api/state")"; [[ "$code" == "401" ]] || fail "wrong token gave $code"
code="$(curl -s -o /dev/null -w '%{http_code}' -H "Host: rebind.example.com:${PORT}" -H "X-Auth-Token: $TOKEN" "$URL/api/state")"; [[ "$code" == "403" ]] || fail "public Host header gave $code"
code="$(curl -s -o /dev/null -w '%{http_code}' -X POST -H "Origin: http://evil.example.com" -H "X-Auth-Token: $TOKEN" "$URL/api/logs/clear")"; [[ "$code" == "403" ]] || fail "cross-origin POST gave $code"
state="$(curl -fsS -H "X-Auth-Token: $TOKEN" "$URL/api/state")" || fail "/api/state with the token failed"
python3 - "$state" <<'PY' || fail "platform info is wrong"
import json, sys
p = json.loads(sys.argv[1])["platform"]
assert p["docker"] is True and p["screen_capture"] is False and p["os"] == "linux", p
PY
if docker logs "$NAME" 2>&1 | grep -F "$TOKEN" >/dev/null; then fail "the UI token appeared in the container log"; fi
echo "PASS 401 without / with a wrong token, 403 for a public Host and a cross-origin POST, token never logged"

echo "== non-root, chromium and ffmpeg inside the image"
uid="$(docker exec "$NAME" id -u)"; [[ "$uid" != "0" ]] || fail "container runs as root"
docker exec "$NAME" chromium --version || fail "chromium is missing"
docker exec "$NAME" ffmpeg -hide_banner -version | head -n 1 || fail "ffmpeg is missing"
docker exec "$NAME" sh -c 'ffmpeg -hide_banner -encoders 2>/dev/null | grep -E " (libx264|libopenh264) "' || fail "no software H.264 encoder"
docker exec "$NAME" sh -c 'stat -c %a /data' | grep -q '^700$' || fail "/data is not 0700"
echo "PASS uid $uid, chromium + ffmpeg present"

echo "== one webpage camera end to end"
id="$(curl -fsS -X POST -H "X-Auth-Token: $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"Smoke","url":"http://127.0.0.1:8090/","headless":true}' "$URL/api/cameras" | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')"
curl -fsS -X POST -H "X-Auth-Token: $TOKEN" "$URL/api/cameras/$id/start" >/dev/null
running=""
for i in $(seq 1 45); do
  running="$(curl -fsS -H "X-Auth-Token: $TOKEN" "$URL/api/state" | python3 -c 'import json,sys; c=json.load(sys.stdin)["cameras"][0]; print("yes" if c["state"]=="running" and c["has_frame"] else c["state"]+":"+c["detail"])')"
  [[ "$running" == "yes" ]] && break
  sleep 2
done
[[ "$running" == "yes" ]] || fail "camera never ran ($running)"
code="$(curl -s -o /tmp/b2o-smoke.jpg -w '%{http_code}' -H "X-Auth-Token: $TOKEN" "$URL/api/cameras/$id/snapshot")"
[[ "$code" == "200" ]] || fail "snapshot gave $code"
docker exec "$NAME" ffprobe -v error -rtsp_transport tcp -select_streams v:0 -show_entries stream=codec_name,width,height \
  -of csv=p=0 rtsp://127.0.0.1:8600/live | tee /tmp/b2o-probe.txt
grep -q '^h264,' /tmp/b2o-probe.txt || fail "RTSP stream is not H.264"
docker logs "$NAME" 2>&1 | grep -E "encoding with" | tail -n 1 || true
echo "PASS camera running, snapshot JPEG, RTSP H.264"

echo "== graceful SIGTERM"
docker stop -t 30 "$NAME" >/dev/null
exit_code="$(docker inspect --format '{{.State.ExitCode}}' "$NAME")"
[[ "$exit_code" == "0" ]] || fail "exit code $exit_code after docker stop"
docker logs "$NAME" 2>&1 | grep "shutting down" >/dev/null || fail "no clean shutdown in the log"
echo "PASS clean stop (exit 0)"
echo "SMOKE TEST PASSED"
