"""Optional per-camera audio: capture one camera's page audio, encode AAC-LC, hand ADTS frames to the RTSP server.

Off by default. A camera without "audio": true in cameras.json behaves exactly as before (video only, muted Chrome
where the platform already muted it). When it is on:

  macOS   the bundled ScreenCaptureKit helper (b2o-screencap --capture-audio-pid PID) records only that camera's
          Chrome (its main process and every helper process under it) and writes raw float32 PCM to stdout. It
          needs the same Screen Recording permission video capture already uses; no microphone permission.
  Docker  / headless Linux: each camera's Chromium plays into its own PulseAudio null sink (PULSE_SINK), and
          parec reads that sink's monitor as raw float32 PCM.
  Windows not supported yet (per-process WASAPI loopback needs a native helper); video keeps working.

The PCM goes through a separate ffmpeg (-c:a aac -f adts), so an audio failure can never stop the video encoder.
UniFi Protect records audio from third-party cameras only when it is AAC (G.711 is dropped).
"""

import os
import platform
import shutil
import struct
import subprocess
import sys
import threading
import time

import platform_compat

SAMPLE_RATE = 48000
CAPTURE_CHANNELS = 2      # what the capture source delivers (interleaved float32)
CHANNELS = 1              # what is encoded and advertised (scanner / page audio is fine in mono)
BITRATE_KBPS = 64
SAMPLES_PER_FRAME = 1024  # AAC-LC
GAIN_MIN_DB = -20
GAIN_MAX_DB = 20
PAYLOAD_TYPE = 97
RESTART_DELAYS = (3, 5, 10, 30)
WINDOWS_MESSAGE = "Audio is not supported on Windows yet; this camera streams video only."
ADTS_SAMPLE_RATES = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350]


# ---------------------------------------------------------------- settings (cameras.json)
def enabled(spec):
    """True only when the camera's saved entry turned audio on. Missing key (every older entry) = off."""
    return bool((spec or {}).get("audio") is True)


def gain_db(spec):
    try:
        value = int(round(float((spec or {}).get("audio_gain_db", 0) or 0)))
    except (TypeError, ValueError):
        value = 0
    return max(GAIN_MIN_DB, min(GAIN_MAX_DB, value))


def clean_settings(body):
    """Keys to store for an edited camera. Nothing when audio is off, so the entry keeps its old shape."""
    if not body.get("audio"):
        return {}
    settings = {"audio": True}
    raw = body.get("audio_gain_db", 0)
    try:
        value = float(raw if raw not in (None, "") else 0)
    except (TypeError, ValueError):
        raise ValueError("Audio gain must be a number of dB.")
    if not GAIN_MIN_DB <= value <= GAIN_MAX_DB:
        raise ValueError(f"Audio gain must be between {GAIN_MIN_DB} and +{GAIN_MAX_DB} dB.")
    if int(round(value)):
        settings["audio_gain_db"] = int(round(value))
    return settings


def mac_version():
    try:
        parts = [int(x) for x in (platform.mac_ver()[0] or "0").split(".")[:2]]
    except ValueError:
        parts = [0]
    while len(parts) < 2:
        parts.append(0)
    return tuple(parts)


def supported(source_type="webpage", helper=None, which=shutil.which):
    """(ok, reason) for capturing a camera's audio on this computer."""
    if source_type != "webpage":
        return False, "Audio is only captured for webpage cameras."
    if platform_compat.is_windows():
        return False, WINDOWS_MESSAGE
    if platform_compat.linux_runtime():
        missing = [name for name in ("pulseaudio", "pactl", "parec") if not which(name)]
        if missing:
            return False, "Audio needs PulseAudio in the container (missing: " + ", ".join(missing) + ")."
        return True, ""
    if sys.platform == "darwin":
        if os.environ.get("BROWSER2ONVIF_SCREENCAP") is None and mac_version() < (13, 0):
            return False, "Audio capture needs macOS 13 or later."
        if not helper:
            return False, "The screen capture helper (b2o-screencap) is missing from the app."
        return True, ""
    return False, "Audio is not supported on this platform yet."


# ---------------------------------------------------------------- commands
def mac_capture_command(helper, chrome_pid):
    return [helper, "--capture-audio-pid", str(int(chrome_pid)), "--sample-rate", str(SAMPLE_RATE),
            "--channels", str(CAPTURE_CHANNELS), "--exit-on-stdin-eof"]


def sink_name(camera_id):
    safe = "".join(ch for ch in str(camera_id) if ch.isalnum())[:24] or "camera"
    return f"b2o_{safe}"


def pulse_capture_command(sink):
    return ["parec", "-d", f"{sink}.monitor", "--raw", "--format=float32le", f"--rate={SAMPLE_RATE}",
            f"--channels={CAPTURE_CHANNELS}", "--latency-msec=40"]


