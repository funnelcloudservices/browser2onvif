"""Minimal Chrome DevTools Protocol client for page screencast."""

import base64
import json
import os
import socket
import struct
import time
import urllib.request


# Largest single DevTools frame we accept (a full-page screenshot is well under this).
MAX_FRAME = 32 * 1024 * 1024


class CdpError(Exception):
    pass


def page_websocket(port, timeout=20):
    deadline = time.time() + timeout
    last_error = None
    url = f"http://127.0.0.1:{port}/json"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                targets = json.loads(response.read().decode())
            for target in targets:
                if target.get("type") == "page" and target.get("webSocketDebuggerUrl"):
                    return target["webSocketDebuggerUrl"]
        except Exception as error:
            last_error = error
        time.sleep(0.25)
    raise CdpError(f"Chrome did not open a debuggable page ({last_error})")


class CdpSocket:
    """No Origin header is sent: Chrome only rejects WebSocket clients that send an
    Origin which is not on its allow-list, so non-browser clients like this one
    connect fine without --remote-allow-origins=*, while web pages cannot."""

    def __init__(self, ws_url):
        if not ws_url.startswith("ws://"):
            raise CdpError(f"unexpected debugger url {ws_url}")
        hostport, path = ws_url[5:].split("/", 1)
        host, port = hostport.rsplit(":", 1)
        self.sock = socket.create_connection((host, int(port)), timeout=10)
        key = base64.b64encode(os.urandom(16)).decode()
        request = (
            f"GET /{path} HTTP/1.1\r\n"
            f"Host: {hostport}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(request.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise CdpError("Chrome closed the debugger connection")
            buf += chunk
        header, extra = buf.split(b"\r\n\r\n", 1)
        status = header.split(b"\r\n", 1)[0]
        if b" 101 " not in status:
            raise CdpError(status.decode("utf-8", "replace"))
        self._buf = bytearray(extra)
        self._fragments = bytearray()
        self._next_id = 0
        self.sock.settimeout(0.05)

    def send(self, method, params=None):
        self._next_id += 1
        message = {"id": self._next_id, "method": method, "params": params or {}}
        self._send_text(json.dumps(message))
        return self._next_id

    def _send_text(self, text):
        self._send_frame(0x1, text.encode())

    def _send_frame(self, opcode, payload):
        mask = os.urandom(4)
        header = bytearray([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header += struct.pack("!H", length)
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", length)
        header += mask
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def _recv_exact(self, size, allow_idle=False):
        while len(self._buf) < size:
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                if allow_idle:
                    raise
                continue
            if not chunk:
                raise CdpError("Chrome closed the debugger connection")
            self._buf += chunk
        data = bytes(self._buf[:size])
        del self._buf[:size]
        return data

    def recv_json(self):
        while True:
            try:
                head = self._recv_exact(2, allow_idle=True)
            except socket.timeout:
                return None
            first, second = head[0], head[1]
            opcode = first & 0x0F
            length = second & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            if length > MAX_FRAME:
                raise CdpError("Chrome sent an unexpectedly large debugger frame")
            if second & 0x80:
                mask = self._recv_exact(4)
                data = bytearray(self._recv_exact(length))
                for index, value in enumerate(data):
                    data[index] = value ^ mask[index % 4]
                data = bytes(data)
            else:
                data = self._recv_exact(length)
            if opcode == 0x8:
                raise CdpError("Chrome closed the debugger connection")
            if opcode == 0x9:
                self._send_frame(0xA, data)
                continue
            if opcode == 0x1:
                self._fragments = bytearray(data)
            elif opcode == 0x0:
                self._fragments.extend(data)
            else:
                continue
            if first & 0x80:
                payload = bytes(self._fragments)
                self._fragments = bytearray()
                return json.loads(payload.decode())

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass
