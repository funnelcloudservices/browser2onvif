"""ONVIF device and media services for one webpage camera."""

import contextvars
import re
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.etree import ElementTree
from xml.sax.saxutils import escape

import audio
import onvif_credentials
import platform_compat
import process_guard


WIDTH = 1280
HEIGHT = 720
FPS = 10  # default; each camera advertises its own real capture rate (see _fps)

MAX_BODY = 256 * 1024         # largest SOAP request we will read
REQUEST_TIMEOUT = 10          # seconds a client may stall on a socket
MAX_LOG_ENTRIES = 256         # bound on the "seen this client/action" table
ACTION_RE = re.compile(r"[A-Za-z][A-Za-z0-9]{0,63}")

_REQUEST_LOG = {}
_CURRENT_FPS = contextvars.ContextVar("onvif_fps", default=FPS)
_CURRENT_SIZE = contextvars.ContextVar("onvif_size", default=(WIDTH, HEIGHT))


def _fps():
    return _CURRENT_FPS.get()


def _size():
    """(width, height) of the camera answering this request (1280x720 unless the camera is configured otherwise)."""
    return _CURRENT_SIZE.get()


def _remember(key, window=300):
    """True when this key was not seen in the last `window` seconds. The table is bounded."""
    now = time.monotonic()
    if now - _REQUEST_LOG.get(key, -window - 1) < window:
        return False
    if len(_REQUEST_LOG) >= MAX_LOG_ENTRIES:
        oldest = sorted(_REQUEST_LOG, key=_REQUEST_LOG.get)[: MAX_LOG_ENTRIES // 2]
        for stale in oldest:
            _REQUEST_LOG.pop(stale, None)
    _REQUEST_LOG[key] = now
    return True


def _log_request(log, client, action):
    """Record each client and action, then stay quiet for five minutes."""
    if _remember((client, action)):
        log(f"ONVIF {client} asked for {action}.")


MEDIA_ACTIONS = {
    "GetProfiles",
    "GetProfile",
    "GetVideoSources",
    "GetVideoSourceConfigurations",
    "GetVideoSourceConfiguration",
    "GetVideoEncoderConfigurations",
    "GetVideoEncoderConfiguration",
    "GetVideoEncoderConfigurationOptions",
    "GetCompatibleVideoEncoderConfigurations",
    "GetCompatibleVideoSourceConfigurations",
    "GetStreamUri",
    "GetSnapshotUri",
    "GetOSDOptions",
    "GetOSDs",
    "GetAudioSources",
    "GetAudioEncoderConfigurations",
    "GetAudioEncoderConfiguration",
    "GetAudioSourceConfigurations",
    "GetAudioSourceConfiguration",
    "GetCompatibleAudioEncoderConfigurations",
    "GetCompatibleAudioSourceConfigurations",
    "GetAudioEncoderConfigurationOptions",
    "GetAudioOutputs",
    "SetAudioEncoderConfiguration",
    "AddAudioEncoderConfiguration",
    "AddAudioSourceConfiguration",
    "SetVideoEncoderConfiguration",
    "SetVideoSourceConfiguration",
    "AddVideoEncoderConfiguration",
    "AddVideoSourceConfiguration",
}


class _OnvifHTTPServer(ThreadingHTTPServer):
    """SO_REUSEADDR on macOS / Linux, SO_EXCLUSIVEADDRUSE on Windows (see process_guard)."""
    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self):
        process_guard.prepare_listen_socket(self.socket)
        super().server_bind()