def encoder_command(binary, gain=0):
    command = [binary, "-hide_banner", "-nostats", "-loglevel", "error",
               "-f", "f32le", "-ar", str(SAMPLE_RATE), "-ac", str(CAPTURE_CHANNELS), "-i", "pipe:0"]
    if gain:
        command += ["-af", f"volume={int(gain)}dB"]
    command += ["-c:a", "aac", "-b:a", f"{BITRATE_KBPS}k", "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS),
                "-flush_packets", "1", "-f", "adts", "pipe:1"]
    return command


# ---------------------------------------------------------------- AAC / RTP
def aac_config_hex(sample_rate=SAMPLE_RATE, channels=CHANNELS):
    """MPEG-4 AudioSpecificConfig for AAC-LC (object type 2), as SDP config= hex."""
    index = ADTS_SAMPLE_RATES.index(sample_rate)
    value = (2 << 11) | (index << 7) | (channels << 3)
    return f"{value:04x}"


def pop_adts(buf):
    """Split concatenated ADTS frames. Returns (raw AAC payloads without their headers, incomplete tail)."""
    frames = []
    position = 0
    size = len(buf)
    while position + 7 <= size:
        if buf[position] != 0xFF or (buf[position + 1] & 0xF6) != 0xF0:
            nxt = buf.find(b"\xff", position + 1)
            if nxt < 0:
                return frames, b""
            position = nxt
            continue
        header = 7 if buf[position + 1] & 0x01 else 9
        length = ((buf[position + 3] & 0x03) << 11) | (buf[position + 4] << 3) | (buf[position + 5] >> 5)
        if length < header:
            position += 1
            continue
        if position + length > size:
            break
        frames.append(bytes(buf[position + header:position + length]))
        position += length
    return frames, bytes(buf[position:])


def packetize_aac(frame, sequence, timestamp, ssrc, payload_type=PAYLOAD_TYPE):
    """One RTP packet (RFC 3640 AAC-hbr: AU-headers-length 16, one 13-bit size + 3-bit index header)."""
    header = struct.pack("!BBHII", 0x80, 0x80 | payload_type, sequence & 0xFFFF, timestamp & 0xFFFFFFFF, ssrc)
    au = struct.pack("!HH", 16, (len(frame) & 0x1FFF) << 3)
    return header + au + frame, (sequence + 1) & 0xFFFF


def rtcp_sender_report(ssrc, rtp_timestamp, packets, octets, now=None):
    now = time.time() if now is None else now
    ntp = now + 2208988800
    seconds = int(ntp)
    fraction = int((ntp - seconds) * (1 << 32)) & 0xFFFFFFFF
    return struct.pack("!BBHIIIIII", 0x80, 200, 6, ssrc, seconds & 0xFFFFFFFF, fraction,
                       rtp_timestamp & 0xFFFFFFFF, packets & 0xFFFFFFFF, octets & 0xFFFFFFFF)


def sdp_media(sample_rate=SAMPLE_RATE, channels=CHANNELS, control="track2"):
    return (f"m=audio 0 RTP/AVP {PAYLOAD_TYPE}\r\n"
            f"a=rtpmap:{PAYLOAD_TYPE} MPEG4-GENERIC/{sample_rate}/{channels}\r\n"
            f"a=fmtp:{PAYLOAD_TYPE} streamtype=5;profile-level-id=1;mode=AAC-hbr;sizelength=13;indexlength=3;"
            f"indexdeltalength=3;config={aac_config_hex(sample_rate, channels)}\r\n"
            f"a=control:{control}\r\n"
            "a=sendonly\r\n")


# ---------------------------------------------------------------- PulseAudio (Docker / headless Linux)
_PULSE_LOCK = threading.Lock()
_PULSE = {"process": None, "socket": ""}


def pulse_socket_path(base_dir):
    return os.path.join(base_dir, "pulse", "native")


def pulse_env(base_dir, sink=None):
    env = dict(os.environ)
    env["PULSE_SERVER"] = "unix:" + pulse_socket_path(base_dir)
    if sink:
        env["PULSE_SINK"] = sink
    return env


def ensure_pulse(base_dir, log=None, popen=subprocess.Popen, run=subprocess.run):
    """Start one private PulseAudio daemon for this app (no D-Bus, anonymous unix socket). Returns the env to use."""
    with _PULSE_LOCK:
        sock = pulse_socket_path(base_dir)
        env = pulse_env(base_dir)
        process = _PULSE["process"]
        if process is not None and process.poll() is None and os.path.exists(sock):
            return env
        os.makedirs(os.path.dirname(sock), mode=0o700, exist_ok=True)
        try:
            os.remove(sock)
        except OSError:
            pass
        daemon_env = dict(env)
        daemon_env["XDG_RUNTIME_DIR"] = os.path.dirname(sock)
        daemon_env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/nonexistent"
        process = popen(["pulseaudio", "-n", "--daemonize=no", "--exit-idle-time=-1", "--system=no",
                         "--use-pid-file=no", "--realtime=no", "--high-priority=no", "--log-target=stderr",
                         f"--load=module-native-protocol-unix socket={sock} auth-anonymous=1"],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        env=daemon_env, start_new_session=True)
        _PULSE["process"], _PULSE["socket"] = process, sock
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError("PulseAudio did not start")
            if os.path.exists(sock):
                probe = run(["pactl", "info"], env=env, capture_output=True, timeout=5)
                if probe.returncode == 0:
                    if log:
                        log("Audio: PulseAudio is running for camera audio.")
                    return env
            time.sleep(0.2)
        raise RuntimeError("PulseAudio did not answer in time")


