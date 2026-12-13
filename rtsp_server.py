"""Small RTSP server that publishes one H.264 stream (plus optional AAC audio, track2) over TCP or UDP."""

import collections
import random
import select
import socket
import struct
import threading
import time

import audio as audio_codec
import platform_compat
import process_guard


MAX_NAL = 1200
MAX_REQUEST = 64 * 1024        # largest RTSP request (head + body) we buffer per client
MAX_CLIENTS = 16               # simultaneous RTSP connections per camera
SETUP_IDLE_SECONDS = 30        # a connection that has not started playing must keep talking
READ_TIMEOUT = 2.0             # socket timeout for sends/reads
MAX_QUEUE = 2000
RTCP_INTERVAL = 5.0         # seconds between RTCP sender reports (sent only when audio is on)


def _find_starts(buf):
    """Annex-B start codes as (index, length). Same result as a byte-by-byte scan, using bytes.find."""
    starts = []
    limit = len(buf)
    position = 0
    while True:
        found = buf.find(b"\x00\x00\x01", position)
        if found < 0:
            break
        if found > position - 1 and found > 0 and buf[found - 1] == 0:
            index, size = found - 1, 4
        else:
            index, size = found, 3
        # The original scan only looked at indexes below len(buf) - 3.
        if index >= limit - 3:
            break
        starts.append((index, size))
        position = index + size
    return starts


def pop_nals(buf):
    """Return complete Annex-B NAL units and the incomplete tail."""
    starts = _find_starts(buf)
    if len(starts) < 2:
        if starts:
            return [], buf[starts[0][0] :]
        if len(buf) > 4:
            return [], buf[-4:]
        return [], buf
    nals = []
    for position in range(len(starts) - 1):
        begin = starts[position][0] + starts[position][1]
        end = starts[position + 1][0]
        nal = buf[begin:end].rstrip(b"\x00")
        if nal:
            nals.append(nal)
    return nals, buf[starts[-1][0] :]


def _header(marker, sequence, timestamp, ssrc):
    second = 96 | (0x80 if marker else 0)
    return struct.pack("!BBHII", 0x80, second, sequence & 0xFFFF, timestamp & 0xFFFFFFFF, ssrc)


def packetize(nal, sequence, timestamp, ssrc):
    nal_type = nal[0] & 0x1F
    marker = nal_type in (1, 5)
    if len(nal) <= MAX_NAL:
        return [_header(marker, sequence, timestamp, ssrc) + nal], sequence + 1
    nri = nal[0] & 0x60
    indicator = bytes([nri | 28])
    body = nal[1:]
    packets = []
    offset = 0
    while offset < len(body):
        chunk = body[offset : offset + MAX_NAL]
        start = offset == 0
        offset += len(chunk)
        end = offset >= len(body)
        fu_header = (0x80 if start else 0) | (0x40 if end else 0) | nal_type
        packets.append(
            _header(marker and end, sequence, timestamp, ssrc) + indicator + bytes([fu_header]) + chunk
        )
        sequence += 1
    return packets, sequence


class _Client:
    def __init__(self, conn, address):
        self.conn = conn
        self.address = address
        self.session = f"{random.randint(100000, 999999)}"
        self.playing = False
        self.udp_port = None
        self.udp_socket = None
        # Audio (track2), only when the camera has audio and the client SETUPs it.
        self.audio_setup = False
        self.audio_channel = 2
        self.audio_udp_port = None
        self.audio_udp_socket = None
        self.video_channel = 0
        self.last_report = 0.0
        self.queue = collections.deque()
        self.lock = threading.Lock()
        self.buf = b""
        self.last_activity = time.monotonic()
        # Wake-up pipe so the client thread sleeps in select() instead of polling.
        self.wake_r, self.wake_w = socket.socketpair()
        self.wake_r.setblocking(False)
        self.wake_w.setblocking(False)
        self._wake_pending = False

    def enqueue(self, packets):
        with self.lock:
            self.queue.extend(packets)
            # Dropping the middle of a frame is what paints green bars.
            # Drop the backlog whole so the next keyframe can start clean.
            if len(self.queue) > MAX_QUEUE:
                self.queue.clear()
            wake = bool(self.queue) and not self._wake_pending
            if wake:
                self._wake_pending = True
        if wake:
            try:
                self.wake_w.send(b"x")
            except OSError:
                pass

    def pop(self):
        with self.lock:
            if not self.queue:
                return None
            return self.queue.popleft()

    def has_packets(self):
        with self.lock:
            return bool(self.queue)

    def clear_wake(self):
        try:
            while self.wake_r.recv(256):
                pass
        except OSError:
            pass
        with self.lock:
            self._wake_pending = False

    def close_udp(self):
        sock, self.udp_socket = self.udp_socket, None
        self.udp_port = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def close_audio_udp(self):
        sock, self.audio_udp_socket = self.audio_udp_socket, None
        self.audio_udp_port = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


