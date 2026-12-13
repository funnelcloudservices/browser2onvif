#!/usr/bin/env python3
"""Optional per-camera audio (audio.py): settings + backward compatibility, ffmpeg / Chrome commands with audio on and
off, ONVIF audio configs, the RTSP audio track (SDP, SETUP track2, RTP/AAC, RTCP), ADTS parsing, and the
capture-failure fallback (video keeps going). Uses fakes; the PulseAudio test runs only where pulseaudio exists.

    python3 tests/test_audio.py
"""
import json, os, shutil, socket, struct, subprocess, sys, tempfile, threading, time, types, unittest
from xml.etree import ElementTree

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
os.environ["HOME"] = tempfile.mkdtemp(prefix="b2o-audio-test-")
os.environ["B2O_DATA_DIR"] = os.path.join(os.environ["HOME"], "data")
sys.path[:0] = [ROOT]

import audio, camera, onvif_server, platform_compat, rtsp_server  # noqa: E402


def adts(payload, rate_index=3, channels=1, crc=False):
    length = len(payload) + (9 if crc else 7)
    header = bytes([0xFF, 0xF0 | (0 if crc else 1), (1 << 6) | (rate_index << 2) | (channels >> 2),
                    ((channels & 3) << 6) | (length >> 11), (length >> 3) & 0xFF, ((length & 7) << 5) | 0x1F, 0xFC])
    return header + (b"\x00\x00" if crc else b"") + payload


def spec(**extra):
    base = {"id": "11111111-2222-3333-4444-555555555555", "name": "Scanner", "url": "https://example.com/scanner"}
    base.update(extra)
    return base


class FakePopen:
    calls = []

    def __init__(self, command, **kwargs):
        FakePopen.calls.append((command, kwargs))
        self.args, self.kwargs = command, kwargs
        self.pid = 4242
        self.stdin = self.stdout = self.stderr = None

    def poll(self):
        return None


class Settings(unittest.TestCase):
    def test_defaults_off(self):
        self.assertFalse(audio.enabled(spec()))
        self.assertFalse(audio.enabled({}))
        self.assertFalse(audio.enabled(spec(audio="yes")))   # only a real true turns it on
        self.assertEqual(audio.gain_db(spec()), 0)
        self.assertEqual(audio.gain_db(spec(audio_gain_db=99)), audio.GAIN_MAX_DB)
        self.assertEqual(audio.gain_db(spec(audio_gain_db="junk")), 0)

    def test_clean_settings(self):
        self.assertEqual(audio.clean_settings({}), {})
        self.assertEqual(audio.clean_settings({"audio": False, "audio_gain_db": 6}), {})
        self.assertEqual(audio.clean_settings({"audio": True}), {"audio": True})
        self.assertEqual(audio.clean_settings({"audio": True, "audio_gain_db": "6"}), {"audio": True, "audio_gain_db": 6})
        with self.assertRaises(ValueError):
            audio.clean_settings({"audio": True, "audio_gain_db": 40})
        with self.assertRaises(ValueError):
            audio.clean_settings({"audio": True, "audio_gain_db": "loud"})

    def test_ui_spec_backward_compatible(self):
        import ui_server
        body = {"name": "Scanner", "url": "https://example.com/scanner", "headless": False}
        plain = ui_server.Controller.clean_spec(body, "abc")
        self.assertFalse(any(key.startswith("audio") for key in plain), plain)
        on = ui_server.Controller.clean_spec(dict(body, audio=True, audio_gain_db=3), "abc")
        self.assertEqual((on["audio"], on["audio_gain_db"]), (True, 3))
        self.assertTrue(ui_server.Controller.stream_only_change(plain, on), "audio applies with a restart, no stop needed")

    def test_loading_old_cameras_json_does_not_rewrite_it(self):
        import app_core
        path = app_core.config_path() if hasattr(app_core, "config_path") else None
        if not path:
            self.skipTest("app_core has no config_path()")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        old = {"cameras": [spec(headless=True)]}
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(old, handle)
        before = open(path, "rb").read()
        config = app_core.load_config()
        self.assertEqual(open(path, "rb").read(), before, "load must not rewrite cameras.json")
        runtime = camera.CameraRuntime(config["cameras"][0], lambda *_: None)
        self.assertFalse(runtime.audio_wanted)
        self.assertEqual(runtime.audio_state, "off")