class OnvifServer:
    def __init__(self, camera, log):
        self.camera = camera
        self.log = log
        self.httpd = None
        self.thread = None

    def start(self, should_stop=None):
        server = _OnvifHTTPServer((platform_compat.server_bind_ip(self.camera.advertised_ip), self.camera.onvif_port),
                                  Handler, bind_and_activate=False)
        try:
            process_guard.bind_with_retry(server.server_bind, should_stop=should_stop)
            server.server_activate()
        except OSError:
            server.server_close()
            raise
        server.camera = self.camera
        server.log = self.log
        self.httpd = server
        self.thread = threading.Thread(
            target=server.serve_forever, name=f"onvif-{self.camera.onvif_port}", daemon=True
        )
        self.thread.start()

    def stop(self):
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None
        if self.thread is not None:
            self.thread.join(timeout=2)
            self.thread = None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = REQUEST_TIMEOUT

    def log_message(self, fmt, *args):
        return

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/snapshot.jpg", "/onvif/snapshot.jpg", "/", "/onvif/device_service"):
            if not self._http_authorized():
                return
        if path in ("/snapshot.jpg", "/onvif/snapshot.jpg"):
            payload = self.server.camera.latest_jpeg or _blank_jpeg()
            self._bytes(200, "image/jpeg", payload)
            return
        if path in ("/", "/onvif/device_service"):
            text = (
                f"{self.server.camera.name}\n"
                f"ONVIF {self.server.camera.device_xaddr}\n"
                f"RTSP {self.server.camera.rtsp_url}\n"
            )
            self._bytes(200, "text/plain; charset=utf-8", text.encode())
            return
        self._bytes(404, "text/plain", b"not found")

    def do_POST(self):
        self.close_connection = True
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            length = -1
        if length < 0:
            self._soap(400, _fault("Invalid Content-Length."))
            return
        if length > MAX_BODY:
            self._soap(413, _fault("The request is too large."))
            return
        try:
            body = self.rfile.read(length) if length else b""
        except OSError:
            return  # the client stalled or went away
        action = _action_name(self.headers.get("Content-Type", ""), body)
        if not action:
            self._soap(500, _fault("The request had no ONVIF action."))
            return
        client = self.client_address[0] if self.client_address else ""
        _log_request(self.server.log, client, action)
        if not self._soap_authorized(client, action, body):
            return
        try:
            _CURRENT_FPS.set(int(getattr(self.server.camera, "fps", FPS) or FPS))
            _CURRENT_SIZE.set((int(getattr(self.server.camera, "width", WIDTH) or WIDTH),
                               int(getattr(self.server.camera, "height", HEIGHT) or HEIGHT)))
            payload = _respond(action, self.server.camera)
        except Exception as error:
            self.server.log(f"ONVIF {client} {action} failed: {error}")
            self._soap(500, _fault("The camera could not answer that request."))
            return
        if payload is None:
            # An HTTP 500 here makes Protect drop the camera during discovery.
            # Answer with an empty success and keep a record of the gap.
            if _remember((client, "missing", action)):
                self.server.log(f"ONVIF {client} asked for {action}, which this app does not implement.")
            namespace = "trt" if action in MEDIA_ACTIONS else "tds"
            self._soap(200, _envelope(f"<{namespace}:{escape(action)}Response/>"))
            return
        self._soap(200, payload)

    def _http_authorized(self):
        """GET endpoints (snapshot, info page): HTTP Basic, and only enforced when auth is required."""
        credentials = onvif_credentials.CURRENT.snapshot()
        outcome = onvif_credentials.verify(self.headers, b"", credentials)
        client = self.client_address[0] if self.client_address else ""
        verdict = onvif_credentials.decide("", outcome, credentials[2])
        if verdict == "deny":
            self._unauthorized(client, "snapshot", http_only=True)
            return False
        if verdict == "allow-mismatch":
            _note_mismatch(self.server.log, client)
        return True

    def _soap_authorized(self, client, action, body):
        credentials = onvif_credentials.CURRENT.snapshot()
        outcome = onvif_credentials.verify(self.headers, body, credentials)
        name = action[: -len("Request")] if action.endswith("Request") and action != "Request" else action
        verdict = onvif_credentials.decide(name, outcome, credentials[2])
        if verdict == "deny":
            self._unauthorized(client, name)
            return False
        if verdict == "allow-mismatch":
            _note_mismatch(self.server.log, client)
        return True

    def _unauthorized(self, client, action, http_only=False):
        if _remember((client, "denied", action)):
            self.server.log(f"ONVIF {client} was refused {action}: authentication is required (ONVIF credentials missing or wrong).")
        headers = {"WWW-Authenticate": 'Basic realm="Browser2ONVIF"'}
        if http_only:
            self._bytes(401, "text/plain", b"authentication required", headers)
        else:
            self._soap(401, _not_authorized_fault(), headers)

    def _soap(self, code, payload, headers=None):
        self._bytes(code, "application/soap+xml; charset=utf-8", payload, headers)

    def _bytes(self, code, content_type, payload, headers=None):
        if isinstance(payload, str):
            payload = payload.encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)