class RtspServer:
    def __init__(self, port, advertised_ip, log):
        self.port = port
        self.advertised_ip = advertised_ip
        self.log = log
        self.path = "/live"
        self.running = False
        self.should_stop = None   # callable; ends bind retries early when the camera is stopping
        self.sock = None
        self.thread = None
        self.clients = []
        self.client_lock = threading.Lock()
        self.leftover = b""
        self.sequence = random.randint(1, 1000)
        self.timestamp = 0
        self.ssrc = random.randint(1, 0xFFFFFFFF)
        self.fps = 8
        self.level_idc = 31   # H.264 level_idc of the stream (31 = level 3.1, enough for 1280x720); set per camera
        self.feed_lock = threading.Lock()
        self.gop = []
        self.sps = []
        self.pps = []
        # Optional AAC audio track (camera "audio": true). Off = the SDP and every reply are exactly as before.
        self.audio = False
        self.audio_rate = audio_codec.SAMPLE_RATE
        self.audio_channels = audio_codec.CHANNELS
        self.audio_sequence = random.randint(1, 1000)
        self.audio_ssrc = random.randint(1, 0xFFFFFFFF)
        self.audio_timestamp = random.randint(0, 0xFFFFFFFF)
        self._audio_clock = None   # (monotonic at the first frame, timestamp then)
        self.video_packets = self.video_octets = 0
        self.audio_packets = self.audio_octets = 0

    @property
    def url(self):
        return f"rtsp://{self.advertised_ip}:{self.port}{self.path}"

    def start(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        process_guard.prepare_listen_socket(sock)
        try:
            process_guard.bind_with_retry(lambda: sock.bind((platform_compat.server_bind_ip(self.advertised_ip), self.port)),
                                          should_stop=self.should_stop)
            sock.listen(16)
        except OSError:
            sock.close()
            raise
        sock.settimeout(0.5)
        self.sock = sock
        self.running = True
        self.thread = threading.Thread(target=self._accept_loop, name=f"rtsp-{self.port}", daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False
        with self.client_lock:
            clients = list(self.clients)
            self.clients = []
        for client in clients:
            self._close_client(client)
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        if self.thread is not None:
            self.thread.join(timeout=2)
            self.thread = None

    def feed(self, data):
        with self.feed_lock:
            nals, self.leftover = pop_nals(self.leftover + data)
            for nal in nals:
                nal_type = nal[0] & 0x1F
                if nal_type in (1, 5):
                    self.timestamp = (self.timestamp + int(90000 / self.fps)) & 0xFFFFFFFF
                packets, self.sequence = packetize(nal, self.sequence, self.timestamp, self.ssrc)
                self.video_packets += len(packets)
                self.video_octets += sum(len(packet) - 12 for packet in packets)
                if nal_type == 7:
                    self.sps = packets
                elif nal_type == 8:
                    self.pps = packets
                elif nal_type == 5:
                    self.gop = self.sps + self.pps + packets
                elif self.gop:
                    self.gop.extend(packets)
                    if len(self.gop) > 800:
                        self.gop = self.gop[-400:]
                with self.client_lock:
                    clients = [client for client in self.clients if client.playing]
                for client in clients:
                    client.enqueue(packets)

    def feed_audio(self, frame, now=None):
        """One raw AAC frame (ADTS header removed). RTP time follows the sample count and is re-anchored to the wall
        clock after a capture gap, so audio does not fall behind the video after a hiccup."""
        if not self.audio or not frame:
            return
        now = time.monotonic() if now is None else now
        with self.feed_lock:
            if self._audio_clock is None:
                self._audio_clock = (now, self.audio_timestamp)
            else:
                self.audio_timestamp = (self.audio_timestamp + audio_codec.SAMPLES_PER_FRAME) & 0xFFFFFFFF
                start, base = self._audio_clock
                expected = (base + int((now - start) * self.audio_rate)) & 0xFFFFFFFF
                behind = (expected - self.audio_timestamp) & 0xFFFFFFFF
                if self.audio_rate // 4 < behind < 0x80000000:   # more than 250 ms behind: a gap, jump ahead
                    self.audio_timestamp = expected
            packet, self.audio_sequence = audio_codec.packetize_aac(frame, self.audio_sequence, self.audio_timestamp,
                                                                    self.audio_ssrc)
            self.audio_packets += 1
            self.audio_octets += len(packet) - 12
            with self.client_lock:
                clients = [client for client in self.clients if client.playing and client.audio_setup]
            for client in clients:
                client.enqueue([(2, packet)])

    def _sender_reports(self, client, now=None):
        """RTCP SRs tie both tracks' RTP clocks to one wall clock so players can line audio up with video."""
        reports = [(1, audio_codec.rtcp_sender_report(self.ssrc, self.timestamp, self.video_packets,
                                                      self.video_octets, now))]
        if client.audio_setup:
            reports.append((3, audio_codec.rtcp_sender_report(self.audio_ssrc, self.audio_timestamp,
                                                              self.audio_packets, self.audio_octets, now)))
        return reports

    def _accept_loop(self):
        while self.running and self.sock is not None:
            try:
                conn, address = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self.client_lock:
                full = len(self.clients) >= MAX_CLIENTS
            if full:
                try:
                    conn.close()
                except OSError:
                    pass
                continue
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.settimeout(READ_TIMEOUT)
            client = _Client(conn, address)
            with self.client_lock:
                self.clients.append(client)
            threading.Thread(
                target=self._client_loop, args=(client,), name=f"rtsp-client-{self.port}", daemon=True
            ).start()

    def _client_loop(self, client):
        try:
            while self.running:
                # Sleep until the client talks, new packets arrive, or a second passes.
                wait = 0 if (client.playing and client.has_packets()) else 1.0
                try:
                    readable, _, _ = select.select([client.conn, client.wake_r], [], [], wait)
                except (OSError, ValueError):
                    break
                if client.wake_r in readable:
                    client.clear_wake()
                if client.conn in readable:
                    try:
                        data = client.conn.recv(8192)
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    if not data:
                        break
                    client.last_activity = time.monotonic()
                    client.buf += data
                    if len(client.buf) > MAX_REQUEST + 8192:
                        break  # no complete request within the cap
                    if not self._drain_requests(client):
                        break
                if client.playing:
                    self._send_queued(client)
                    if self.audio:
                        self._send_reports(client)
                elif time.monotonic() - client.last_activity > SETUP_IDLE_SECONDS:
                    break
        except Exception as error:  # never let one bad client kill its thread noisily
            self.log(f"RTSP client {client.address[0]} dropped ({type(error).__name__}).")
        finally:
            with self.client_lock:
                if client in self.clients:
                    self.clients.remove(client)
            self._close_client(client)

    def _drain_requests(self, client):
        while True:
            if client.buf.startswith(b"$"):
                if len(client.buf) < 4:
                    return True
                length = struct.unpack("!H", client.buf[2:4])[0]
                if len(client.buf) < 4 + length:
                    return True
                client.buf = client.buf[4 + length :]
                continue
            split_at = client.buf.find(b"\r\n\r\n")
            if split_at < 0:
                return True
            head = client.buf[:split_at].decode("utf-8", "replace")
            rest = client.buf[split_at + 4 :]
            headers = _headers(head)
            try:
                length = int(headers.get("content-length", "0") or 0)
            except ValueError:
                return False
            if length < 0 or length > MAX_REQUEST or split_at > MAX_REQUEST:
                return False
            if len(rest) < length:
                return True
            client.buf = rest[length:]
            if not self._handle(client, head, headers):
                return False

    def _handle(self, client, head, headers):
        lines = head.split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) < 2:
            return False
        method, url = parts[0].upper(), parts[1]
        cseq = headers.get("cseq", "1")
        if method == "OPTIONS":
            self._reply(
                client,
                cseq,
                extra="Public: OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN, GET_PARAMETER\r\n",
            )
        elif method == "DESCRIBE":
            sdp = self._sdp()
            self._reply(
                client,
                cseq,
                extra=(
                    "Content-Type: application/sdp\r\n"
                    f"Content-Base: {self.url}/\r\n"
                    f"Content-Length: {len(sdp)}\r\n"
                ),
                body=sdp,
            )
        elif method == "SETUP" and self.audio and _is_audio_track(url):
            self._setup_audio(client, cseq, headers.get("transport", ""))
        elif method == "SETUP":
            transport = headers.get("transport", "")
            if "TCP" in transport.upper() or "interleaved" in transport.lower():
                client.close_udp()
                chosen = "RTP/AVP/TCP;unicast;interleaved=0-1"
            else:
                ports = _client_ports(transport)
                if not ports:
                    self._reply(client, cseq, code=461, reason="Unsupported Transport")
                    return True
                # A repeated SETUP replaces the old UDP socket; never leak the previous one.
                client.close_udp()
                udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    if self.advertised_ip:
                        udp.bind((platform_compat.server_bind_ip(self.advertised_ip), 0))
                except OSError:
                    udp.close()
                    self._reply(client, cseq, code=500, reason="Internal Server Error")
                    return True
                client.udp_socket = udp
                client.udp_port = ports[0]
                chosen = (
                    f"RTP/AVP;unicast;client_port={ports[0]}-{ports[1]};server_port={self.port}-{self.port + 1}"
                )
            self._reply(
                client,
                cseq,
                extra=f"Transport: {chosen}\r\nSession: {client.session};timeout=60\r\n",
            )
        elif method == "PLAY":
            with self.feed_lock:
                cached = list(self.gop)
                client.playing = True
            client.enqueue(cached)
            client.last_activity = time.monotonic()
            self._reply(
                client,
                cseq,
                extra=(
                    f"Session: {client.session}\r\n"
                    "Range: npt=0.000-\r\n"
                    f"RTP-Info: url={self.url}/track1;seq={self.sequence};rtptime={self.timestamp}"
                    + (f",url={self.url}/track2;seq={self.audio_sequence};rtptime={self.audio_timestamp}"
                       if client.audio_setup else "")
                    + "\r\n"
                ),
            )
            self.log(f"RTSP client playing {self.url} from {client.address[0]}")
        elif method in ("GET_PARAMETER", "SET_PARAMETER", "PAUSE"):
            self._reply(client, cseq, extra=f"Session: {client.session}\r\n")
        elif method == "TEARDOWN":
            self._reply(client, cseq, extra=f"Session: {client.session}\r\n")
            return False
        else:
            self._reply(client, cseq, code=405, reason="Method Not Allowed")
        return True

    def _setup_audio(self, client, cseq, transport):
        if "TCP" in transport.upper() or "interleaved" in transport.lower():
            client.close_audio_udp()
            channel = _interleaved(transport)
            client.audio_channel = 2 if channel is None or channel in (0, 1) else channel
            chosen = f"RTP/AVP/TCP;unicast;interleaved={client.audio_channel}-{client.audio_channel + 1}"
        else:
            ports = _client_ports(transport)
            if not ports:
                self._reply(client, cseq, code=461, reason="Unsupported Transport")
                return
            client.close_audio_udp()
            udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                if self.advertised_ip:
                    udp.bind((platform_compat.server_bind_ip(self.advertised_ip), 0))
            except OSError:
                udp.close()
                self._reply(client, cseq, code=500, reason="Internal Server Error")
                return
            client.audio_udp_socket = udp
            client.audio_udp_port = ports[0]
            chosen = f"RTP/AVP;unicast;client_port={ports[0]}-{ports[1]};server_port={self.port + 2}-{self.port + 3}"
        client.audio_setup = True
        self._reply(client, cseq, extra=f"Transport: {chosen}\r\nSession: {client.session};timeout=60\r\n")

    def _reply(self, client, cseq, code=200, reason="OK", extra="", body=b""):
        if isinstance(body, str):
            body = body.encode()
        message = (
            f"RTSP/1.0 {code} {reason}\r\n"
            f"CSeq: {cseq}\r\n"
            "Server: Browser2ONVIF\r\n"
            f"{extra}\r\n"
        ).encode() + body
        try:
            client.conn.sendall(message)
        except OSError:
            pass

    def _send_queued(self, client):
        sent = 0
        while sent < 80:
            packet = client.pop()
            if packet is None:
                break
            sent += 1
            if isinstance(packet, tuple):   # (2, audio RTP packet)
                if not self._send_audio(client, packet[1]):
                    break
                continue
            try:
                if client.udp_port:
                    client.udp_socket.sendto(packet, (client.address[0], client.udp_port))
                else:
                    frame = b"$" + bytes([0]) + struct.pack("!H", len(packet)) + packet
                    client.conn.sendall(frame)
            except (OSError, socket.timeout):
                client.playing = False
                break

    def _send_audio(self, client, packet, channel=None):
        try:
            if client.audio_udp_port and channel is None:
                client.audio_udp_socket.sendto(packet, (client.address[0], client.audio_udp_port))
            elif client.audio_udp_port:
                client.audio_udp_socket.sendto(packet, (client.address[0], client.audio_udp_port + 1))
            else:
                chan = client.audio_channel if channel is None else client.audio_channel + 1
                client.conn.sendall(b"$" + bytes([chan & 0xFF]) + struct.pack("!H", len(packet)) + packet)
            return True
        except (OSError, socket.timeout, AttributeError):
            client.playing = False
            return False

    def _send_reports(self, client):
        """Audio cameras only: RTCP SR for each set-up track every few seconds (RTCP channel / port = RTP + 1)."""
        now = time.monotonic()
        if not self.audio or now - client.last_report < RTCP_INTERVAL:
            return
        client.last_report = now
        for channel, report in self._sender_reports(client):
            try:
                if channel == 3:
                    self._send_audio(client, report, channel=channel)
                elif client.udp_port:
                    client.udp_socket.sendto(report, (client.address[0], client.udp_port + 1))
                else:
                    client.conn.sendall(b"$" + bytes([1]) + struct.pack("!H", len(report)) + report)
            except (OSError, socket.timeout):
                pass

    def _sdp(self):
        if self.audio:
            return self._sdp_video() + audio_codec.sdp_media(self.audio_rate, self.audio_channels)
        return self._sdp_video()

    def _sdp_video(self):
        return (
            "v=0\r\n"
            f"o=- 0 0 IN IP4 {self.advertised_ip}\r\n"
            "s=Browser2ONVIF\r\n"
            f"c=IN IP4 {self.advertised_ip}\r\n"
            "t=0 0\r\n"
            "m=video 0 RTP/AVP 96\r\n"
            "a=rtpmap:96 H264/90000\r\n"
            f"a=fmtp:96 packetization-mode=1;profile-level-id=42e0{int(self.level_idc) & 0xFF:02x}\r\n"
            "a=control:track1\r\n"
            "a=sendonly\r\n"
        )

    def _close_client(self, client):
        client.playing = False
        try:
            client.conn.close()
        except OSError:
            pass
        client.close_udp()
        client.close_audio_udp()
        for sock in (client.wake_r, client.wake_w):
            try:
                sock.close()
            except OSError:
                pass


def _headers(head):
    found = {}
    for line in head.split("\r\n")[1:]:
        if ":" in line:
            key, value = line.split(":", 1)
            found[key.strip().lower()] = value.strip()
    return found


def _client_ports(transport):
    for item in transport.split(";"):
        item = item.strip()
        if item.lower().startswith("client_port="):
            raw = item.split("=", 1)[1]
            pieces = raw.split("-")
            try:
                first = int(pieces[0])
                second = int(pieces[1]) if len(pieces) > 1 else first + 1
            except ValueError:
                return None
            if not (1024 <= first <= 65535 and 1024 <= second <= 65535):
                return None
            return first, second
    return None


def _is_audio_track(url):
    return url.rstrip("/").endswith("track2")


def _interleaved(transport):
    for item in transport.split(";"):
        item = item.strip()
        if item.lower().startswith("interleaved="):
            try:
                return int(item.split("=", 1)[1].split("-")[0])
            except ValueError:
                return None
    return None