class Commands(unittest.TestCase):
    def test_encoder_command(self):
        cmd = audio.encoder_command("/ff", 0)
        self.assertIn("aac", cmd)
        self.assertEqual(cmd[cmd.index("-f", cmd.index("-c:a")) + 1], "adts")
        self.assertNotIn("-af", cmd)
        self.assertEqual(cmd[cmd.index("-ac", cmd.index("pipe:0")) + 1], str(audio.CHANNELS))
        boosted = audio.encoder_command("/ff", 6)
        self.assertEqual(boosted[boosted.index("-af") + 1], "volume=6dB")

    def test_capture_commands(self):
        mac = audio.mac_capture_command("/app/b2o-screencap", 777)
        self.assertEqual(mac[:3], ["/app/b2o-screencap", "--capture-audio-pid", "777"])
        self.assertIn("--exit-on-stdin-eof", mac)
        sink = audio.sink_name("11111111-2222-3333")
        self.assertTrue(sink.startswith("b2o_") and sink.replace("_", "").isalnum())
        self.assertIn(sink + ".monitor", audio.pulse_capture_command(sink))

    def _video_command(self, audio_on):
        runtime = camera.CameraRuntime(spec(audio=audio_on, headless=True), lambda *_: None)
        real_pick, real_popen = camera.pick_encoder, camera.subprocess.Popen
        camera.pick_encoder = lambda binary: "libx264"
        camera.subprocess.Popen = FakePopen
        try:
            proc = runtime._start_ffmpeg("/ff")
        finally:
            camera.pick_encoder, camera.subprocess.Popen = real_pick, real_popen
        return proc.args

    def test_video_ffmpeg_never_changes(self):
        off, on = self._video_command(False), self._video_command(True)
        self.assertIn("-an", off)
        self.assertEqual(off, on, "audio has its own encoder; the video command is identical either way")

    def _chrome(self, audio_on, sink_env):
        runtime = camera.CameraRuntime(spec(audio=audio_on, headless=True), lambda *_: None)
        runtime.audio_on = audio_on
        runtime.cdp_port = 9333
        runtime._prepare_audio_sink = lambda: sink_env
        FakePopen.calls = []
        saved = (camera.subprocess.Popen, camera.platform_compat.linux_runtime, camera.platform_compat.is_docker,
                 camera._cleanup_stale_profile_chrome, camera.time.sleep, camera.time.monotonic)
        clock = iter(range(0, 1000))
        camera.subprocess.Popen = FakePopen
        camera.platform_compat.linux_runtime = lambda: True
        camera.platform_compat.is_docker = lambda: True
        camera._cleanup_stale_profile_chrome = lambda *a, **k: None
        camera.time.sleep = lambda s: None
        camera.time.monotonic = lambda: float(next(clock))
        try:
            runtime._start_chrome("/usr/bin/chromium")
        finally:
            (camera.subprocess.Popen, camera.platform_compat.linux_runtime, camera.platform_compat.is_docker,
             camera._cleanup_stale_profile_chrome, camera.time.sleep, camera.time.monotonic) = saved
        return FakePopen.calls[-1]

    def test_chrome_muted_unless_audio(self):
        command, kwargs = self._chrome(False, None)
        self.assertIn("--mute-audio", command)
        self.assertNotIn("env", kwargs)
        command, kwargs = self._chrome(True, {"PULSE_SINK": "b2o_x", "PULSE_SERVER": "unix:/x"})
        self.assertNotIn("--mute-audio", command)
        self.assertEqual(kwargs["env"]["PULSE_SINK"], "b2o_x")
        command, kwargs = self._chrome(True, None)   # sink failed: stay muted, video as before
        self.assertIn("--mute-audio", command)

    def test_supported(self):
        saved = (audio.platform_compat.is_windows, audio.platform_compat.linux_runtime)
        try:
            audio.platform_compat.is_windows, audio.platform_compat.linux_runtime = (lambda: True), (lambda: False)
            ok, reason = audio.supported("webpage")
            self.assertFalse(ok)
            self.assertIn("Windows", reason)
            audio.platform_compat.is_windows, audio.platform_compat.linux_runtime = (lambda: False), (lambda: True)
            self.assertEqual(audio.supported("webpage", which=lambda n: "/usr/bin/" + n), (True, ""))
            self.assertFalse(audio.supported("webpage", which=lambda n: None)[0])
            self.assertFalse(audio.supported("window", which=lambda n: "/x")[0])
        finally:
            audio.platform_compat.is_windows, audio.platform_compat.linux_runtime = saved