def _action_name(content_type, body):
    """The requested ONVIF action, or "" when missing or not a plain identifier."""
    marker = "action="
    lower = content_type.lower()
    if marker in lower:
        start = lower.index(marker) + len(marker)
        token = content_type[start:].strip().strip('"').split(";")[0].strip('"')
        if token:
            return _valid_action(token.rstrip("/").split("/")[-1])
    if not body:
        return ""
    head = body[:4096].upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in body.upper():
        return ""
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError:
        return ""
    for element in root.iter():
        if element.tag.endswith("Body"):
            for child in list(element):
                return _valid_action(child.tag.split("}")[-1])
    return ""


def _valid_action(name):
    return name if ACTION_RE.fullmatch(name or "") else ""


def _respond(action, camera):
    builders = {
        "GetSystemDateAndTime": _date_time,
        "GetDeviceInformation": lambda: _device_info(camera),
        "GetCapabilities": lambda: _capabilities(camera),
        "GetServices": lambda: _services(camera),
        "GetServiceCapabilities": _service_capabilities,
        "GetScopes": lambda: _scopes(camera),
        "GetNetworkInterfaces": lambda: _interfaces(camera),
        "GetDNS": _dns,
        "GetNTP": _ntp,
        "GetHostname": lambda: _hostname(camera),
        "GetDiscoveryMode": _discovery_mode,
        "GetUsers": _users,
        "GetWsdlUrl": _wsdl,
        "GetRelayOutputs": _relays,
        "SystemReboot": _reboot,
        "GetProfiles": lambda: _profiles(False, camera),
        "GetProfile": lambda: _profiles(True, camera),
        "GetVideoSources": _video_sources,
        "GetVideoSourceConfigurations": _video_source_configs,
        "GetVideoSourceConfiguration": _video_source_configs,
        "GetVideoEncoderConfigurations": _encoder_configs,
        "GetVideoEncoderConfiguration": _encoder_configs,
        "GetVideoEncoderConfigurationOptions": _encoder_options,
        "GetCompatibleVideoEncoderConfigurations": _encoder_configs,
        "GetCompatibleVideoSourceConfigurations": _video_source_configs,
        "GetStreamUri": lambda: _stream_uri(camera),
        "GetSnapshotUri": lambda: _snapshot_uri(camera),
        "GetOSDOptions": _osd_options,
        "GetOSDs": _osds,
        "GetAudioSources": lambda: _audio_sources(camera),
        "GetAudioSourceConfigurations": lambda: _audio_list(camera, "GetAudioSourceConfigurations", _audio_source_config),
        "GetAudioSourceConfiguration": lambda: _audio_single(camera, "GetAudioSourceConfiguration", _audio_source_config),
        "GetCompatibleAudioSourceConfigurations": lambda: _audio_list(camera, "GetCompatibleAudioSourceConfigurations",
                                                                      _audio_source_config),
        "GetAudioEncoderConfigurations": lambda: _audio_list(camera, "GetAudioEncoderConfigurations", _audio_encoder_config),
        "GetAudioEncoderConfiguration": lambda: _audio_single(camera, "GetAudioEncoderConfiguration", _audio_encoder_config),
        "GetCompatibleAudioEncoderConfigurations": lambda: _audio_list(camera, "GetCompatibleAudioEncoderConfigurations",
                                                                       _audio_encoder_config),
        "GetAudioEncoderConfigurationOptions": lambda: _audio_encoder_options(camera),
        "GetAudioOutputs": _empty_media("GetAudioOutputs"),
    }
    if action not in builders and action.endswith("Request"):
        # Protect sends GetServicesRequest. The handlers are named GetServices.
        action = action[: -len("Request")]
    if action in builders:
        return _envelope(builders[action]())
    if action.startswith("Set") or action.startswith("Add") or action.startswith("Create") or action.startswith("Delete"):
        namespace = "trt" if action in MEDIA_ACTIONS else "tds"
        return _envelope(f"<{namespace}:{escape(action)}Response/>")
    return None


