#!/usr/bin/python3
"""Check ONVIF, discovery, and RTSP without opening the window."""

import os
import socket
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import camera
import discovery
import netutil
import onvif_server
import platform_compat
import rtsp_server


class FakeCamera:
    def __init__(self, ip):
        self.name = "SelfTest"
        self.serial = "selftest"
        self.endpoint = "urn:uuid:11111111-2222-3333-4444-555555555555"
        self.advertised_ip = ip
        self.onvif_port = netutil.free_port(18100)
        self.rtsp_port = netutil.free_port(18600)
        self.prefix = 24
        self.mac = "02:00:00:00:00:01"
        self.rtsp_url = f"rtsp://{ip}:{self.rtsp_port}/live"
        self.device_xaddr = f"http://{ip}:{self.onvif_port}/onvif/device_service"
        self.media_xaddr = f"http://{ip}:{self.onvif_port}/onvif/media_service"
        self.latest_jpeg = b""


def soap(url, action, inner):
    body = f"""<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">
  <s:Body><{inner}/></s:Body>
</s:Envelope>"""
    request = urllib.request.Request(
        url,
        data=body.encode(),
        headers={
            "Content-Type": f'application/soap+xml; charset=utf-8; action="http://www.onvif.org/ver10/device/wsdl/{action}"'
        },
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        payload = response.read().decode()
        if response.status != 200:
            raise SystemExit(f"{action} HTTP {response.status}")
        return payload


def _rtsp_response(sock):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    head, _, tail = data.partition(b"\r\n\r\n")
    headers = {}
    for line in head.decode("utf-8", "replace").split("\r\n")[1:]:
        if ":" in line:
            key, value = line.split(":", 1)
            headers[key.strip().lower()] = value.strip()
    need = int(headers.get("content-length", "0") or 0)
    while len(tail) < need:
        chunk = sock.recv(4096)
        if not chunk:
            break
        tail += chunk
    return head.decode("utf-8", "replace"), tail[:need], tail[need:]


def rtsp_play(ip, port, seconds=2):
    sock = socket.create_connection((ip, port), timeout=5)
    sock.settimeout(5)

    def send(text):
        sock.sendall(text.encode())
        return _rtsp_response(sock)

    base = f"rtsp://{ip}:{port}/live"
    options, _body, _extra = send(f"OPTIONS {base} RTSP/1.0\r\nCSeq: 1\r\n\r\n")
    if "200 OK" not in options:
        raise SystemExit(f"OPTIONS failed: {options[:200]}")
    describe, body, _extra = send(f"DESCRIBE {base} RTSP/1.0\r\nCSeq: 2\r\nAccept: application/sdp\r\n\r\n")
    if b"H264" not in body:
        raise SystemExit(f"DESCRIBE failed: {describe[:300]} {body[:200]!r}")
    setup, _body, _extra = send(
        f"SETUP {base}/track1 RTSP/1.0\r\nCSeq: 3\r\nTransport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n\r\n"
    )
    if "200 OK" not in setup:
        raise SystemExit(f"SETUP failed: {setup[:300]}")
    play, _body, extra = send(f"PLAY {base} RTSP/1.0\r\nCSeq: 4\r\nSession: 1\r\n\r\n")
    if "200 OK" not in play:
        raise SystemExit(f"PLAY failed: {play[:300]}")
    sock.settimeout(0.5)
    deadline = time.time() + seconds
    packets = 0
    buf = extra
    while time.time() < deadline:
        try:
            chunk = sock.recv(65535)
        except socket.timeout:
            continue
        if not chunk:
            break
        buf += chunk
        while len(buf) >= 4 and buf.startswith(b"$"):
            length = int.from_bytes(buf[2:4], "big")
            if len(buf) < 4 + length:
                break
            packets += 1
            buf = buf[4 + length :]
        if not buf.startswith(b"$"):
            # leftover RTSP text
            marker = buf.find(b"$")
            buf = buf[marker:] if marker >= 0 else b""
    sock.close()
    if packets < 5:
        raise SystemExit(f"only received {packets} RTP packets")
    print(f"RTSP received {packets} packets")


def main():
    nals, tail = rtsp_server.pop_nals(b"\x00\x00\x00\x01\x67abc\x00\x00\x00\x01\x68d\x00\x00\x00\x01")
    if nals != [b"\x67abc", b"\x68d"] or not tail.startswith(b"\x00\x00\x00\x01"):
        raise SystemExit(f"NAL splitter failed: {nals!r} {tail!r}")
    packets, seq = rtsp_server.packetize(b"\x65" + b"x" * 3000, 1, 0, 7)
    if len(packets) < 3 or seq != 1 + len(packets):
        raise SystemExit("packetizer failed")
    print("packetizer ok")

    iface, ip = netutil.primary_interface()
    if not ip:
        ip = "127.0.0.1"
    print(f"using {iface} {ip}")
    fake = FakeCamera(ip)
    logs = []
    disc = discovery.Discovery(logs.append)
    error = disc.start(ip if ip != "127.0.0.1" else None)
    if error:
        raise SystemExit(error)
    server = onvif_server.OnvifServer(fake, logs.append)
    rtsp = rtsp_server.RtspServer(fake.rtsp_port, ip, logs.append)
    try:
        server.start()
        rtsp.start()
        disc.add(fake)
        time.sleep(0.2)
        device = fake.device_xaddr
        for action, token in (
            ("GetSystemDateAndTime", "GetSystemDateAndTimeResponse"),
            ("GetDeviceInformation", "Browser2ONVIF"),
            ("GetCapabilities", "Media"),
            ("GetProfiles", "profile_1"),
            ("GetProfile", "GetProfileResponse"),
            ("GetStreamUri", fake.rtsp_url),
        ):
            # Media actions still go to the same port. The test action URI is device, which is fine:
            # the server keys off the action name.
            payload = soap(device, action, f"tds:{action}")
            if token not in payload:
                raise SystemExit(f"{action} missing {token}: {payload[:240]}")
            print(f"ONVIF {action} ok")

        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.settimeout(2)
        probe.sendto(discovery.probe_packet(), (ip, 3702))
        found = False
        deadline = time.time() + 2
        while time.time() < deadline:
            try:
                data, _addr = probe.recvfrom(65535)
            except socket.timeout:
                break
            if b"SelfTest" in data or b"11111111-2222-3333-4444-555555555555" in data:
                found = True
                break
        probe.close()
        if not found:
            raise SystemExit("discovery probe got no match")
        print("discovery ok")

        binary = camera.ffmpeg_path()
        if not binary:
            raise SystemExit("ffmpeg missing")
        # Software H.264: libx264 (GPL development builds) or OpenH264 (the LGPL build the app ships with).
        names = camera.encoder_names(binary)
        if "libx264" in names or "libopenh264" not in names:
            codec = ["-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-pix_fmt", "yuv420p",
                     "-g", "8", "-x264-params", "repeat-headers=1:annexb=1"]
        else:
            codec = platform_compat.openh264_args(8)
        encoder = subprocess.Popen(
            [binary, "-hide_banner", "-nostats", "-loglevel", "error", "-f", "lavfi", "-re",
             "-i", "testsrc=size=320x180:rate=8", "-an", "-t", "3", *codec,
             "-flush_packets", "1", "-f", "h264", "pipe:1"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )

        def pump():
            while True:
                chunk = encoder.stdout.read(65536)
                if not chunk:
                    break
                rtsp.feed(chunk)

        import threading

        threading.Thread(target=pump, daemon=True).start()
        time.sleep(0.4)
        rtsp_play(ip, fake.rtsp_port, seconds=2)
        encoder.wait(timeout=5)
    finally:
        disc.remove(fake)
        rtsp.stop()
        server.stop()
        disc.stop()
    print("selftest ok")


def live():
    """Headless Chrome capture of example.com, then an RTSP read of that stream."""
    iface, ip = netutil.primary_interface()
    if not ip:
        raise SystemExit("no IPv4 address for the live capture")
    spec = {
        "id": "11111111-2222-3333-4444-555555555556",
        "name": "LiveSelfTest",
        "url": "https://example.com",
        "headless": True,
        "view_only": True,
        "dedicated_ip": False,
    }
    disc = discovery.Discovery(print)
    runtime = camera.CameraRuntime(spec, print)
    runtime.start(disc, ip, False, iface)
    deadline = time.time() + 30
    try:
        while time.time() < deadline and runtime.frames < 3 and runtime.state != "error":
            time.sleep(0.4)
        if runtime.state == "error":
            raise SystemExit(f"live capture failed: {runtime.detail}")
        if runtime.frames < 3:
            raise SystemExit(f"live capture produced {runtime.frames} frames")
        print(f"captured {runtime.frames} frames from {spec['url']}")
        time.sleep(1.0)
        rtsp_play(ip, runtime.rtsp_port, seconds=2)
        if not runtime.latest_jpeg.startswith(b"\xff\xd8"):
            raise SystemExit("snapshot is not a JPEG")
        print(f"snapshot {len(runtime.latest_jpeg)} bytes")
    finally:
        runtime.stop(disc)
        disc.stop()
    print("live capture ok")


if __name__ == "__main__":
    main()
    if "--live" in sys.argv:
        live()
