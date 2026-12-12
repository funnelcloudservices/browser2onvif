#!/usr/bin/env python3
"""Docker HEALTHCHECK: GET /api/health on the web UI port. Exit 0 when healthy, 1 otherwise."""
import json
import os
import sys
import urllib.request


def health_url(environ=os.environ):
    host = (environ.get("B2O_UI_HOST") or "").strip() or "0.0.0.0"
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    if ":" in host:
        host = f"[{host}]"
    port = (environ.get("B2O_UI_PORT") or "").strip() or "8090"
    return f"http://{host}:{port}/api/health"


def main():
    try:
        with urllib.request.urlopen(health_url(), timeout=4) as response:
            data = json.loads(response.read(4096).decode("utf-8"))
        return 0 if data.get("status") == "ok" and not data.get("closed") else 1
    except Exception:
        return 1


if __name__ == "__main__":
    sys.exit(main())