def _envelope(body):
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
            xmlns:tt="http://www.onvif.org/ver10/schema"
            xmlns:tds="http://www.onvif.org/ver10/device/wsdl"
            xmlns:trt="http://www.onvif.org/ver10/media/wsdl">
  <s:Body>
    {body}
  </s:Body>
</s:Envelope>"""
    return xml.encode()


def _fault(text):
    safe = (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    return _envelope(
        f"""<s:Fault>
      <s:Code><s:Value>s:Sender</s:Value></s:Code>
      <s:Reason><s:Text xml:lang="en">{safe}</s:Text></s:Reason>
    </s:Fault>"""
    )


def _note_mismatch(log, client):
    """Credentials that do not match are only logged while "Require ONVIF authentication" is off."""
    if _remember((client, "credential-mismatch")):
        log(
            f"ONVIF {client} sent a user name or password that does not match Settings \u2192 ONVIF Camera Credentials. "
            "It was allowed because Require ONVIF authentication is off; it would be refused if that is turned on."
        )


def _not_authorized_fault():
    return _envelope(
        """<s:Fault>
      <s:Code><s:Value>s:Sender</s:Value><s:Subcode><s:Value xmlns:ter="http://www.onvif.org/ver10/error">ter:NotAuthorized</s:Value></s:Subcode></s:Code>
      <s:Reason><s:Text xml:lang="en">Sender not authorized</s:Text></s:Reason>
    </s:Fault>"""
    )


def _date_time():
    now = datetime.now(timezone.utc)
    local = datetime.now().astimezone()
    return f"""<tds:GetSystemDateAndTimeResponse>
      <tds:SystemDateAndTime>
        <tt:DateTimeType>NTP</tt:DateTimeType>
        <tt:DaylightSavings>{"true" if local.dst() else "false"}</tt:DaylightSavings>
        <tt:TimeZone><tt:TZ>UTC{local.strftime("%z")[:3]}:{local.strftime("%z")[3:]}</tt:TZ></tt:TimeZone>
        <tt:UTCDateTime>
          <tt:Time><tt:Hour>{now.hour}</tt:Hour><tt:Minute>{now.minute}</tt:Minute><tt:Second>{now.second}</tt:Second></tt:Time>
          <tt:Date><tt:Year>{now.year}</tt:Year><tt:Month>{now.month}</tt:Month><tt:Day>{now.day}</tt:Day></tt:Date>
        </tt:UTCDateTime>
      </tds:SystemDateAndTime>
    </tds:GetSystemDateAndTimeResponse>"""


MODEL_NAMES = {"webpage": "Webpage Camera", "window": "App Window Camera", "display": "Display Camera"}


def model_name(camera):
    """ONVIF Model per source type, so NVRs tell webpage, app window and display cameras apart."""
    return MODEL_NAMES.get(getattr(camera, "source_type", "webpage"), "Webpage Camera")


def _device_info(camera):
    return f"""<tds:GetDeviceInformationResponse>
      <tds:Manufacturer>Browser2ONVIF</tds:Manufacturer>
      <tds:Model>{model_name(camera)}</tds:Model>
      <tds:FirmwareVersion>1.0</tds:FirmwareVersion>
      <tds:SerialNumber>{camera.serial}</tds:SerialNumber>
      <tds:HardwareId>{camera.mac}</tds:HardwareId>
    </tds:GetDeviceInformationResponse>"""


def _capabilities(camera):
    device = camera.device_xaddr
    media = camera.media_xaddr
    return f"""<tds:GetCapabilitiesResponse>
      <tds:Capabilities>
        <tt:Device>
          <tt:XAddr>{device}</tt:XAddr>
          <tt:Network>
            <tt:IPFilter>false</tt:IPFilter>
            <tt:ZeroConfiguration>false</tt:ZeroConfiguration>
            <tt:IPVersion6>false</tt:IPVersion6>
            <tt:DynDNS>false</tt:DynDNS>
          </tt:Network>
          <tt:System>
            <tt:DiscoveryResolve>false</tt:DiscoveryResolve>
            <tt:DiscoveryBye>true</tt:DiscoveryBye>
            <tt:RemoteDiscovery>true</tt:RemoteDiscovery>
            <tt:SystemBackup>false</tt:SystemBackup>
            <tt:SystemLogging>false</tt:SystemLogging>
            <tt:FirmwareUpgrade>false</tt:FirmwareUpgrade>
            <tt:SupportedVersions><tt:Major>2</tt:Major><tt:Minor>40</tt:Minor></tt:SupportedVersions>
          </tt:System>
        </tt:Device>
        <tt:Media>
          <tt:XAddr>{media}</tt:XAddr>
          <tt:StreamingCapabilities>
            <tt:RTPMulticast>false</tt:RTPMulticast>
            <tt:RTP_TCP>true</tt:RTP_TCP>
            <tt:RTP_RTSP_TCP>true</tt:RTP_RTSP_TCP>
          </tt:StreamingCapabilities>
        </tt:Media>
      </tds:Capabilities>
    </tds:GetCapabilitiesResponse>"""


def _services(camera):
    return f"""<tds:GetServicesResponse>
      <tds:Service>
        <tds:Namespace>http://www.onvif.org/ver10/device/wsdl</tds:Namespace>
        <tds:XAddr>{camera.device_xaddr}</tds:XAddr>
        <tds:Version><tt:Major>2</tt:Major><tt:Minor>40</tt:Minor></tds:Version>
      </tds:Service>
      <tds:Service>
        <tds:Namespace>http://www.onvif.org/ver10/media/wsdl</tds:Namespace>
        <tds:XAddr>{camera.media_xaddr}</tds:XAddr>
        <tds:Version><tt:Major>2</tt:Major><tt:Minor>40</tt:Minor></tds:Version>
      </tds:Service>
    </tds:GetServicesResponse>"""


def _service_capabilities():
    return """<tds:GetServiceCapabilitiesResponse>
      <tds:Capabilities><tds:Network IPFilter="false" ZeroConfiguration="false" IPVersion6="false" DynDNS="false"/></tds:Capabilities>
    </tds:GetServiceCapabilitiesResponse>"""


def _scopes(camera):
    name = "".join(ch if ch.isalnum() else "_" for ch in camera.name) or "Camera"
    values = [
        "onvif://www.onvif.org/type/Network_Video_Transmitter",
        "onvif://www.onvif.org/Profile/Streaming",
        "onvif://www.onvif.org/Profile/S",
        "onvif://www.onvif.org/manufacturer/Browser2ONVIF",
        "onvif://www.onvif.org/hardware/Browser2ONVIF",
        f"onvif://www.onvif.org/name/{name}",
        f"onvif://www.onvif.org/MAC/{camera.mac.replace(':', '')}",
    ]
    items = "\n".join(f"<tds:Scopes><tt:ScopeDef>Fixed</tt:ScopeDef><tt:ScopeItem>{item}</tt:ScopeItem></tds:Scopes>" for item in values)
    return f"<tds:GetScopesResponse>{items}</tds:GetScopesResponse>"


def _interfaces(camera):
    return f"""<tds:GetNetworkInterfacesResponse>
      <tds:NetworkInterfaces token="eth0">
        <tt:Enabled>true</tt:Enabled>
        <tt:Info><tt:Name>en0</tt:Name><tt:HwAddress>{camera.mac}</tt:HwAddress></tt:Info>
        <tt:IPv4>
          <tt:Enabled>true</tt:Enabled>
          <tt:Config>
            <tt:Manual><tt:Address>{camera.advertised_ip}</tt:Address><tt:PrefixLength>{camera.prefix}</tt:PrefixLength></tt:Manual>
            <tt:DHCP>false</tt:DHCP>
          </tt:Config>
        </tt:IPv4>
      </tds:NetworkInterfaces>
    </tds:GetNetworkInterfacesResponse>"""


def _dns():
    return """<tds:GetDNSResponse><tds:DNSInformation><tt:FromDHCP>true</tt:FromDHCP></tds:DNSInformation></tds:GetDNSResponse>"""


def _ntp():
    return """<tds:GetNTPResponse><tds:NTPInformation><tt:FromDHCP>true</tt:FromDHCP></tds:NTPInformation></tds:GetNTPResponse>"""


def _hostname(camera):
    return f"""<tds:GetHostnameResponse><tds:HostnameInformation><tt:FromDHCP>false</tt:FromDHCP><tt:Name>{camera.serial}</tt:Name></tds:HostnameInformation></tds:GetHostnameResponse>"""


def _discovery_mode():
    return """<tds:GetDiscoveryModeResponse><tds:DiscoveryMode>Discoverable</tds:DiscoveryMode></tds:GetDiscoveryModeResponse>"""


def _users():
    name = escape(onvif_credentials.CURRENT.snapshot()[0])
    return f"""<tds:GetUsersResponse><tds:User><tt:Username>{name}</tt:Username><tt:UserLevel>Administrator</tt:UserLevel></tds:User></tds:GetUsersResponse>"""


def _wsdl():
    return """<tds:GetWsdlUrlResponse><tds:WsdlUrl>http://www.onvif.org/onvif/ver10/device/wsdl/devicemgmt.wsdl</tds:WsdlUrl></tds:GetWsdlUrlResponse>"""


