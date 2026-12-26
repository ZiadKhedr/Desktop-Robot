"""Unified single-USB Python controller for DesktopRobot_Final_ESP32S3.

Drives all 4 subsystems over ONE ESP32-S3 USB Serial connection (921600 baud):
  - Smooth GFXcanvas16 human-like eyes (1.8" ST7735 on GPIOs 10..14)
  - PAM8403 speaker (8-bit @ 312.5 kHz APB LEDC PWM on GPIO 15, 48 kHz 2x ISR, direct wire)
  - MAX9814 microphone (16 kHz DMA + tuned DSP on GPIO 4)
  - 6 Servos: LL/RL/LF/RF (GPIOs 16, 17, 18, 21) + Arms LA/RA (GPIOs 1, 2) on 50 Hz LEDC

Packet framing (both directions):
  0xAA 0x55 <type:1> <len:uint16_le> <payload:len>
  Downlink: 0x01 AUDIO, 0x02 STOP, 0x03 MOOD/SYS, 0x04 SERVO, 0x05 MIC_CTRL
  Uplink:   0x11 MIC_DATA (16 kHz int16 mono PCM), 0x12 LOG (UTF-8 text)
"""

from __future__ import annotations

import queue
import struct
import threading
import time
import wave
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

import numpy as np
import sounddevice as sd

from esp32_mic import VoiceCallAudioFilter, open_mic_input_stream

VALID_MOODS = {
    "IDLE",
    "LISTENING",
    "SPEAKING",
    "THINKING",
    "HAPPY",
    "LAUGH",
    "SAD",
    "TIRED",
    "ANGRY",
    "CONFUSED",
}

VALID_SERVO_ACTIONS = {
    "HOME",
    "TEST",
    "TEST_ARMS",
    "STATUS",
    "DANCE",
    "DANCE_LEGS",
    "DANCE_ARMS",
    "WAVE",
    "HAPPY",
    "CHEER",
    "NOD",
    "SAD",
    "RELAX",
}

PKT_SYNC1 = 0xAA
PKT_SYNC2 = 0x55
PKT_AUDIO = 0x01
PKT_STOP = 0x02
PKT_MOOD = 0x03
PKT_SERVO = 0x04
PKT_MIC_CTRL = 0x05
PKT_MIC_DATA = 0x11
PKT_LOG = 0x12
MAX_PKT_LEN = 4096


def pack_frame(pkt_type: int, payload: bytes = b"") -> bytes:
    """Build a framed packet: 0xAA 0x55 <type> <len_le16> <payload>."""
    return b"\xAA\x55" + bytes([pkt_type & 0xFF]) + struct.pack("<H", len(payload)) + payload


class PacketDemuxer:
    """Incremental parser for mixed framed binary packets and plain ASCII lines."""

    def __init__(
        self,
        on_packet: Callable[[int, bytes], None],
        on_ascii_line: Callable[[str], None] | None = None,
    ) -> None:
        self._on_packet = on_packet
        self._on_ascii_line = on_ascii_line
        self._state = 0  # 0=START, 1=SYNC2, 2=TYPE, 3=LEN_LO, 4=LEN_HI, 5=PAYLOAD
        self._pkt_type = 0
        self._pkt_len = 0
        self._payload = bytearray()
        self._ascii = bytearray()

    def feed(self, data: bytes) -> None:
        for b in data:
            if self._state == 0:
                if b == PKT_SYNC1:
                    self._state = 1
                elif b in (10, 13):  # \n or \r
                    if self._ascii:
                        line = self._ascii.decode("utf-8", errors="replace").strip()
                        self._ascii.clear()
                        if line and self._on_ascii_line:
                            self._on_ascii_line(line)
                elif 32 <= b < 127:
                    if len(self._ascii) < 240:
                        self._ascii.append(b)
            elif self._state == 1:
                if b == PKT_SYNC2:
                    self._ascii.clear()
                    self._state = 2
                elif b == PKT_SYNC1:
                    self._state = 1
                else:
                    self._state = 0
            elif self._state == 2:
                self._pkt_type = b
                self._state = 3
            elif self._state == 3:
                self._pkt_len = b
                self._state = 4
            elif self._state == 4:
                self._pkt_len |= b << 8
                self._payload.clear()
                if self._pkt_len > MAX_PKT_LEN:
                    self._state = 0
                elif self._pkt_len == 0:
                    self._on_packet(self._pkt_type, b"")
                    self._state = 0
                else:
                    self._state = 5
            elif self._state == 5:
                self._payload.append(b)
                if len(self._payload) >= self._pkt_len:
                    self._on_packet(self._pkt_type, bytes(self._payload))
                    self._payload.clear()
                    self._state = 0


