"""WS-Discovery so UniFi Protect can find each webpage camera."""

import ipaddress
import socket
import struct
import threading
import time
import uuid
from xml.etree import ElementTree


MULTICAST = ("239.255.255.250", 3702)

MAX_PROBE_BYTES = 8192        # a real WS-Discovery Probe is well under 2 KB
MAX_LOG_KEYS = 256            # bound on the "log this once a minute" table
RATE_BURST = 5                # replies a single source may take at once ...
RATE_PER_SECOND = 1.0         # ... then this many per second afterwards
MAX_RATE_SOURCES = 512        # bound on distinct source addresses we track


def _uuid():
    return str(uuid.uuid4())


class Discovery:
    def __init__(self, log):
        self.log = log
        self.cameras = []
        self.lock = threading.Lock()
        self.running = False
        self.sock = None
        self.thread = None
        self.primary_ip = None
        self._message_number = 1
        self._senders = {}
        # WS-Discovery requires one InstanceId for the whole time the process is up.
        # A new value on every message looks like a reboot, and Protect drops those.
        self.instance_id = int(time.time())
        self._seq = {}
        self._probe_log = {}
        self._rate = {}

    def start(self, primary_ip):
        if self.running:
            self.primary_ip = primary_ip or self.primary_ip
            return None
        self.primary_ip = primary_ip
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            sock.bind(("", 3702))
            if primary_ip:
                iface = socket.inet_aton(primary_ip)
                membership = struct.pack("4s4s", socket.inet_aton(MULTICAST[0]), iface)
                try:
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, membership)
                except OSError as error:
                    self.log(f"Multicast join failed ({error}). Unicast discovery still works.")
                try:
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, iface)
                except OSError:
                    pass
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 4)
            sock.settimeout(0.5)
        except OSError as error:
            sock.close()
            return (
                "ONVIF discovery could not listen on UDP port 3702. "
                "Quit other ONVIF tools (Tony's, Scrypted, go2rtc) and start again. "
                f"({error})"
            )
        self.sock = sock
        self.running = True
        self.thread = threading.Thread(target=self._loop, name="onvif-discovery", daemon=True)
        self.thread.start()
        self.log("ONVIF discovery is listening on UDP 3702.")
        return None

    def stop(self):
        self.running = False
        sock = self.sock
        self.sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        with self.lock:
            senders = list(self._senders.values())
            self._senders = {}
        for sender in senders:
            try:
                sender.close()
            except OSError:
                pass
        if self.thread is not None:
            self.thread.join(timeout=2)
            self.thread = None

    def add(self, camera):
        with self.lock:
            self.cameras = [item for item in self.cameras if item.endpoint != camera.endpoint]
            self.cameras.append(camera)
        self._send(self._hello(camera), MULTICAST, camera.advertised_ip)

    def remove(self, camera):
        with self.lock:
            if camera not in self.cameras:
                return
            self.cameras = [item for item in self.cameras if item is not camera]
        self._send(self._bye(camera), MULTICAST, camera.advertised_ip)

    def _loop(self):
        next_hello = time.time() + 2
        while self.running and self.sock is not None:
            if time.time() >= next_hello:
                next_hello = time.time() + 30
                with self.lock:
                    cameras = list(self.cameras)
                for camera in cameras:
                    self._send(self._hello(camera), MULTICAST, camera.advertised_ip)
            try:
                data, address = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            if not _is_probe(data):
                continue
            if not _acceptable_source(address[0]) or not self._allow(address[0]):
                continue
            self._note_probe(address)
            message_id = _message_id(data)
            with self.lock:
                cameras = list(self.cameras)
            for camera in cameras:
                self._send(self._probe_match(camera, message_id), address, camera.advertised_ip)
                self._note_reply(camera, address)

    def _sender(self, source_ip):
        """A socket bound to the camera address, so Protect records that address."""
        source_ip = source_ip or self.primary_ip or ""
        with self.lock:
            existing = self._senders.get(source_ip)
        if existing is not None:
            return existing
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 4)
            if source_ip:
                packed = socket.inet_aton(source_ip)
                try:
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, packed)
                except OSError:
                    pass
                sock.bind((source_ip, 0))
        except OSError as error:
            sock.close()
            self.log(f"Discovery will answer from this Mac's address ({error}).")
            with self.lock:
                self._senders[source_ip] = self.sock
            return self.sock
        with self.lock:
            current = self._senders.get(source_ip)
            if current is not None:
                sock.close()
                return current
            self._senders[source_ip] = sock
        return sock

    def _send(self, payload, address, source_ip=None):
        sock = self._sender(source_ip) if payload else None
        if sock is None:
            return
        try:
            sock.sendto(payload, address)
        except OSError as error:
            ip = address[0] if address else ""
            self._note_once(("send-fail", ip), f"Discovery reply to {ip} failed ({error}).")

    def _allow(self, source_ip):
        """Small per-source token bucket so this cannot be used for UDP reflection."""
        now = time.monotonic()
        with self.lock:
            bucket = self._rate.get(source_ip)
            if bucket is None:
                if len(self._rate) >= MAX_RATE_SOURCES:
                    stale = [key for key, item in self._rate.items() if now - item[1] > 30]
                    for key in stale:
                        del self._rate[key]
                    if len(self._rate) >= MAX_RATE_SOURCES:
                        return False
                bucket = [float(RATE_BURST), now]
                self._rate[source_ip] = bucket
            tokens = min(float(RATE_BURST), bucket[0] + (now - bucket[1]) * RATE_PER_SECOND)
            bucket[1] = now
            if tokens < 1.0:
                bucket[0] = tokens
                return False
            bucket[0] = tokens - 1.0
            return True

    def _note_once(self, key, message):
        now = time.time()
        if now - self._probe_log.get(key, 0) < 60:
            return
        if len(self._probe_log) >= MAX_LOG_KEYS:
            for stale in sorted(self._probe_log, key=self._probe_log.get)[: MAX_LOG_KEYS // 2]:
                del self._probe_log[stale]
        self._probe_log[key] = now
        self.log(message)

    def _note_probe(self, address):
        self._note_once(address[0], f"Discovery probe from {address[0]}.")

    def _note_reply(self, camera, address):
        self._note_once(
            ("reply", camera.endpoint, address[0]),
            f"Discovery reply to {address[0]} from {camera.advertised_ip} for {camera.name}.",
        )

    def _sequence(self, camera):
        """Each camera keeps its own WS-Discovery instance, so Protect cannot merge them."""
        with self.lock:
            state = self._seq.get(camera.endpoint)
            if state is None:
                state = [self.instance_id + len(self._seq) + 1, 0]
                self._seq[camera.endpoint] = state
            state[1] += 1
            return state[0], state[1]

    def _hello(self, camera):
        instance_id, number = self._sequence(camera)
        return _envelope(
            action="http://schemas.xmlsoap.org/ws/2005/04/discovery/Hello",
            message_id=_uuid(),
            relates_to=None,
            number=number,
            instance_id=instance_id,
            body=f"""<d:Hello>
        {_match_body(camera)}
      </d:Hello>""",
        )

    def _bye(self, camera):
        instance_id, number = self._sequence(camera)
        return _envelope(
            action="http://schemas.xmlsoap.org/ws/2005/04/discovery/Bye",
            message_id=_uuid(),
            relates_to=None,
            number=number,
            instance_id=instance_id,
            body=f"""<d:Bye>
        <a:EndpointReference><a:Address>{camera.endpoint}</a:Address></a:EndpointReference>
      </d:Bye>""",
        )

    def _probe_match(self, camera, relates_to):
        instance_id, number = self._sequence(camera)
        return _envelope(
            action="http://schemas.xmlsoap.org/ws/2005/04/discovery/ProbeMatches",
            message_id=_uuid(),
            relates_to=relates_to,
            number=number,
            instance_id=instance_id,
            body=f"""<d:ProbeMatches>
        <d:ProbeMatch>
          {_match_body(camera)}
        </d:ProbeMatch>
      </d:ProbeMatches>""",
        )


def _match_body(camera):
    scopes = " ".join(
        [
            "onvif://www.onvif.org/type/Network_Video_Transmitter",
            "onvif://www.onvif.org/type/video_encoder",
            "onvif://www.onvif.org/Profile/Streaming",
            "onvif://www.onvif.org/Profile/S",
            "onvif://www.onvif.org/manufacturer/Browser2ONVIF",
            "onvif://www.onvif.org/hardware/Browser2ONVIF",
            f"onvif://www.onvif.org/name/{_scope_token(camera.name)}",
            f"onvif://www.onvif.org/MAC/{camera.mac.replace(':', '')}",
        ]
    )
    return f"""<a:EndpointReference><a:Address>{camera.endpoint}</a:Address></a:EndpointReference>
          <d:Types>dn:NetworkVideoTransmitter tds:Device</d:Types>
          <d:Scopes>{scopes}</d:Scopes>
          <d:XAddrs>{camera.device_xaddr}</d:XAddrs>
          <d:MetadataVersion>1</d:MetadataVersion>"""


def _scope_token(name):
    cleaned = "".join(ch if ch.isalnum() else "_" for ch in name).strip("_")
    return cleaned or "Camera"


def _acceptable_source(ip):
    """Answer only LAN-looking sources (private or link-local), never public addresses."""
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return address.version == 4 and (address.is_private or address.is_link_local) and not address.is_unspecified


def _is_probe(payload):
    """True only for a small, well-formed WS-Discovery Probe (not ProbeMatches or junk)."""
    if len(payload) > MAX_PROBE_BYTES or b"Probe" not in payload or b"ProbeMatches" in payload:
        return False
    if b"<!DOCTYPE" in payload or b"<!ENTITY" in payload:
        return False
    try:
        root = ElementTree.fromstring(payload)
    except ElementTree.ParseError:
        return False
    return any(element.tag.rsplit("}", 1)[-1] == "Probe" for element in root.iter())


def _message_id(payload):
    try:
        root = ElementTree.fromstring(payload)
    except ElementTree.ParseError:
        return None
    for element in root.iter():
        if element.tag.endswith("MessageID") and element.text:
            return element.text.strip()
    return None


def _envelope(action, message_id, relates_to, number, body, instance_id):
    relates = f"<a:RelatesTo>{relates_to}</a:RelatesTo>" if relates_to else ""
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
            xmlns:a="http://schemas.xmlsoap.org/ws/2004/08/addressing"
            xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery"
            xmlns:dn="http://www.onvif.org/ver10/network/wsdl"
            xmlns:tds="http://www.onvif.org/ver10/device/wsdl">
  <s:Header>
    <a:Action s:mustUnderstand="1">{action}</a:Action>
    <a:MessageID>urn:uuid:{message_id}</a:MessageID>
    {relates}
    <a:To s:mustUnderstand="1">http://schemas.xmlsoap.org/ws/2004/08/addressing/role/anonymous</a:To>
    <d:AppSequence InstanceId="{instance_id}" MessageNumber="{number}"/>
  </s:Header>
  <s:Body>
    {body}
  </s:Body>
</s:Envelope>"""
    return xml.encode()


def probe_packet():
    message_id = _uuid()
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
            xmlns:a="http://schemas.xmlsoap.org/ws/2004/08/addressing"
            xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery"
            xmlns:dn="http://www.onvif.org/ver10/network/wsdl">
  <s:Header>
    <a:Action s:mustUnderstand="1">http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</a:Action>
    <a:MessageID>urn:uuid:{message_id}</a:MessageID>
    <a:To s:mustUnderstand="1">urn:schemas-xmlsoap-org:ws:2005:04:discovery</a:To>
  </s:Header>
  <s:Body>
    <d:Probe>
      <d:Types>dn:NetworkVideoTransmitter</d:Types>
    </d:Probe>
  </s:Body>
</s:Envelope>"""
    return xml.encode()