def _relays():
    return """<tds:GetRelayOutputsResponse/>"""


def _reboot():
    return """<tds:SystemRebootResponse><tds:Message>Browser2ONVIF stays running.</tds:Message></tds:SystemRebootResponse>"""


def _profiles(single=False, camera=None):
    response = "GetProfileResponse" if single else "GetProfilesResponse"
    item = "Profile" if single else "Profiles"
    has_audio = _has_audio(camera)
    # ONVIF Profile element order: VideoSource, AudioSource, VideoEncoder, AudioEncoder.
    return f"""<trt:{response}>
      <trt:{item} token="profile_1" fixed="true">
        <tt:Name>Main</tt:Name>
        {_source_config()}
        {_audio_source_config() if has_audio else ""}
        {_encoder_config()}
        {_audio_encoder_config() if has_audio else ""}
      </trt:{item}>
    </trt:{response}>"""


# ---- optional audio (camera "audio": true and supported on this computer; see audio.py) ----
def _has_audio(camera):
    return bool(getattr(camera, "audio_on", False))


def _audio_sources(camera):
    if not _has_audio(camera):
        return "<trt:GetAudioSourcesResponse/>"
    return f"""<trt:GetAudioSourcesResponse>
      <trt:AudioSources token="asrc_1"><tt:Channels>{audio.CHANNELS}</tt:Channels></trt:AudioSources>
    </trt:GetAudioSourcesResponse>"""


