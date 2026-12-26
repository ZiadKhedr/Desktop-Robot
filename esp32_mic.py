"""ESP32-S3 + MAX9814 USB Serial microphone stream & DSP filter module.

Matches the tuned firmware in `esp32/DesktopRobot_Mic_ESP32S3/DesktopRobot_Mic_ESP32S3.ino`:
- Board: ESP32-S3 (`GPIO 4` / `ADC1_CH3`, 16 kHz, 12-bit, 12 dB atten, DMA continuous)
- On-chip DSP: 1st-order HP DC/rumble blocker (`HP_ALPHA=0.03`), LP anti-hiss (`LP_ALPHA=0.75`),
  frame-level Soft AGC (`BASE_GAIN=22.0`, `MIN_GAIN=10.0`, `MAX_GAIN=55.0`, `TARGET_RMS=6500.0`,
  `NOISE_FLOOR_ADC=12.0`, `AGC_ATTACK=0.55`, `AGC_RELEASE=0.12`, peak cap `29000.0`),
  and soft limiter (`knee=28000.0`, `range=4500.0`).
- Serial protocol (`921600` baud): `'T'` test, `'R'` start PCM16 stream with `'PCM1'` 4-byte sync header,
  `'S'` stop stream.
"""

from __future__ import annotations

import argparse
import math
import threading
import time
import wave
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

import numpy as np
import sounddevice as sd

ESP32_MIC_DSP_SETTINGS: dict[str, Any] = {
    "sample_rate": 16000,
    "channels": 1,
    "mic_pin": 4,
    "samples_per_frame": 256,
    "serial_baud": 921600,
    "hp_alpha": 0.03,
    "lp_alpha": 0.75,
    "enable_soft_agc": True,
    "base_gain": 22.0,
    "min_gain": 10.0,
    "max_gain": 55.0,
    "target_rms": 6500.0,
    "noise_floor_adc": 12.0,
    "agc_attack": 0.55,
    "agc_release": 0.12,
    "peak_cap": 29000.0,
    "soft_limit_knee": 28000.0,
    "soft_limit_range": 4500.0,
}


def soft_limit_array(
    samples: np.ndarray,
    knee: float = 28000.0,
    range_val: float = 4500.0,
) -> np.ndarray:
    """Apply the firmware's smooth soft limiter and return int16 PCM samples."""
    x = np.asarray(samples, dtype=np.float32).copy()
    pos = x > knee
    if np.any(pos):
        excess = x[pos] - knee
        x[pos] = knee + excess / (1.0 + excess / range_val)

    neg = x < -knee
    if np.any(neg):
        excess = -knee - x[neg]
        x[neg] = -knee - excess / (1.0 + excess / range_val)

    return np.clip(np.trunc(x), -32768, 32767).astype(np.int16)