def create_sink(env, sink, run=subprocess.run):
    result = run(["pactl", "load-module", "module-null-sink", f"sink_name={sink}",
                  f"rate={SAMPLE_RATE}", f"channels={CAPTURE_CHANNELS}"],
                 env=env, capture_output=True, text=True, timeout=10)
    if result.returncode != 0:
        raise RuntimeError(f"could not create the audio sink ({(result.stderr or '').strip()[:120]})")
    return (result.stdout or "").strip()


def remove_sink(env, module_id, run=subprocess.run):
    if not module_id:
        return
    try:
        run(["pactl", "unload-module", str(module_id)], env=env, capture_output=True, timeout=5)
    except Exception:
        pass


# ---------------------------------------------------------------- pipeline
class AudioPipeline:
    """capture process (PCM) -> ffmpeg (AAC/ADTS) -> on_frame(raw AAC). Restarts itself; never raises into video."""

    def __init__(self, name, capture_command, encoder_cmd, on_frame, log, env=None, popen=subprocess.Popen,
                 popen_kwargs=None):
        self.name = name
        self.capture_command = capture_command
        self.encoder_cmd = encoder_cmd
        self.on_frame = on_frame
        self.log = log
        self.env = env
        self.popen = popen
        self.popen_kwargs = popen_kwargs or {}
        self.state = "stopped"
        self.detail = ""
        self.frames = 0
        self._stop = threading.Event()
        self._thread = None
        self._procs = []
        self._lock = threading.Lock()

    def start(self):
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name=f"audio-{self.name}", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._kill()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3)
        self.state = "stopped"

    def _kill(self):
        with self._lock:
            procs, self._procs = self._procs, []
        for proc in procs:
            for closer in (getattr(proc, "stdin", None), getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
                try:
                    if closer is not None:
                        closer.close()
                except Exception:
                    pass
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except Exception:
                        proc.kill()
            except Exception:
                pass

    def _run(self):
        failures = 0
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                self._run_once()
                error = "the audio capture ended"
            except Exception as exc:  # never let audio take the camera down
                error = str(exc) or type(exc).__name__
            self._kill()
            if self._stop.is_set():
                break
            if time.monotonic() - started > 60:
                failures = 0
            delay = RESTART_DELAYS[min(failures, len(RESTART_DELAYS) - 1)]
            failures += 1
            self.state = "error"
            self.detail = error
            self.log(f"{self.name}: audio stopped ({error}); video keeps streaming. Retrying audio in {delay} s.")
            if self._stop.wait(delay):
                break
        self.state = "stopped"

    def _run_once(self):
        kwargs = dict(self.popen_kwargs)
        # A callable is asked again on every (re)start: e.g. the Mac helper follows a relaunched Chrome's new pid.
        command = self.capture_command() if callable(self.capture_command) else self.capture_command
        capture = self.popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, bufsize=0, env=self.env, start_new_session=True, **kwargs)
        with self._lock:
            self._procs.append(capture)
        encoder = self.popen(self.encoder_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, bufsize=0, start_new_session=True, **kwargs)
        with self._lock:
            self._procs.append(encoder)
        threading.Thread(target=self._pump, args=(capture, encoder), name=f"audio-pump-{self.name}",
                         daemon=True).start()
        threading.Thread(target=self._drain_log, args=(capture, "capture"), daemon=True).start()
        threading.Thread(target=self._drain_log, args=(encoder, "encoder"), daemon=True).start()
        self.state = "running"
        self.detail = ""
        leftover = b""
        first = True
        while not self._stop.is_set():
            chunk = encoder.stdout.read(4096)
            if not chunk:
                break
            frames, leftover = pop_adts(leftover + chunk)
            for frame in frames:
                if first:
                    self.log(f"{self.name}: audio is streaming (AAC {SAMPLE_RATE // 1000} kHz).")
                    first = False
                self.frames += 1
                try:
                    self.on_frame(frame)
                except Exception:
                    pass
        code = capture.poll()
        if code not in (None, 0):
            raise RuntimeError(f"the audio capture exited with code {code}")

    def _pump(self, capture, encoder):
        try:
            while not self._stop.is_set():
                data = capture.stdout.read(16384)
                if not data:
                    break
                encoder.stdin.write(data)
        except Exception:
            pass
        finally:
            try:
                encoder.stdin.close()
            except Exception:
                pass

    def _drain_log(self, proc, label):
        stream = getattr(proc, "stderr", None)
        if stream is None:
            return
        try:
            for raw in iter(stream.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    self.log(f"{self.name}: audio {label}: {line[:300]}")
        except Exception:
            pass