def _audio_list(camera, name, build):
    if not _has_audio(camera):
        return f"<trt:{name}Response/>"
    return f"<trt:{name}Response>{build('Configurations')}</trt:{name}Response>"


def _audio_single(camera, name, build):
    if not _has_audio(camera):
        return f"<trt:{name}Response/>"
    return f"<trt:{name}Response>{build('Configuration')}</trt:{name}Response>"


def _audio_source_config(tag=None):
    element = f"trt:{tag}" if tag else "tt:AudioSourceConfiguration"
    return f"""<{element} token="asrc_cfg_1">
          <tt:Name>Page audio</tt:Name>
          <tt:UseCount>1</tt:UseCount>
          <tt:SourceToken>asrc_1</tt:SourceToken>
        </{element}>"""


def _audio_encoder_config(tag=None):
    element = f"trt:{tag}" if tag else "tt:AudioEncoderConfiguration"
    return f"""<{element} token="aenc_1">
          <tt:Name>AAC</tt:Name>
          <tt:UseCount>1</tt:UseCount>
          <tt:Encoding>AAC</tt:Encoding>
          <tt:Bitrate>{audio.BITRATE_KBPS}</tt:Bitrate>
          <tt:SampleRate>{audio.SAMPLE_RATE // 1000}</tt:SampleRate>
          <tt:Multicast>
            <tt:Address><tt:Type>IPv4</tt:Type><tt:IPv4Address>0.0.0.0</tt:IPv4Address></tt:Address>
            <tt:Port>0</tt:Port><tt:TTL>1</tt:TTL><tt:AutoStart>false</tt:AutoStart>
          </tt:Multicast>
          <tt:SessionTimeout>PT60S</tt:SessionTimeout>
        </{element}>"""