class RawAdcDspFilter:
    """Python replica of the ESP32-S3 MAX9814 DSP filter chain for raw 12-bit ADC samples."""

    def __init__(
        self,
        hp_alpha: float = ESP32_MIC_DSP_SETTINGS["hp_alpha"],
        lp_alpha: float = ESP32_MIC_DSP_SETTINGS["lp_alpha"],
        enable_soft_agc: bool = ESP32_MIC_DSP_SETTINGS["enable_soft_agc"],
        base_gain: float = ESP32_MIC_DSP_SETTINGS["base_gain"],
        min_gain: float = ESP32_MIC_DSP_SETTINGS["min_gain"],
        max_gain: float = ESP32_MIC_DSP_SETTINGS["max_gain"],
        target_rms: float = ESP32_MIC_DSP_SETTINGS["target_rms"],
        noise_floor_adc: float = ESP32_MIC_DSP_SETTINGS["noise_floor_adc"],
        agc_attack: float = ESP32_MIC_DSP_SETTINGS["agc_attack"],
        agc_release: float = ESP32_MIC_DSP_SETTINGS["agc_release"],
        peak_cap: float = ESP32_MIC_DSP_SETTINGS["peak_cap"],
        soft_limit_knee: float = ESP32_MIC_DSP_SETTINGS["soft_limit_knee"],
        soft_limit_range: float = ESP32_MIC_DSP_SETTINGS["soft_limit_range"],
        frame_size: int = ESP32_MIC_DSP_SETTINGS["samples_per_frame"],
        initial_dc: float | None = None,
    ) -> None:
        self.hp_alpha = float(hp_alpha)
        self.lp_alpha = float(lp_alpha)
        self.enable_soft_agc = bool(enable_soft_agc)
        self.base_gain = float(base_gain)
        self.min_gain = float(min_gain)
        self.max_gain = float(max_gain)
        self.target_rms = float(target_rms)
        self.noise_floor_adc = float(noise_floor_adc)
        self.agc_attack = float(agc_attack)
        self.agc_release = float(agc_release)
        self.peak_cap = float(peak_cap)
        self.soft_limit_knee = float(soft_limit_knee)
        self.soft_limit_range = float(soft_limit_range)
        self.frame_size = max(1, int(frame_size))

        self.dc_offset: float | None = float(initial_dc) if initial_dc is not None else None
        self.lp_state: float = 0.0
        self.current_gain: float = self.base_gain

    def process_frame(self, raw_adc: np.ndarray) -> np.ndarray:
        """Process one ADC frame (typically 256 samples) into int16 PCM."""
        raw = np.asarray(raw_adc, dtype=np.float32)
        n = len(raw)
        if n == 0:
            return np.empty(0, dtype=np.int16)

        if self.dc_offset is None:
            self.dc_offset = float(np.mean(raw))

        filtered = np.empty(n, dtype=np.float32)
        dc = self.dc_offset
        lp = self.lp_state
        hp_a = self.hp_alpha
        lp_a = self.lp_alpha

        for i in range(n):
            dc += (float(raw[i]) - dc) * hp_a
            hp = float(raw[i]) - dc
            lp += (hp - lp) * lp_a
            filtered[i] = lp

        self.dc_offset = dc
        self.lp_state = lp

        sum_sq = float(np.dot(filtered, filtered))
        frame_peak = float(np.max(np.abs(filtered)))

        if self.enable_soft_agc:
            frame_rms = math.sqrt(sum_sq / n)
            desired_gain = self.base_gain
            if frame_rms >= self.noise_floor_adc:
                desired_gain = self.target_rms / frame_rms
                desired_gain = max(self.min_gain, min(self.max_gain, desired_gain))
            if frame_peak > 1.0 and (frame_peak * desired_gain) > self.peak_cap:
                peak_cap_gain = max(self.min_gain, self.peak_cap / frame_peak)
                if peak_cap_gain < desired_gain:
                    desired_gain = peak_cap_gain
            alpha = self.agc_attack if desired_gain < self.current_gain else self.agc_release
            next_gain = self.current_gain + (desired_gain - self.current_gain) * alpha
        else:
            self.current_gain = self.base_gain
            next_gain = self.base_gain

        gain_step = (next_gain - self.current_gain) / float(n)
        gains = self.current_gain + gain_step * np.arange(1, n + 1, dtype=np.float32)
        out = soft_limit_array(
            filtered * gains,
            knee=self.soft_limit_knee,
            range_val=self.soft_limit_range,
        )
        self.current_gain = next_gain
        return out

    def process(self, raw_adc: np.ndarray) -> np.ndarray:
        """Process an arbitrary-length 12-bit ADC sample array in firmware-sized frames."""
        raw = np.asarray(raw_adc, dtype=np.float32)
        if len(raw) == 0:
            return np.empty(0, dtype=np.int16)
        chunks = [
            self.process_frame(raw[i : i + self.frame_size])
            for i in range(0, len(raw), self.frame_size)
        ]
        return np.concatenate(chunks)