class Onvif(unittest.TestCase):
    def cam(self, audio_on):
        return types.SimpleNamespace(audio_on=audio_on, rtsp_url="rtsp://192.168.1.50:8600/live",
                                     advertised_ip="192.168.1.50", onvif_port=8100)

    def parse(self, xml):
        ElementTree.fromstring(xml)   # well-formed
        return xml.decode() if isinstance(xml, bytes) else xml

    def test_without_audio(self):
        cam = self.cam(False)
        profiles = self.parse(onvif_server._respond("GetProfiles", cam))
        self.assertNotIn("Audio", profiles)
        self.assertIn("<trt:GetAudioSourcesResponse/>", self.parse(onvif_server._respond("GetAudioSources", cam)))
        self.assertIn("<trt:GetAudioEncoderConfigurationsResponse/>",
                      self.parse(onvif_server._respond("GetAudioEncoderConfigurations", cam)))

    def test_with_audio(self):
        cam = self.cam(True)
        profiles = self.parse(onvif_server._respond("GetProfiles", cam))
        order = [profiles.index(tag) for tag in ("tt:VideoSourceConfiguration", "tt:AudioSourceConfiguration",
                                                  "tt:VideoEncoderConfiguration", "tt:AudioEncoderConfiguration")]
        self.assertEqual(order, sorted(order), "ONVIF profile element order")
        self.assertIn("<tt:Encoding>AAC</tt:Encoding>", profiles)
        self.assertIn("<tt:SampleRate>48</tt:SampleRate>", profiles)
        self.assertIn('token="asrc_1"', self.parse(onvif_server._respond("GetAudioSources", cam)))
        encoders = self.parse(onvif_server._respond("GetAudioEncoderConfigurations", cam))
        self.assertIn('<trt:Configurations token="aenc_1">', encoders)
        self.assertIn("<tt:Encoding>AAC</tt:Encoding>", self.parse(onvif_server._respond("GetAudioEncoderConfigurationOptions", cam)))
        self.assertIn("aenc_1", self.parse(onvif_server._respond("GetAudioEncoderConfiguration", cam)))
        self.assertIsNotNone(onvif_server._respond("SetAudioEncoderConfiguration", cam))


class FakeConn:
    def __init__(self):
        self.sent = []

    def sendall(self, data):
        self.sent.append(bytes(data))

    def close(self):
        pass