def detect_esp32s3_port(preferred_port: str = "") -> str:
    """Resolve preferred COM port or auto-detect ESP32-S3 (VID 0x303A prioritized)."""
    from serial.tools import list_ports  # type: ignore

    ports = list(list_ports.comports())
    available = {p.device.upper(): p.device for p in ports}
    clean = (preferred_port or "").strip()
    if clean and clean.lower() != "auto" and clean.upper() in available:
        return available[clean.upper()]

    # Priority 1: Native Espressif ESP32-S3 USB (VID 0x303A)
    for p in ports:
        if p.vid == 0x303A:
            return p.device
    # Priority 2: Common USB-to-UART bridges (CH340 / CP210x / FTDI)
    for p in ports:
        if p.vid in {0x1A86, 0x10C4, 0x0403}:
            return p.device
    return clean


class SpeakerAudioProcessor:
    """Stateful 24 kHz speech processor: ~110 Hz DC/sub-bass HPF + gentle RMS leveler + soft-knee limiter."""

    def __init__(
        self,
        sample_rate: int = 24000,
        target_rms: float = 0.20,
        min_active_rms: float = 0.015,
        max_gain: float = 2.0,
        attack: float = 0.35,
        release: float = 0.04,
    ) -> None:
        self.sample_rate = int(sample_rate)
        self.target_rms = float(target_rms)
        self.min_active_rms = float(min_active_rms)
        self.max_gain = float(max_gain)
        self.attack = float(attack)
        self.release = float(release)
        # 1st-order HPF coefficient (~110 Hz @ 24 kHz)
        self._hp_alpha = 0.971
        self._prev_in = 0.0
        self._prev_out = 0.0
        self._gain = 1.0

    def reset(self) -> None:
        self._prev_in = 0.0
        self._prev_out = 0.0
        self._gain = 1.0

    def process(self, pcm16_bytes: bytes, input_rate: int = 24000) -> bytes:
        usable_len = len(pcm16_bytes) & ~1
        if usable_len == 0:
            return b""

        x = np.frombuffer(pcm16_bytes[:usable_len], dtype="<i2").astype(np.float32) / 32768.0
        if int(input_rate) != self.sample_rate and len(x) >= 2:
            n_out = max(1, int(round(len(x) * float(self.sample_rate) / float(input_rate))))
            xp = np.linspace(0.0, 1.0, len(x), dtype=np.float32)
            x_new = np.linspace(0.0, 1.0, n_out, dtype=np.float32)
            x = np.interp(x_new, xp, x).astype(np.float32)

        # Remove DC and sub-bass rumble (<110 Hz) that distorts small PAM8403 speakers
        y = np.empty_like(x)
        a = self._hp_alpha
        prev_in = self._prev_in
        prev_out = self._prev_out
        for i in range(len(x)):
            cur = float(x[i])
            out = a * (prev_out + cur - prev_in)
            y[i] = out
            prev_in = cur
            prev_out = out
        self._prev_in = prev_in
        self._prev_out = prev_out

        # Smooth RMS speech leveler (active only above speech floor so silence stays silent)
        rms = float(np.sqrt(np.mean(y * y)))
        if rms >= self.min_active_rms:
            desired_gain = min(self.max_gain, max(1.0, self.target_rms / rms))
            alpha = self.attack if desired_gain < self._gain else self.release
        else:
            desired_gain = 1.0
            alpha = self.release
        next_gain = self._gain + (desired_gain - self._gain) * alpha
        gain_ramp = np.linspace(self._gain, next_gain, len(y), dtype=np.float32)
        self._gain = next_gain

        leveled = y * gain_ramp
        # Linear below 0.85 (zero distortion on normal speech) with smooth soft-knee above 0.85
        abs_l = np.abs(leveled)
        over = abs_l > 0.85
        limited = leveled.copy()
        if np.any(over):
            limited[over] = np.sign(leveled[over]) * (0.85 + 0.10 * np.tanh((abs_l[over] - 0.85) / 0.15))
        return np.clip(np.rint(limited * 32767.0), -32768.0, 32767.0).astype("<i2").tobytes()