class VoiceCallAudioFilter:
    """Optional lightweight post-filter for live PCM16 chunks.

    Defaults to pass-through (`gain=1.0`, `noise_gate_rms=0.0`, `dc_block=False`)
    because the ESP32-S3 firmware already applies HP+LP+SoftAGC+SoftLimiter on-chip.
    """

    def __init__(
        self,
        gain: float = 1.0,
        noise_gate_rms: float = 0.0,
        dc_block: bool = False,
        dc_alpha: float = 0.01,
        gate_attack: float = 0.6,
        gate_release: float = 0.15,
    ) -> None:
        self.gain = float(gain)
        self.noise_gate_rms = float(noise_gate_rms)
        self.dc_block = bool(dc_block)
        self.dc_alpha = float(dc_alpha)
        self.gate_attack = float(gate_attack)
        self.gate_release = float(gate_release)

        self._dc_state = 0.0
        self._gate_env = 1.0

    @property
    def is_passthrough(self) -> bool:
        return (not self.dc_block) and (self.noise_gate_rms <= 0.0) and (self.gain == 1.0)

    def process(self, pcm16_bytes: bytes) -> bytes:
        """Process little-endian int16 mono PCM bytes and return exact-length bytes."""
        if not pcm16_bytes or self.is_passthrough:
            return pcm16_bytes

        usable_len = len(pcm16_bytes) & ~1
        if usable_len == 0:
            return pcm16_bytes

        samples = np.frombuffer(pcm16_bytes[:usable_len], dtype="<i2").astype(np.float32)

        if self.dc_block:
            dc = self._dc_state
            a = self.dc_alpha
            for i in range(len(samples)):
                dc += (float(samples[i]) - dc) * a
                samples[i] -= dc
            self._dc_state = dc

        total_gain = self.gain
        if self.noise_gate_rms > 0.0:
            rms = float(np.sqrt(np.mean(samples * samples)))
            target_gate = 1.0 if rms >= self.noise_gate_rms else 0.0
            alpha = self.gate_attack if target_gate > self._gate_env else self.gate_release
            next_gate = self._gate_env + (target_gate - self._gate_env) * alpha
            gate_ramp = np.linspace(self._gate_env, next_gate, len(samples), dtype=np.float32)
            self._gate_env = next_gate
            samples = samples * (gate_ramp * total_gain)
        elif total_gain != 1.0:
            samples = samples * total_gain

        limited = soft_limit_array(samples)
        out_bytes = limited.astype("<i2").tobytes()
        if usable_len < len(pcm16_bytes):
            return out_bytes + pcm16_bytes[usable_len:]
        return out_bytes


def resolve_mic_port(port: str = "", exclude_ports: set[str] | None = None) -> str:
    """Resolve the ESP32-S3 mic COM port, avoiding collision with `exclude_ports`."""
    from serial.tools import list_ports  # type: ignore

    excluded = {p.strip().upper() for p in (exclude_ports or set()) if p and p.strip()}
    requested = (port or "").strip()

    if requested and requested.lower() != "auto":
        if requested.upper() in excluded:
            raise ValueError(
                f"MIC_PORT ({requested}) collides with excluded port ({', '.join(sorted(excluded))})."
            )
        return requested

    ports = list(list_ports.comports())
    candidates = [p for p in ports if p.device.upper() not in excluded]
    if not candidates:
        raise RuntimeError("No available COM ports found for ESP32-S3 mic.")

    # Prefer ESP32-S3 Native USB (0x303A) first, then common USB-UART bridges
    for vid in (0x303A, 0x1A86, 0x10C4):
        for p in candidates:
            if p.vid == vid:
                return p.device

    return candidates[0].device