class Rtsp(unittest.TestCase):
    def server(self, audio_on):
        server = rtsp_server.RtspServer(8600, "192.168.1.50", lambda *_: None)
        server.audio = audio_on
        return server

    def client(self):
        client = rtsp_server._Client(FakeConn(), ("192.168.1.9", 5000))
        return client

    def test_sdp(self):
        off = self.server(False)._sdp()
        self.assertNotIn("m=audio", off)
        self.assertTrue(off.endswith("a=control:track1\r\na=sendonly\r\n"))
        on = self.server(True)._sdp()
        self.assertTrue(on.startswith(off))
        self.assertIn("m=audio 0 RTP/AVP 97", on)
        self.assertIn("MPEG4-GENERIC/48000/1", on)
        self.assertIn("config=1188", on)
        self.assertIn("a=control:track2", on)

    def test_setup_play_and_send_audio_tcp(self):
        server = self.server(True)
        client = self.client()
        server._handle(client, "SETUP rtsp://192.168.1.50:8600/live/track1 RTSP/1.0", {"cseq": "2", "transport": "RTP/AVP/TCP;unicast;interleaved=0-1"})
        server._handle(client, "SETUP rtsp://192.168.1.50:8600/live/track2 RTSP/1.0", {"cseq": "3", "transport": "RTP/AVP/TCP;unicast;interleaved=2-3"})
        self.assertTrue(client.audio_setup)
        self.assertIn(b"interleaved=2-3", client.conn.sent[-1])
        server.clients.append(client)
        server._handle(client, "PLAY rtsp://192.168.1.50:8600/live RTSP/1.0", {"cseq": "4"})
        self.assertIn(b"/track2;seq=", client.conn.sent[-1])
        server.feed_audio(b"\x21" * 50, now=100.0)
        server.feed_audio(b"\x22" * 50, now=100.021)
        client.conn.sent.clear()
        server._send_queued(client)
        frames = [f for f in client.conn.sent if f[:1] == b"$" and f[1] == 2]
        self.assertEqual(len(frames), 2)
        rtp = frames[0][4:]
        self.assertEqual(rtp[1] & 0x7F, 97)
        self.assertEqual(rtp[12:16], struct.pack("!HH", 16, 50 << 3))
        ts0 = struct.unpack("!I", frames[0][8:12])[0]
        ts1 = struct.unpack("!I", frames[1][8:12])[0]
        self.assertEqual((ts1 - ts0) & 0xFFFFFFFF, 1024)
        # A capture gap re-anchors the audio clock to wall time.
        server.feed_audio(b"\x23" * 10, now=105.0)
        self.assertGreater((server.audio_timestamp - ts0) & 0xFFFFFFFF, 4 * 48000)
        client.last_report = 0
        client.conn.sent.clear()
        server._send_reports(client)
        channels = sorted(f[1] for f in client.conn.sent)
        self.assertEqual(channels, [1, 3])
        self.assertEqual(client.conn.sent[0][5], 200)

    def test_audio_setup_rejected_when_off(self):
        server = self.server(False)
        client = self.client()
        server._handle(client, "SETUP rtsp://x/live/track2 RTSP/1.0", {"cseq": "3", "transport": "RTP/AVP/TCP;unicast;interleaved=2-3"})
        self.assertFalse(client.audio_setup)
        server.feed_audio(b"\x01" * 20)
        self.assertFalse(client.has_packets())

    def test_audio_udp(self):
        server = self.server(True)
        client = self.client()
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(2)
        port = receiver.getsockname()[1]
        server.advertised_ip = ""
        client.address = ("127.0.0.1", 5000)
        server._handle(client, "SETUP rtsp://x/live/track2 RTSP/1.0", {"cseq": "3", "transport": f"RTP/AVP;unicast;client_port={port}-{port + 1}"})
        self.assertEqual(client.audio_udp_port, port)
        client.playing = True
        server.clients.append(client)
        server.feed_audio(b"\x05" * 30)
        server._send_queued(client)
        data = receiver.recv(2048)
        self.assertEqual(data[1] & 0x7F, 97)
        receiver.close()
        server._close_client(client)


class Adts(unittest.TestCase):
    def test_split_and_resync(self):
        stream = b"junk" + adts(b"A" * 20) + adts(b"B" * 30, crc=True) + adts(b"C" * 40)[:10]
        frames, tail = audio.pop_adts(stream)
        self.assertEqual(frames, [b"A" * 20, b"B" * 30])
        self.assertEqual(len(tail), 10)
        more, tail = audio.pop_adts(tail + adts(b"C" * 40)[10:])
        self.assertEqual(more, [b"C" * 40])
        self.assertEqual(tail, b"")

    def test_config(self):
        self.assertEqual(audio.aac_config_hex(48000, 1), "1188")
        self.assertEqual(audio.aac_config_hex(48000, 2), "1190")
        self.assertEqual(audio.aac_config_hex(16000, 1), "1408")

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    def test_real_ffmpeg_encoder(self):
        pcm = subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1:sample_rate=48000",
                              "-ac", "2", "-f", "f32le", "pipe:1"], capture_output=True, check=True).stdout
        out = subprocess.run(audio.encoder_command("ffmpeg", 3), input=pcm, capture_output=True, check=True).stdout
        frames, tail = audio.pop_adts(out)
        self.assertGreater(len(frames), 40)   # ~47 frames per second at 48 kHz
        self.assertEqual(tail, b"")