def _audio_encoder_options(camera):
    if not _has_audio(camera):
        return "<trt:GetAudioEncoderConfigurationOptionsResponse/>"
    return f"""<trt:GetAudioEncoderConfigurationOptionsResponse>
      <trt:Options>
        <tt:Options>
          <tt:Encoding>AAC</tt:Encoding>
          <tt:BitrateList><tt:Items>{audio.BITRATE_KBPS}</tt:Items></tt:BitrateList>
          <tt:SampleRateList><tt:Items>{audio.SAMPLE_RATE // 1000}</tt:Items></tt:SampleRateList>
        </tt:Options>
      </trt:Options>
    </trt:GetAudioEncoderConfigurationOptionsResponse>"""


def _video_sources():
    return f"""<trt:GetVideoSourcesResponse>
      <trt:VideoSources token="src_1">
        <tt:Framerate>{_fps()}</tt:Framerate>
        <tt:Resolution><tt:Width>{_size()[0]}</tt:Width><tt:Height>{_size()[1]}</tt:Height></tt:Resolution>
      </trt:VideoSources>
    </trt:GetVideoSourcesResponse>"""


def _video_source_configs():
    return f"<trt:GetVideoSourceConfigurationsResponse>{_source_config()}</trt:GetVideoSourceConfigurationsResponse>"


def _encoder_configs():
    return f"<trt:GetVideoEncoderConfigurationsResponse>{_encoder_config()}</trt:GetVideoEncoderConfigurationsResponse>"


def _encoder_options():
    return f"""<trt:GetVideoEncoderConfigurationOptionsResponse>
      <trt:Options>
        <tt:QualityRange><tt:Min>1</tt:Min><tt:Max>5</tt:Max></tt:QualityRange>
        <tt:H264>
          <tt:ResolutionsAvailable><tt:Width>{_size()[0]}</tt:Width><tt:Height>{_size()[1]}</tt:Height></tt:ResolutionsAvailable>
          <tt:GovLengthRange><tt:Min>1</tt:Min><tt:Max>60</tt:Max></tt:GovLengthRange>
          <tt:FrameRateRange><tt:Min>1</tt:Min><tt:Max>30</tt:Max></tt:FrameRateRange>
          <tt:EncodingIntervalRange><tt:Min>1</tt:Min><tt:Max>1</tt:Max></tt:EncodingIntervalRange>
          <tt:H264ProfilesSupported>Baseline</tt:H264ProfilesSupported>
        </tt:H264>
      </trt:Options>
    </trt:GetVideoEncoderConfigurationOptionsResponse>"""