class ESP32MicStream:
    """Callback-based 16 kHz PCM16 serial audio stream matching `sd.RawInputStream`."""

    SYNC_HEADER = b"PCM1"

    def __init__(
        self,
        port: str = "",
        baud: int = 921600,
        sample_rate: int = 16000,
        chunk_frames: int = 1024,
        callback: Callable[[bytes, int, Any, Any], None] | None = None,
        exclude_ports: set[str] | None = None,
        post_filter: VoiceCallAudioFilter | None = None,
        serial_factory: Callable[[str, int], Any] | None = None,
    ) -> None:
        self.requested_port = (port or "").strip()
        self.baud = int(baud)
        self.sample_rate = int(sample_rate)
        self.chunk_frames = int(chunk_frames)
        self.callback = callback
        self.exclude_ports = set(exclude_ports or set())
        self.post_filter = post_filter
        self.serial_factory = serial_factory

        self.port = ""
        self._ser: Any = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def _open_serial(self, target_port: str) -> Any:
        if self.serial_factory is not None:
            return self.serial_factory(target_port, self.baud)

        import serial  # type: ignore

        ser = serial.Serial()
        ser.port = target_port
        ser.baudrate = self.baud
        ser.timeout = 0.5
        ser.write_timeout = 1.0
        ser.dtr = True
        ser.rts = False
        ser.open()
        try:
            ser.set_buffer_size(rx_size=131072, tx_size=4096)
        except Exception:
            pass
        return ser

    def _wait_for_sync_header(self, timeout_sec: float = 4.0) -> bool:
        target = self.SYNC_HEADER
        match_idx = 0
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline and not self._stop_event.is_set():
            b = self._ser.read(1)
            if not b:
                continue
            val = b[0]
            if val == target[match_idx]:
                match_idx += 1
                if match_idx == len(target):
                    return True
            elif val == target[0]:
                match_idx = 1
            else:
                match_idx = 0
        return False

    def _reader_loop(self) -> None:
        chunk_bytes = self.chunk_frames * 2
        buf = bytearray()
        while not self._stop_event.is_set() and self._ser is not None:
            try:
                waiting = getattr(self._ser, "in_waiting", 0)
                to_read = min(4096, max(chunk_bytes - len(buf), waiting if waiting > 0 else 512))
                data = self._ser.read(to_read)
            except Exception:
                if self._stop_event.is_set():
                    break
                time.sleep(0.01)
                continue

            if not data:
                continue
            buf.extend(data)

            while len(buf) >= chunk_bytes:
                raw_chunk = bytes(buf[:chunk_bytes])
                del buf[:chunk_bytes]
                if self.post_filter is not None:
                    raw_chunk = self.post_filter.process(raw_chunk)
                if self.callback is not None:
                    self.callback(raw_chunk, self.chunk_frames, None, None)

    def start(self) -> "ESP32MicStream":
        if self._ser is not None:
            return self

        target_port = (
            self.requested_port
            if (self.requested_port and self.serial_factory is not None)
            else resolve_mic_port(self.requested_port, exclude_ports=self.exclude_ports)
        )
        ser = self._open_serial(target_port)
        self._ser = ser
        self.port = target_port
        self._stop_event.clear()

        try:
            time.sleep(0.4)
            ser.write(b"S")
            time.sleep(0.15)
            if hasattr(ser, "reset_input_buffer"):
                ser.reset_input_buffer()
            ser.write(b"R")

            if not self._wait_for_sync_header(timeout_sec=4.0):
                raise TimeoutError(
                    f"Did not receive 'PCM1' sync header from ESP32-S3 mic on {target_port}."
                )

            self._thread = threading.Thread(
                target=self._reader_loop,
                name="esp32-mic-reader",
                daemon=True,
            )
            self._thread.start()
            return self
        except Exception:
            self.stop()
            raise

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None

        if self._ser is not None:
            try:
                self._ser.write(b"S")
            except Exception:
                pass
            try:
                self._ser.close()
            except Exception:
                pass
            self._ser = None

    def __enter__(self) -> "ESP32MicStream":
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


def test_esp32_mic(
    port: str = "",
    baud: int = 921600,
    exclude_ports: set[str] | None = None,
) -> None:
    """Run the ESP32-S3 MAX9814 3-second diagnostic test ('T' command)."""
    import serial  # type: ignore

    target_port = resolve_mic_port(port, exclude_ports=exclude_ports)
    print(f"[ESP32-S3 MIC] Running diagnostic test on {target_port} @ {baud}...")
    with serial.Serial(
        target_port,
        baud,
        timeout=0.5,
        write_timeout=1.0,
    ) as ser:
        ser.dtr = True
        ser.rts = False
        time.sleep(0.4)
        ser.write(b"S")
        time.sleep(0.15)
        ser.reset_input_buffer()
        ser.write(b"T")

        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            raw_line = ser.readline()
            if not raw_line:
                continue
            line = raw_line.decode(errors="ignore").strip()
            if line:
                print(line)
                if "TEST_DONE" in line:
                    return
        print("[ESP32-S3 MIC] Timed out waiting for TEST_DONE.")