class UnifiedRobotESP:
    """Full-duplex single-USB controller for DesktopRobot_Final_ESP32S3."""

    ESP_SPEAKER_RATE = 24000  # Exact 1/3 of 72 kHz PWM -> native Gemini Live 24 kHz rate!
    AUDIO_CHUNK_BYTES = 960   # 480 samples = 20 ms @ 24 kHz mono int16 (USB-friendly)

    def __init__(
        self,
        port: str = "auto",
        baud: int = 921600,
        verbose_logs: bool = False,
    ) -> None:
        self.ser: Any = None
        self.port = ""
        self.baud = baud
        self.verbose_logs = verbose_logs

        self._tx_lock = threading.Lock()
        self._tx_timeouts = 0
        self._audio_clock = 0.0
        self._speaker_dsp = SpeakerAudioProcessor(sample_rate=self.ESP_SPEAKER_RATE)
        self._last_mood: str = ""

        self._stop_rx = threading.Event()
        self._rx_thread: threading.Thread | None = None
        self._log_queue: queue.Queue[str] = queue.Queue(maxsize=200)

        self._mic_lock = threading.Lock()
        self._mic_callback: Callable[[bytes, int, Any, Any], None] | None = None
        self._mic_chunk_bytes = 2048  # 1024 samples @ 16 kHz int16
        self._mic_post_filter: VoiceCallAudioFilter | None = None
        self._mic_buf = bytearray()
        self._mic_active = False

        self._demux = PacketDemuxer(
            on_packet=self._handle_uplink_packet,
            on_ascii_line=self._handle_log_line,
        )

        try:
            import serial  # type: ignore

            target = detect_esp32s3_port(port)
            if not target:
                raise RuntimeError("No ESP32-S3 COM port detected")

            ser = serial.Serial()
            ser.port = target
            ser.baudrate = baud
            ser.timeout = 0.05
            ser.write_timeout = 1.5
            ser.rtscts = False
            ser.dsrdtr = False
            ser.xonxoff = False
            # Open with DTR/RTS both False so ESP32-S3 USB-Serial-JTAG (303A:1001) never glitches into reset
            ser.dtr = False
            ser.rts = False
            ser.open()

            try:
                ser.set_buffer_size(rx_size=131072, tx_size=16384)
            except Exception:
                pass

            time.sleep(0.15)
            # Raise DTR cleanly (keeping RTS=False) so ESP32-S3 HWCDC sees host terminal connected
            ser.dtr = True
            ser.rts = False
            time.sleep(0.25)
            try:
                ser.reset_input_buffer()
                ser.reset_output_buffer()
            except Exception:
                pass

            self.ser = ser
            self.port = target

            self._rx_thread = threading.Thread(
                target=self._rx_loop,
                name=f"ESP32S3-RX-{target}",
                daemon=True,
            )
            self._rx_thread.start()
            print(f"[ESP32-S3] Connected on {target} @ {baud} (Unified Single-USB Mode)")

            if self.ping(timeout=1.2):
                print(f"[ESP32-S3] Handshake OK on {target} (Firmware responding!)")
            else:
                print(
                    f"[ESP32-S3 WARN] Port {target} opened, but ESP32-S3 did not answer PING.\n"
                    "  -> Make sure the latest DesktopRobot_Final_ESP32S3.ino is flashed with:\n"
                    "     Tools -> USB Mode: Hardware CDC and JTAG\n"
                    "     Tools -> USB CDC On Boot: Enabled\n"
                    "  -> Then press the RST button once on the board and close Arduino Serial Monitor."
                )
        except Exception as exc:
            print(f"[ESP32-S3 SIM] Simulation mode ({exc})")

    @property
    def is_connected(self) -> bool:
        return self.ser is not None

    def _rx_loop(self) -> None:
        while not self._stop_rx.is_set() and self.ser is not None:
            try:
                waiting = self.ser.in_waiting
                data = self.ser.read(max(1, min(waiting, 4096)))
                if data:
                    self._demux.feed(data)
            except Exception as exc:
                if not self._stop_rx.is_set():
                    self._handle_log_line(f"[ESP RX WARN] {exc}")
                break

    def _handle_log_line(self, line: str) -> None:
        try:
            if self._log_queue.full():
                self._log_queue.get_nowait()
            self._log_queue.put_nowait(line)
        except queue.Full:
            pass
        if self.verbose_logs:
            print(f"[ESP LOG] {line}")

    def _handle_uplink_packet(self, pkt_type: int, payload: bytes) -> None:
        if pkt_type == PKT_LOG:
            text = payload.decode("utf-8", errors="replace").strip()
            if text:
                self._handle_log_line(text)
            return

        if pkt_type == PKT_MIC_DATA and payload:
            with self._mic_lock:
                cb = self._mic_callback
                if cb is None:
                    return
                usable = len(payload) & ~1
                if usable == 0:
                    return
                self._mic_buf.extend(payload[:usable])
                chunk_bytes = self._mic_chunk_bytes
                pf = self._mic_post_filter

                while len(self._mic_buf) >= chunk_bytes:
                    raw = bytes(self._mic_buf[:chunk_bytes])
                    del self._mic_buf[:chunk_bytes]
                    out = pf.process(raw) if pf is not None else raw
                    cb(out, len(out) // 2, None, None)

    def _send_packet(self, pkt_type: int, payload: bytes = b"") -> bool:
        if self.ser is None:
            return False
        frame = pack_frame(pkt_type, payload)
        with self._tx_lock:
            if self.ser is None:
                return False
            try:
                self.ser.write(frame)
                self._tx_timeouts = 0
                return True
            except Exception as exc:
                self._tx_timeouts += 1
                if self._tx_timeouts <= 3:
                    print(f"[ESP TX WARN] {exc}")
                elif self._tx_timeouts == 4:
                    print(
                        "[ESP TX WARN] Repeated Write timeouts (suppressing further spam). "
                        "Check Arduino IDE 'USB CDC On Boot: Enabled' and press RST on ESP32-S3."
                    )
                return False

    def ping(self, timeout: float = 1.2) -> bool:
        """Verify two-way communication with DesktopRobot_Final_ESP32S3."""
        if not self.is_connected:
            return False
        self._clear_logs()
        if not self._send_packet(PKT_MOOD, b"PING"):
            return False
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                line = self._log_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if "PONG" in line:
                return True
        return False

    # ------------------------------------------------------------------
    # Eyes / Mood Controls
    # ------------------------------------------------------------------
    def set_mood(self, mood: str, force: bool = False) -> None:
        clean = (mood or "IDLE").strip().upper()
        if clean not in VALID_MOODS:
            clean = "IDLE"
        if not force and clean == self._last_mood:
            return
        self._last_mood = clean
        if self.ser is not None:
            print(f"[ESP {self.port}] Mood -> {clean}")
            self._send_packet(PKT_MOOD, clean.encode("ascii"))
        else:
            print(f"[ESP SIM] Mood -> {clean}")

    def blink(self) -> None:
        self._send_packet(PKT_MOOD, b"BLINK")

    def reset_screen(self) -> None:
        self._send_packet(PKT_MOOD, b"RESET")

    # ------------------------------------------------------------------
    # PAM8403 Speaker Controls (8-bit @ 312.5 kHz APB PWM, 48 kHz 2x ISR)
    # ------------------------------------------------------------------
    def set_volume(self, percent: int) -> None:
        pct = max(10, min(100, int(percent)))
        self._send_packet(PKT_MOOD, f"VOL {pct}".encode("ascii"))

    def set_pwm_mode(self, mode_khz: int = 312) -> None:
        """Switch ESP32-S3 speaker PWM carrier between 312 (8-bit), 156 (9-bit), or 72 (10-bit) kHz."""
        mode = int(mode_khz)
        if mode not in {312, 156, 72}:
            raise ValueError("PWM mode must be 312, 156, or 72 (kHz).")
        self._send_packet(PKT_MOOD, f"PWM {mode}".encode("ascii"))

    def test_speaker(self) -> None:
        if self.ser is not None:
            print(f"[ESP {self.port}] Speaker -> BEEP")
            self._send_packet(PKT_MOOD, b"BEEP")
        else:
            print("[ESP SIM] Speaker -> BEEP")

    def send_audio(self, pcm16_bytes: bytes, sample_rate: int = 24000) -> None:
        """Process and stream 24 kHz 16-bit mono PCM audio directly to ESP32-S3."""
        if not pcm16_bytes or self.ser is None:
            return
        data = self._speaker_dsp.process(pcm16_bytes, input_rate=sample_rate)
        if not data:
            return

        for i in range(0, len(data), self.AUDIO_CHUNK_BYTES):
            part = data[i : i + self.AUDIO_CHUNK_BYTES]
            now = time.monotonic()
            lead_limit = now + 0.55
            if self._audio_clock > lead_limit:
                time.sleep(self._audio_clock - lead_limit)
                now = time.monotonic()
            self._send_packet(PKT_AUDIO, part)
            chunk_dur = (len(part) / 2.0) / float(self.ESP_SPEAKER_RATE)
            self._audio_clock = max(now, self._audio_clock) + chunk_dur

    def drain_audio(self) -> None:
        """Wait for buffered speaker playback to finish cleanly."""
        if not self.is_connected or self._audio_clock <= 0.0:
            return
        remaining = max(0.0, self._audio_clock - time.monotonic()) + 0.45
        if remaining > 0.0:
            time.sleep(remaining)

    def stop_audio(self) -> None:
        """Immediately flush and silence the ESP32-S3 speaker buffer (barge-in)."""
        self._audio_clock = 0.0
        self._speaker_dsp.reset()
        self._send_packet(PKT_STOP)

    # ------------------------------------------------------------------
    # 6-Servo Body Controls (LL, RL, LF, RF + Arms LA, RA)
    # ------------------------------------------------------------------
    def servo(self, command: str) -> None:
        clean = (command or "").strip().upper()
        if not clean:
            return
        if self.ser is not None:
            print(f"[ESP {self.port}] Servo -> {clean}")
            self._send_packet(PKT_SERVO, clean.encode("ascii"))
        else:
            print(f"[ESP SIM] Servo -> {clean}")

    def move_servo(self, code: str, angle: int) -> None:
        clamped = max(30, min(150, int(angle)))
        self.servo(f"SET {code.strip().upper()} {clamped}")

    def set_arms(self, la: int, ra: int) -> None:
        la_c = max(30, min(150, int(la)))
        ra_c = max(30, min(150, int(ra)))
        self.servo(f"ARMS {la_c} {ra_c}")

    def set_pose(
        self,
        ll: int,
        rl: int,
        lf: int,
        rf: int,
        la: int | None = None,
        ra: int | None = None,
    ) -> None:
        if la is not None and ra is not None:
            vals = [max(30, min(150, int(v))) for v in (ll, rl, lf, rf, la, ra)]
            self.servo(f"POSE {vals[0]} {vals[1]} {vals[2]} {vals[3]} {vals[4]} {vals[5]}")
        else:
            vals = [max(30, min(150, int(v))) for v in (ll, rl, lf, rf)]
            self.servo(f"POSE {vals[0]} {vals[1]} {vals[2]} {vals[3]}")

    # ------------------------------------------------------------------
    # MAX9814 Microphone Controls (16 kHz DMA + DSP over same USB)
    # ------------------------------------------------------------------
    def _clear_logs(self) -> None:
        while not self._log_queue.empty():
            try:
                self._log_queue.get_nowait()
            except queue.Empty:
                break

    def start_mic(
        self,
        callback: Callable[[bytes, int, Any, Any], None],
        chunk_frames: int = 1024,
        post_filter: VoiceCallAudioFilter | None = None,
    ) -> None:
        with self._mic_lock:
            self._mic_callback = callback
            self._mic_chunk_bytes = max(256, int(chunk_frames)) * 2
            self._mic_post_filter = post_filter
            self._mic_buf.clear()
            self._mic_active = True
        self._send_packet(PKT_MIC_CTRL, b"START")

    def stop_mic(self) -> None:
        with self._mic_lock:
            self._mic_active = False
            self._mic_callback = None
            self._mic_buf.clear()
        self._send_packet(PKT_MIC_CTRL, b"STOP")

    @contextmanager
    def mic_stream(
        self,
        callback: Callable[[bytes, int, Any, Any], None],
        chunk_frames: int = 1024,
        post_filter: VoiceCallAudioFilter | None = None,
    ) -> Iterator[UnifiedRobotESP]:
        self.start_mic(callback=callback, chunk_frames=chunk_frames, post_filter=post_filter)
        try:
            yield self
        finally:
            self.stop_mic()

    def test_mic(self, timeout: float = 6.0) -> list[str]:
        """Run the built-in 3-second MAX9814 VU-bar mic test over the unified port."""
        if not self.is_connected:
            print("[ESP MIC] Board not connected.")
            return []
        self.stop_mic()
        time.sleep(0.08)
        self._clear_logs()
        self._send_packet(PKT_MIC_CTRL, b"TEST")

        lines: list[str] = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                line = self._log_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            print(line)
            lines.append(line)
            if "TEST_DONE" in line:
                break
        return lines

    def record_mic_wav(
        self,
        out_path: str | Path,
        seconds: int = 5,
        play: bool = True,
        sample_rate: int = 16000,
    ) -> dict[str, Any]:
        """Record a mono 16-bit WAV directly from the unified ESP32-S3 mic stream."""
        if not self.is_connected:
            raise RuntimeError("ESP32-S3 is not connected.")

        target_bytes = int(seconds) * sample_rate * 2
        captured = bytearray()
        done_evt = threading.Event()
        pf = VoiceCallAudioFilter(noise_gate_rms=0.0)

        def _on_chunk(chunk: bytes, frames: int, tinfo: Any, status: Any) -> None:
            if done_evt.is_set():
                return
            remaining = target_bytes - len(captured)
            if remaining > 0:
                captured.extend(chunk[:remaining])
            if len(captured) >= target_bytes:
                done_evt.set()

        print(f"[ESP MIC] Recording {seconds}s from {self.port} — speak now!")
        with self.mic_stream(callback=_on_chunk, chunk_frames=256, post_filter=pf):
            done_evt.wait(timeout=float(seconds) + 3.0)

        pcm = bytes(captured[:target_bytes])
        out = Path(out_path)
        with wave.open(str(out), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm)

        arr = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) if pcm else np.zeros(1, dtype=np.float32)
        rms = float(np.sqrt(np.mean(arr * arr)))
        peak = int(np.max(np.abs(arr)))
        dur = len(pcm) / (2.0 * sample_rate)
        print(f"[ESP MIC] Saved {out} ({dur:.2f}s, rms={rms:.0f}, peak={peak})")

        if play and len(pcm) > 0:
            sd.play(np.frombuffer(pcm, dtype=np.int16), samplerate=sample_rate)
            sd.wait()

        return {"path": str(out), "duration": dur, "rms": rms, "peak": peak}

    def close(self) -> None:
        if self.ser is not None:
            try:
                self.stop_mic()
                self.stop_audio()
                self.servo("RELAX")
                self.set_mood("IDLE", force=True)
                time.sleep(0.08)
            except Exception:
                pass
            self._stop_rx.set()
            try:
                self.ser.close()
            except Exception:
                pass
            self.ser = None
            if self._rx_thread is not None:
                self._rx_thread.join(timeout=1.0)
                self._rx_thread = None