class Fallback(unittest.TestCase):
    def test_capture_failure_keeps_retrying_quietly(self):
        logs = []
        got = []
        pipeline = audio.AudioPipeline("Scanner", [sys.executable, "-c", "import sys; sys.exit(4)"],
                                       [sys.executable, "-c", "import sys; sys.stdin.read()"], got.append, logs.append)
        pipeline.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and pipeline.state != "error":
            time.sleep(0.05)
        self.assertEqual(pipeline.state, "error")
        pipeline.stop()
        self.assertEqual(got, [])
        self.assertTrue(any("video keeps streaming" in line for line in logs), logs)

    def test_camera_start_audio_failure_is_contained(self):
        logs = []
        runtime = camera.CameraRuntime(spec(audio=True), logs.append)
        runtime.audio_on = True
        runtime._chrome = None   # e.g. Chrome pid unavailable: must not raise into the video path
        saved = (camera.platform_compat.linux_runtime, camera.sys)
        camera.platform_compat.linux_runtime = lambda: False
        camera.sys = types.SimpleNamespace(platform="darwin", stdout=sys.stdout, stderr=sys.stderr)
        try:
            runtime._start_audio("/ff")
        finally:
            camera.platform_compat.linux_runtime, camera.sys = saved
        self.assertIsNone(runtime._audio)
        self.assertTrue(runtime.audio_detail)
        self.assertEqual(runtime.audio_state, "error")
        self.assertTrue(any("video keeps streaming" in line for line in logs))

    def test_unsupported_platform_message(self):
        runtime = camera.CameraRuntime(spec(audio=True), lambda *_: None)
        runtime.audio_on, runtime.audio_detail = False, audio.WINDOWS_MESSAGE
        self.assertEqual(runtime.audio_state, "unavailable")


@unittest.skipUnless(all(shutil.which(n) for n in ("pulseaudio", "pactl", "parec", "pacat", "ffmpeg")), "PulseAudio tools not installed")
class PulsePath(unittest.TestCase):
    """The Docker / headless Linux path for real: private PulseAudio, a per-camera null sink, parec -> AAC."""

    def test_sink_to_aac(self):
        base = tempfile.mkdtemp(prefix="b2o-pulse-")
        env = audio.ensure_pulse(base)
        sink = audio.sink_name("test-camera")
        module = audio.create_sink(env, sink)
        got = []
        pipeline = audio.AudioPipeline("T", audio.pulse_capture_command(sink), audio.encoder_command("ffmpeg"),
                                       got.append, lambda *_: None, env=env)
        player = None
        try:
            pipeline.start()
            tone = subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2:sample_rate=48000",
                                   "-ac", "2", "-f", "s16le", "pipe:1"], capture_output=True, check=True).stdout
            player = subprocess.Popen(["pacat", "-d", sink, "--raw", "--format=s16le", "--rate=48000", "--channels=2"],
                                      stdin=subprocess.PIPE, env=env)
            player.communicate(tone, timeout=10)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and len(got) < 40:
                time.sleep(0.1)
            self.assertGreaterEqual(len(got), 40, "AAC frames from the sink monitor")
        finally:
            pipeline.stop()
            audio.remove_sink(env, module)
            process = audio._PULSE["process"]
            if process is not None:
                process.terminate()
                process.wait(timeout=5)
                audio._PULSE["process"] = None


if __name__ == "__main__":
    unittest.main(verbosity=1)