def record_esp32_mic_wav(
    out_path: str | Path = "esp32_mic_test.wav",
    seconds: float = 5.0,
    port: str = "",
    baud: int = 921600,
    play: bool = False,
    exclude_ports: set[str] | None = None,
) -> dict[str, Any]:
    """Record `seconds` of 16 kHz PCM16 mono audio from ESP32-S3 MAX9814 into a WAV file."""
    sample_rate = int(ESP32_MIC_DSP_SETTINGS["sample_rate"])
    target_bytes = max(2, int(round(seconds * sample_rate)) * 2)
    collected = bytearray()
    done_event = threading.Event()
    lock = threading.Lock()

    def _on_audio(indata: bytes, frames: int, time_info: Any, status: Any) -> None:
        with lock:
            if len(collected) < target_bytes:
                need = target_bytes - len(collected)
                collected.extend(indata[:need])
                if len(collected) >= target_bytes:
                    done_event.set()

    with ESP32MicStream(
        port=port,
        baud=baud,
        sample_rate=sample_rate,
        chunk_frames=512,
        callback=_on_audio,
        exclude_ports=exclude_ports,
    ) as mic:
        print(f"[ESP32-S3 MIC] Recording {seconds:.1f}s from {mic.port}... Speak now!")
        done_event.wait(timeout=max(5.0, seconds + 4.0))

    usable = len(collected) & ~1
    pcm_bytes = bytes(collected[:usable])
    out_file = Path(out_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_file), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)

    samples = np.frombuffer(pcm_bytes, dtype="<i2") if usable else np.empty(0, dtype=np.int16)
    rms = float(np.sqrt(np.mean(samples.astype(np.float64) ** 2))) if len(samples) else 0.0
    peak = int(np.max(np.abs(samples))) if len(samples) else 0
    peak_pct = (100.0 * peak) / 32768.0
    clipped = int(np.sum(np.abs(samples) >= 32760)) if len(samples) else 0

    stats = {
        "file": str(out_file),
        "samples": int(len(samples)),
        "rms": rms,
        "peak": peak,
        "peak_pct": peak_pct,
        "clipped": clipped,
    }
    print(
        f"Saved WAV: {out_file} | Samples={stats['samples']}, "
        f"RMS={rms:.1f}, Peak={peak} ({peak_pct:.1f}%), Clipped={clipped}"
    )

    if play and len(samples) > 0:
        print("Playing back recording...")
        sd.play(samples, sample_rate)
        sd.wait()

    return stats


@contextmanager
def open_mic_input_stream(
    audio_input: str = "esp32",
    mic_port: str = "",
    mic_baud: int = 921600,
    sample_rate: int = 16000,
    channels: int = 1,
    chunk_frames: int = 1024,
    callback: Callable[[bytes, int, Any, Any], None] | None = None,
    exclude_ports: set[str] | None = None,
    post_filter: VoiceCallAudioFilter | None = None,
) -> Iterator[tuple[Any, str]]:
    """Open either ESP32-S3 MAX9814 mic stream or laptop mic stream with fallback."""
    mode = (audio_input or "esp32").strip().lower()
    if mode in {"esp32", "esp32s3", "max9814"}:
        stream = ESP32MicStream(
            port=mic_port,
            baud=mic_baud,
            sample_rate=sample_rate,
            chunk_frames=chunk_frames,
            callback=callback,
            exclude_ports=exclude_ports,
            post_filter=post_filter,
        )
        try:
            stream.start()
        except Exception as exc:
            print(
                f"[MIC WARN] Could not open ESP32-S3 mic ({exc}) — falling back to laptop microphone."
            )
        else:
            try:
                yield stream, f"ESP32-S3 MAX9814 ({stream.port})"
            finally:
                stream.stop()
            return

    def _laptop_callback(indata: Any, frames: int, time_info: Any, status: Any) -> None:
        raw = bytes(indata)
        if post_filter is not None:
            raw = post_filter.process(raw)
        if callback is not None:
            callback(raw, frames, time_info, status)

    with sd.RawInputStream(
        samplerate=sample_rate,
        channels=channels,
        dtype="int16",
        blocksize=chunk_frames,
        callback=_laptop_callback,
    ) as sd_stream:
        yield sd_stream, "Laptop Mic"


def _main() -> None:
    parser = argparse.ArgumentParser(description="ESP32-S3 MAX9814 Mic utility")
    parser.add_argument("--test", action="store_true", help="Run 3s ESP32-S3 mic diagnostic test")
    parser.add_argument("--record", type=float, default=0.0, help="Record N seconds to WAV")
    parser.add_argument("--port", default="", help="COM port (default: auto-detect ESP32-S3)")
    parser.add_argument("--baud", type=int, default=921600, help="Serial baud rate")
    parser.add_argument("--out", default="esp32_mic_test.wav", help="Output WAV path")
    parser.add_argument("--play", action="store_true", help="Play back recorded WAV")
    args = parser.parse_args()

    if args.test:
        test_esp32_mic(port=args.port, baud=args.baud)
    elif args.record > 0:
        record_esp32_mic_wav(
            out_path=args.out,
            seconds=args.record,
            port=args.port,
            baud=args.baud,
            play=args.play,
        )
    else:
        parser.print_help()


if __name__ == "__main__":
    _main()