def _source_config():
    return f"""<tt:VideoSourceConfiguration token="vsrc_1">
          <tt:Name>Webpage</tt:Name>
          <tt:UseCount>1</tt:UseCount>
          <tt:SourceToken>src_1</tt:SourceToken>
          <tt:Bounds x="0" y="0" width="{_size()[0]}" height="{_size()[1]}"/>
        </tt:VideoSourceConfiguration>"""


def _encoder_config():
    return f"""<tt:VideoEncoderConfiguration token="venc_1">
          <tt:Name>H264</tt:Name>
          <tt:UseCount>1</tt:UseCount>
          <tt:Encoding>H264</tt:Encoding>
          <tt:Resolution><tt:Width>{_size()[0]}</tt:Width><tt:Height>{_size()[1]}</tt:Height></tt:Resolution>
          <tt:Quality>4</tt:Quality>
          <tt:RateControl>
            <tt:FrameRateLimit>{_fps()}</tt:FrameRateLimit>
            <tt:EncodingInterval>1</tt:EncodingInterval>
            <tt:BitrateLimit>2500</tt:BitrateLimit>
          </tt:RateControl>
          <tt:H264><tt:GovLength>8</tt:GovLength><tt:H264Profile>Baseline</tt:H264Profile></tt:H264>
          <tt:Multicast>
            <tt:Address><tt:Type>IPv4</tt:Type><tt:IPv4Address>0.0.0.0</tt:IPv4Address></tt:Address>
            <tt:Port>0</tt:Port><tt:TTL>1</tt:TTL><tt:AutoStart>false</tt:AutoStart>
          </tt:Multicast>
          <tt:SessionTimeout>PT60S</tt:SessionTimeout>
        </tt:VideoEncoderConfiguration>"""


def _stream_uri(camera):
    return f"""<trt:GetStreamUriResponse>
      <trt:MediaUri>
        <tt:Uri>{camera.rtsp_url}</tt:Uri>
        <tt:InvalidAfterConnect>false</tt:InvalidAfterConnect>
        <tt:InvalidAfterReboot>false</tt:InvalidAfterReboot>
        <tt:Timeout>PT60S</tt:Timeout>
      </trt:MediaUri>
    </trt:GetStreamUriResponse>"""


def _snapshot_uri(camera):
    return f"""<trt:GetSnapshotUriResponse>
      <trt:MediaUri>
        <tt:Uri>http://{camera.advertised_ip}:{camera.onvif_port}/snapshot.jpg</tt:Uri>
        <tt:InvalidAfterConnect>false</tt:InvalidAfterConnect>
        <tt:InvalidAfterReboot>false</tt:InvalidAfterReboot>
        <tt:Timeout>PT60S</tt:Timeout>
      </trt:MediaUri>
    </trt:GetSnapshotUriResponse>"""


def _osd_options():
    return """<trt:GetOSDOptionsResponse><trt:OSDOptions/></trt:GetOSDOptionsResponse>"""


def _osds():
    return """<trt:GetOSDsResponse/>"""


def _empty_media(name):
    def build():
        return f"<trt:{name}Response/>"

    return build


def _blank_jpeg():
    # 1x1 black JPEG.
    return bytes.fromhex(
        "ffd8ffe000104a46494600010100000100010000ffdb004300080606070605080707070909080a0c140d0c0b0b0c1912130f141d1a1f1e1d1a1c1c20242e2720222c231c1c2837292c30313434341f27393d38323c2e333432ffc0000b080001000101011100ffc4001f0000010501010101010100000000000000000102030405060708090a0bffc400b5100002010303020403050504040000017d01020300041105122131410613516107227114328191a1082342b1c11552d1f02433627282090a161718191a25262728292a3435363738393a434445464748494a535455565758595a636465666768696a737475767778797a838485868788898a92939495969798999aa2a3a4a5a6a7a8a9aab2b3b4b5b6b7b8b9bac2c3c4c5c6c7c8c9cad2d3d4d5d6d7d8d9dae1e2e3e4e5e6e7e8e9eaf1f2f3f4f5f6f7f8f9faffda00080001000100003f00fb7f1fffd9"
    )
