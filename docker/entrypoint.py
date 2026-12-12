#!/usr/bin/env python3
"""Browser2ONVIF container entrypoint: the engine + web UI in the foreground, no GUI, tray or pywebview.

* Forces Docker / headless mode (B2O_DOCKER=1 is also set by the Dockerfile).
* Checks that the data folder (B2O_DATA_DIR, default /data) is writable and gives a clear hint when it is not.
* Points HOME at the data folder when the image's home is not writable (for example --user 99:100 on Unraid),
  so Chromium can keep its caches.
* SIGTERM / SIGINT (docker stop, Ctrl+C) stop every camera, Chromium and ffmpeg cleanly, then exit 0.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)
if APP not in sys.path:
    sys.path.insert(0, APP)

os.environ.setdefault("B2O_DOCKER", "1")

import platform_compat  # noqa: E402


def prepare_environment(environ=os.environ):
    """Create / check the data folder and a writable HOME. Returns the data folder; raises SystemExit with a hint."""
    data = platform_compat.data_dir_path()
    try:
        os.makedirs(data, mode=0o700, exist_ok=True)
        probe = os.path.join(data, f".write-test-{os.getpid()}")
        with open(probe, "w", encoding="utf-8") as handle:
            handle.write("ok")
        os.unlink(probe)
    except OSError as error:
        uid = os.getuid() if hasattr(os, "getuid") else "?"
        gid = os.getgid() if hasattr(os, "getgid") else "?"
        raise SystemExit(
            f"Browser2ONVIF: the data folder {data} is not writable by uid {uid} gid {gid} ({error.strerror}). "
            f"Fix the owner of the mounted folder (chown {uid}:{gid}) or run the container with a matching --user."
        ) from None
    home = environ.get("HOME") or ""
    if not home or not os.path.isdir(home) or not os.access(home, os.W_OK):
        environ["HOME"] = data
    return data


def main(argv=None):
    platform_compat.HEADLESS = True
    prepare_environment()
    import ui_server
    args = ["--headless"] + list(sys.argv[1:] if argv is None else argv)
    ui_server.main(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