@contextmanager
def open_unified_mic_stream(
    esp: UnifiedRobotESP,
    audio_input: str = "esp32",
    mic_port: str = "",
    mic_baud: int = 921600,
    sample_rate: int = 16000,
    channels: int = 1,
    chunk_frames: int = 1024,
    callback: Callable[[bytes, int, Any, Any], None] | None = None,
    post_filter: VoiceCallAudioFilter | None = None,
) -> Iterator[tuple[Any, str]]:
    """Use the unified ESP32-S3 USB mic by default, with 2-board and laptop fallbacks."""
    mode = (audio_input or "esp32").strip().lower()
    clean_mic_port = (mic_port or "").strip()

    use_same_board = (
        mode == "esp32"
        and esp.is_connected
        and (
            not clean_mic_port
            or clean_mic_port.lower() in {"auto", "same", "unified", esp.port.lower()}
        )
    )

    if use_same_board and callback is not None:
        with esp.mic_stream(
            callback=callback,
            chunk_frames=chunk_frames,
            post_filter=post_filter,
        ) as stream:
            yield stream, f"ESP32-S3 Unified MAX9814 ({esp.port} @ {esp.baud})"
        return

    # If configured for the same unified ESP32-S3 board but it wasn't connected (e.g. COM port busy),
    # fall back cleanly to laptop mic instead of trying to open a literal port named "same".
    if mode == "esp32" and not esp.is_connected and clean_mic_port.lower() in {"", "auto", "same", "unified"}:
        print(
            "[MIC WARN] ESP32-S3 port is unavailable (locked by another app such as Arduino Serial Monitor) — "
            "falling back to laptop microphone."
        )
        mode = "laptop"
        clean_mic_port = ""

    # Fallback: separate 2nd board COM port or laptop mic via esp32_mic.py
    exclude = {esp.port} if esp.port else set()
    with open_mic_input_stream(
        audio_input=mode,
        mic_port=clean_mic_port,
        mic_baud=mic_baud,
        sample_rate=sample_rate,
        channels=channels,
        chunk_frames=chunk_frames,
        callback=callback,
        exclude_ports=exclude,
        post_filter=post_filter,
    ) as result:
        yield result
