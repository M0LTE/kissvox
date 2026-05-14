#!/usr/bin/env python3
"""voice_relay.py — Opus audio over a NinoTNC KISS link.

PoC streamer. See README.md for usage.
"""

from __future__ import annotations

import argparse
import logging
import math
import queue
import struct
import sys
import threading
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, Optional

import os

import numpy as np
import serial


def _resolve_libopus() -> Optional[str]:
    """Find libopus on Windows where opuslib's find_library() often fails.

    Search order:
    1. $VOICE_RELAY_LIBOPUS env var
    2. opus.dll / libopus-0.dll alongside this script
    3. pyogg's bundled opus.dll (if pyogg is installed)
    Returns the path, or None to fall through to opuslib's own loader.
    """
    candidates: list[Path] = []
    env = os.environ.get("VOICE_RELAY_LIBOPUS")
    if env:
        candidates.append(Path(env))
    here = Path(__file__).resolve().parent
    candidates += [here / "opus.dll", here / "libopus-0.dll", here / "libopus.dll"]
    try:
        import pyogg  # type: ignore
        candidates.append(Path(pyogg.__file__).parent / "opus.dll")
    except Exception:
        pass
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def _ensure_libopus_loadable() -> None:
    """If we can locate libopus, pre-load it and monkey-patch find_library
    so opuslib.api succeeds even when the DLL isn't on PATH."""
    import ctypes
    import ctypes.util

    path = _resolve_libopus()
    if not path:
        return
    try:
        ctypes.CDLL(path)
    except OSError:
        return
    real_find = ctypes.util.find_library

    def patched(name: str):
        if name == "opus":
            return path
        return real_find(name)

    ctypes.util.find_library = patched


_ensure_libopus_loadable()

# Optional imports guarded so --help works without them.
try:
    import sounddevice as sd
except Exception as e:  # pragma: no cover
    sd = None
    _sd_import_error = e
else:
    _sd_import_error = None

try:
    import opuslib
except Exception as e:  # pragma: no cover
    opuslib = None
    _opus_import_error = e
else:
    _opus_import_error = None

try:
    from pynput import keyboard as _pynput_keyboard
except Exception:  # pragma: no cover
    _pynput_keyboard = None


# ---------------------------------------------------------------------------
# KISS framing
# ---------------------------------------------------------------------------

FEND = 0xC0
FESC = 0xDB
TFEND = 0xDC
TFESC = 0xDD

KISS_DATA = 0x00
KISS_TXDELAY = 0x01
KISS_SETHW = 0x06

# NinoTNC SETHW offset: add 16 to the mode to make it non-persistent.
NINOTNC_SETHW_NONPERSIST = 16


def kiss_encode(cmd: int, payload: bytes, port: int = 0) -> bytes:
    """Wrap *payload* in a KISS frame for the given *cmd* on *port*."""
    hdr = (port & 0x0F) << 4 | (cmd & 0x0F)
    out = bytearray([FEND, hdr])
    for b in payload:
        if b == FEND:
            out += bytes((FESC, TFEND))
        elif b == FESC:
            out += bytes((FESC, TFESC))
        else:
            out.append(b)
    out.append(FEND)
    return bytes(out)


class KissDecoder:
    """Incremental KISS decoder. Feed bytes; iterate yields (cmd, payload)."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._in_frame = False
        self._escape = False

    def feed(self, data: bytes) -> Iterator[tuple[int, bytes]]:
        for b in data:
            if b == FEND:
                if self._in_frame and self._buf:
                    cmd = self._buf[0] & 0x0F
                    yield cmd, bytes(self._buf[1:])
                self._buf.clear()
                self._in_frame = True
                self._escape = False
            elif not self._in_frame:
                continue
            elif self._escape:
                self._buf.append(FEND if b == TFEND else FESC if b == TFESC else b)
                self._escape = False
            elif b == FESC:
                self._escape = True
            else:
                self._buf.append(b)


# ---------------------------------------------------------------------------
# AX.25 UI frame wrapper
#
# NinoTNC modes are AX.25/IL2P-aware: the modem wraps each KISS Data payload
# in HDLC (AX.25 framing + FCS) or IL2P + FEC. If the payload doesn't look
# like an AX.25 frame, the receiver-side modem won't pass it up. So we wrap
# our audio packets in a UI frame with arbitrary callsigns.
# ---------------------------------------------------------------------------


def _encode_callsign(call: str, ssid: int, is_last: bool, command_bit: bool) -> bytes:
    """7-byte AX.25 address field."""
    base = call.upper().ljust(6)[:6]
    out = bytearray(b << 1 for b in base.encode("ascii"))
    # SSID byte: C/H bit, RR=11 reserved, 4-bit SSID, last-address bit.
    ssid_byte = 0x60  # reserved bits always 1
    if command_bit:
        ssid_byte |= 0x80
    ssid_byte |= (ssid & 0x0F) << 1
    if is_last:
        ssid_byte |= 0x01
    out.append(ssid_byte)
    return bytes(out)


def wrap_ax25_ui(payload: bytes, src: str = "VOICE", src_ssid: int = 0, dst: str = "VOICE", dst_ssid: int = 1) -> bytes:
    """Wrap *payload* in a minimal AX.25 UI frame.

    Layout: dest(7) + src(7) + control(0x03 UI) + PID(0xF0 no L3) + info.
    NinoTNC firmware adds HDLC flags and FCS.
    """
    return (
        _encode_callsign(dst, dst_ssid, is_last=False, command_bit=True)
        + _encode_callsign(src, src_ssid, is_last=True, command_bit=False)
        + bytes((0x03, 0xF0))
        + payload
    )


AX25_HEADER_LEN = 16  # 7 + 7 + 1 + 1


def unwrap_ax25_ui(frame: bytes) -> Optional[bytes]:
    """Strip the AX.25 UI header. Returns the info field, or None if it
    doesn't look like a UI frame."""
    if len(frame) < AX25_HEADER_LEN:
        return None
    # Walk the address field looking for the last-address bit. Up to 8 addrs
    # (digipeated path), each 7 bytes. We only inserted 2.
    off = 0
    while off + 7 <= len(frame):
        ssid_byte = frame[off + 6]
        off += 7
        if ssid_byte & 0x01:
            break
        if off >= 7 * 8:
            return None
    if off + 2 > len(frame):
        return None
    control = frame[off]
    pid = frame[off + 1]
    if control != 0x03 or pid != 0xF0:
        return None
    return frame[off + 2 :]


# ---------------------------------------------------------------------------
# Audio packet format
#
# 1 byte   magic (0xA0 = audio v0)
# 1 byte   seq (rolling)
# 1 byte   n_frames
# repeat n_frames times:
#   1 byte len (length of opus frame in bytes; max 255)
#   <len bytes> raw opus frame
#
# Length-prefixed so we can ride VBR. Opus at 6 kbps produces ~10-25 byte
# frames; a single byte of length is comfortable.
# ---------------------------------------------------------------------------

AUDIO_MAGIC = 0xA0


def pack_audio(seq: int, frames: list[bytes]) -> bytes:
    if not frames:
        raise ValueError("no frames")
    if len(frames) > 255:
        raise ValueError("too many frames")
    out = bytearray((AUDIO_MAGIC, seq & 0xFF, len(frames)))
    for f in frames:
        if len(f) > 255:
            raise ValueError(f"opus frame too long ({len(f)}B) for 1-byte length prefix")
        out.append(len(f))
        out += f
    return bytes(out)


def unpack_audio(payload: bytes) -> Optional[tuple[int, list[bytes]]]:
    if len(payload) < 3 or payload[0] != AUDIO_MAGIC:
        return None
    seq = payload[1]
    n = payload[2]
    if n == 0:
        return None
    frames: list[bytes] = []
    off = 3
    for _ in range(n):
        if off >= len(payload):
            return None
        flen = payload[off]
        off += 1
        if off + flen > len(payload):
            return None
        frames.append(payload[off : off + flen])
        off += flen
    return seq, frames


# ---------------------------------------------------------------------------
# Audio sources / sinks
# ---------------------------------------------------------------------------

SAMPLE_RATE = 48000  # Opus operates natively at 48k.
FRAME_DURATION_MS = 20
SAMPLES_PER_FRAME = SAMPLE_RATE * FRAME_DURATION_MS // 1000  # 960


@dataclass
class AudioSource:
    """Produces 20ms int16 mono frames as bytes via get_frame()."""

    def get_frame(self) -> Optional[bytes]:
        raise NotImplementedError

    def close(self) -> None:
        pass


@dataclass
class AudioSink:
    """Consumes 20ms int16 mono frames. None = lost frame (PLC opportunity)."""

    def put_frame(self, frame: Optional[bytes]) -> None:
        raise NotImplementedError

    def close(self) -> None:
        pass


class MicSource(AudioSource):
    def __init__(self, device: Optional[str] = None) -> None:
        if sd is None:
            raise RuntimeError(f"sounddevice unavailable: {_sd_import_error}")
        self._q: queue.Queue[bytes] = queue.Queue(maxsize=100)

        def cb(indata, frames, time_info, status):
            if status:
                logging.debug("mic status: %s", status)
            # indata is float32 mono. Convert to int16 PCM.
            pcm = np.clip(indata[:, 0] * 32767.0, -32768, 32767).astype(np.int16)
            try:
                self._q.put_nowait(pcm.tobytes())
            except queue.Full:
                pass  # drop on overrun

        self._stream = sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="float32",
            blocksize=SAMPLES_PER_FRAME,
            device=device,
            callback=cb,
        )
        self._stream.start()

    def get_frame(self) -> Optional[bytes]:
        try:
            return self._q.get(timeout=0.5)
        except queue.Empty:
            return None

    def close(self) -> None:
        self._stream.stop()
        self._stream.close()


class SpeakerSink(AudioSink):
    def __init__(self, device: Optional[str] = None) -> None:
        if sd is None:
            raise RuntimeError(f"sounddevice unavailable: {_sd_import_error}")
        # Output queue feeds the callback. ~1s buffer to ride out jitter.
        self._q: queue.Queue[bytes] = queue.Queue(maxsize=50)

        def cb(outdata, frames, time_info, status):
            if status:
                logging.debug("speaker status: %s", status)
            try:
                frame_bytes = self._q.get_nowait()
                samples = np.frombuffer(frame_bytes, dtype=np.int16).astype(np.float32) / 32767.0
                outdata[: len(samples), 0] = samples
                if len(samples) < frames:
                    outdata[len(samples) :, 0] = 0.0
            except queue.Empty:
                outdata.fill(0.0)

        self._stream = sd.OutputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="float32",
            blocksize=SAMPLES_PER_FRAME,
            device=device,
            callback=cb,
        )
        self._stream.start()

    def put_frame(self, frame: Optional[bytes]) -> None:
        if frame is None:
            # Lost frame: enqueue silence (Opus PLC already filled this in
            # via the decoder's lost-packet path before we got here, so the
            # actual lost-audio handling is in the RX loop).
            frame = bytes(SAMPLES_PER_FRAME * 2)
        try:
            self._q.put_nowait(frame)
        except queue.Full:
            logging.debug("speaker queue full; dropping")

    def close(self) -> None:
        # Drain briefly so the tail of audio plays out.
        deadline = time.time() + 0.5
        while not self._q.empty() and time.time() < deadline:
            time.sleep(0.02)
        self._stream.stop()
        self._stream.close()


class ToneSource(AudioSource):
    """Sine-wave source for closed-loop testing."""

    def __init__(self, freq_hz: float, duration_s: float) -> None:
        n_samples = int(duration_s * SAMPLE_RATE)
        t = np.arange(n_samples) / SAMPLE_RATE
        pcm = (np.sin(2 * math.pi * freq_hz * t) * 0.5 * 32767).astype(np.int16)
        self._frames: list[bytes] = [
            pcm[i : i + SAMPLES_PER_FRAME].tobytes()
            for i in range(0, len(pcm) - SAMPLES_PER_FRAME + 1, SAMPLES_PER_FRAME)
        ]
        self._idx = 0
        # Add a trailing 200ms of silence so we know when transmission ends.
        silence = bytes(SAMPLES_PER_FRAME * 2)
        self._frames += [silence] * 10
        self._exhausted_at: Optional[float] = None

    def get_frame(self) -> Optional[bytes]:
        if self._idx >= len(self._frames):
            if self._exhausted_at is None:
                self._exhausted_at = time.time()
            return None
        f = self._frames[self._idx]
        self._idx += 1
        # Pace ourselves at real-time so packet timing matches a real mic.
        time.sleep(FRAME_DURATION_MS / 1000.0)
        return f


class WavFileSource(AudioSource):
    def __init__(self, path: str) -> None:
        self._wav = wave.open(path, "rb")
        if self._wav.getnchannels() != 1:
            raise ValueError("wav source must be mono")
        self._src_rate = self._wav.getframerate()
        self._sampwidth = self._wav.getsampwidth()
        if self._sampwidth != 2:
            raise ValueError("wav source must be 16-bit PCM")
        # Pre-resample to 48k for Opus. Crude linear interpolation is fine for
        # a PoC; we're not chasing audiophile fidelity.
        raw = self._wav.readframes(self._wav.getnframes())
        src = np.frombuffer(raw, dtype=np.int16)
        if self._src_rate != SAMPLE_RATE:
            ratio = SAMPLE_RATE / self._src_rate
            new_len = int(len(src) * ratio)
            xp = np.linspace(0, len(src) - 1, new_len)
            src = np.interp(xp, np.arange(len(src)), src.astype(np.float32)).astype(np.int16)
        self._samples = src
        self._idx = 0

    def get_frame(self) -> Optional[bytes]:
        if self._idx + SAMPLES_PER_FRAME > len(self._samples):
            return None
        out = self._samples[self._idx : self._idx + SAMPLES_PER_FRAME].tobytes()
        self._idx += SAMPLES_PER_FRAME
        time.sleep(FRAME_DURATION_MS / 1000.0)
        return out

    def close(self) -> None:
        self._wav.close()


class WavFileSink(AudioSink):
    def __init__(self, path: str) -> None:
        self._wav = wave.open(path, "wb")
        self._wav.setnchannels(1)
        self._wav.setsampwidth(2)
        self._wav.setframerate(SAMPLE_RATE)

    def put_frame(self, frame: Optional[bytes]) -> None:
        if frame is None:
            frame = bytes(SAMPLES_PER_FRAME * 2)
        self._wav.writeframes(frame)

    def close(self) -> None:
        self._wav.close()


class NullSink(AudioSink):
    def put_frame(self, frame: Optional[bytes]) -> None:
        pass


class NullSource(AudioSource):
    def get_frame(self) -> Optional[bytes]:
        time.sleep(FRAME_DURATION_MS / 1000.0)
        return None


def build_source(spec: str, device: Optional[str]) -> AudioSource:
    if spec == "mic":
        return MicSource(device=device)
    if spec == "null":
        return NullSource()
    if spec.startswith("tone:"):
        parts = spec.split(":")
        freq = float(parts[1])
        duration = float(parts[2]) if len(parts) > 2 else 3.0
        return ToneSource(freq, duration)
    if spec.startswith("wav:"):
        return WavFileSource(spec[4:])
    raise ValueError(f"unknown source spec: {spec}")


def build_sink(spec: str, device: Optional[str]) -> AudioSink:
    if spec == "speaker":
        return SpeakerSink(device=device)
    if spec == "null":
        return NullSink()
    if spec.startswith("wav:"):
        return WavFileSink(spec[4:])
    raise ValueError(f"unknown sink spec: {spec}")


# ---------------------------------------------------------------------------
# PTT (transmit-enable) sources
# ---------------------------------------------------------------------------


class PttBase:
    """Returns True from is_active() while the user wants to transmit."""

    def is_active(self) -> bool:
        return False

    def close(self) -> None:
        pass


class AlwaysOnPtt(PttBase):
    def is_active(self) -> bool:
        return True


class SpacePtt(PttBase):
    """Hold space to talk."""

    def __init__(self) -> None:
        if _pynput_keyboard is None:
            raise RuntimeError("pynput not available; pip install pynput or use --ptt cli")
        self._held = False

        def on_press(key):
            if key == _pynput_keyboard.Key.space:
                self._held = True

        def on_release(key):
            if key == _pynput_keyboard.Key.space:
                self._held = False

        self._listener = _pynput_keyboard.Listener(on_press=on_press, on_release=on_release)
        self._listener.daemon = True
        self._listener.start()

    def is_active(self) -> bool:
        return self._held

    def close(self) -> None:
        self._listener.stop()


class TogglePtt(PttBase):
    """Press space to toggle TX on/off."""

    def __init__(self) -> None:
        if _pynput_keyboard is None:
            raise RuntimeError("pynput not available")
        self._on = False

        def on_press(key):
            if key == _pynput_keyboard.Key.space:
                self._on = not self._on
                logging.info("PTT %s", "ON" if self._on else "OFF")

        self._listener = _pynput_keyboard.Listener(on_press=on_press)
        self._listener.daemon = True
        self._listener.start()

    def is_active(self) -> bool:
        return self._on

    def close(self) -> None:
        self._listener.stop()


class CliTogglePtt(PttBase):
    """Press Enter at the terminal to toggle. Survives without pynput."""

    def __init__(self) -> None:
        self._on = False
        t = threading.Thread(target=self._reader, daemon=True)
        t.start()

    def _reader(self) -> None:
        while True:
            try:
                sys.stdin.readline()
            except Exception:
                return
            self._on = not self._on
            print(f"\n[PTT {'ON' if self._on else 'OFF'}]\n", file=sys.stderr)

    def is_active(self) -> bool:
        return self._on


def build_ptt(spec: str) -> PttBase:
    if spec == "always":
        return AlwaysOnPtt()
    if spec == "space":
        return SpacePtt()
    if spec == "toggle":
        return TogglePtt()
    if spec == "cli":
        return CliTogglePtt()
    raise ValueError(f"unknown ptt spec: {spec}")


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------


@dataclass
class RxStats:
    packets: int = 0
    audio_frames: int = 0
    seq_gaps: int = 0
    last_seq: Optional[int] = None
    bytes_in: int = 0


@dataclass
class TxStats:
    packets: int = 0
    audio_frames: int = 0
    bytes_out: int = 0


# ---------------------------------------------------------------------------
# Main loops
# ---------------------------------------------------------------------------


def tx_loop(
    ser: serial.Serial,
    source: AudioSource,
    encoder,  # opuslib.Encoder
    ptt: PttBase,
    bitrate: int,
    frames_per_packet: int,
    stop_event: threading.Event,
    stats: TxStats,
    wrap_ax25: bool = False,
) -> None:
    """Pull PCM from *source*, encode Opus when PTT is active, send KISS Data."""
    seq = 0
    frame_buf: list[bytes] = []
    nominal_bpf = bitrate // 8 // (1000 // FRAME_DURATION_MS)
    logging.info(
        "tx: opus %d bps (~%d bytes/frame nominal, VBR); %d frames per KISS packet (%d ms)",
        bitrate,
        nominal_bpf,
        frames_per_packet,
        frames_per_packet * FRAME_DURATION_MS,
    )

    while not stop_event.is_set():
        pcm = source.get_frame()
        if pcm is None:
            # Source exhausted (tone/wav) — flush any partial packet and idle.
            if frame_buf and ptt.is_active():
                _flush(ser, seq, frame_buf, stats)
                seq = (seq + 1) & 0xFF
                frame_buf = []
            time.sleep(0.01)
            continue

        if not ptt.is_active():
            # Drop the frame; PTT off.
            if frame_buf:
                frame_buf = []
            continue

        # Flush a partial packet that sat through the end-of-source path above.
        if pcm is None:
            continue

        try:
            encoded = encoder.encode(pcm, SAMPLES_PER_FRAME)
        except Exception as e:
            logging.error("opus encode failed: %s", e)
            continue

        frame_buf.append(encoded)
        stats.audio_frames += 1

        if len(frame_buf) >= frames_per_packet:
            _flush(ser, seq, frame_buf, stats, wrap_ax25=wrap_ax25)
            seq = (seq + 1) & 0xFF
            frame_buf = []


def _flush(ser: serial.Serial, seq: int, frames: list[bytes], stats: TxStats, wrap_ax25: bool = False) -> None:
    payload = pack_audio(seq, frames)
    if wrap_ax25:
        payload = wrap_ax25_ui(payload)
    framed = kiss_encode(KISS_DATA, payload)
    try:
        ser.write(framed)
        stats.packets += 1
        stats.bytes_out += len(framed)
    except Exception as e:
        logging.error("serial write failed: %s", e)


def rx_loop(
    ser: serial.Serial,
    sink: AudioSink,
    decoder,  # opuslib.Decoder
    stop_event: threading.Event,
    stats: RxStats,
    wrap_ax25: bool = False,
) -> None:
    """Read KISS frames; decode Opus into the sink."""
    kiss = KissDecoder()
    while not stop_event.is_set():
        try:
            chunk = ser.read(1024)
        except serial.SerialException as e:
            logging.error("serial read failed: %s", e)
            return
        if not chunk:
            continue
        stats.bytes_in += len(chunk)
        for cmd, payload in kiss.feed(chunk):
            if cmd != KISS_DATA:
                continue
            inner = payload
            if wrap_ax25:
                unwrapped = unwrap_ax25_ui(payload)
                if unwrapped is None:
                    logging.debug("rx: non-UI frame (%dB), skipping", len(payload))
                    continue
                inner = unwrapped
            unpacked = unpack_audio(inner)
            if unpacked is None:
                logging.debug("rx: non-audio payload (%dB), skipping", len(inner))
                continue
            seq, frames = unpacked
            stats.packets += 1

            # Sequence-gap detection: feed PLC for missing packets.
            if stats.last_seq is not None:
                expected = (stats.last_seq + 1) & 0xFF
                gap = (seq - expected) & 0xFF
                if 0 < gap < 64:  # reasonable lookahead; ignore wild jumps
                    stats.seq_gaps += gap
                    for _ in range(gap):
                        # One PLC call per packet's worth of frames.
                        for _ in range(len(frames)):
                            try:
                                plc_pcm = decoder.decode(None, SAMPLES_PER_FRAME, decode_fec=False)
                                sink.put_frame(plc_pcm)
                            except Exception:
                                sink.put_frame(None)
            stats.last_seq = seq

            for frame in frames:
                try:
                    pcm = decoder.decode(frame, SAMPLES_PER_FRAME, decode_fec=False)
                    sink.put_frame(pcm)
                    stats.audio_frames += 1
                except Exception as e:
                    logging.debug("opus decode failed: %s", e)
                    sink.put_frame(None)


def reporter(
    stop_event: threading.Event, tx_stats: TxStats, rx_stats: RxStats, interval: float = 1.0
) -> None:
    last = TxStats(), RxStats()
    while not stop_event.is_set():
        time.sleep(interval)
        tdp = tx_stats.packets - last[0].packets
        tdb = tx_stats.bytes_out - last[0].bytes_out
        rdp = rx_stats.packets - last[1].packets
        rdg = rx_stats.seq_gaps - last[1].seq_gaps
        rdf = rx_stats.audio_frames - last[1].audio_frames
        rdb = rx_stats.bytes_in - last[1].bytes_in
        print(
            f"[{time.strftime('%H:%M:%S')}] "
            f"tx {tdp:>3}pkt {tdb:>5}B/s | "
            f"rx {rdp:>3}pkt {rdb:>5}B/s {rdf:>3}af gaps+{rdg}",
            file=sys.stderr,
            flush=True,
        )
        last = TxStats(packets=tx_stats.packets, bytes_out=tx_stats.bytes_out), RxStats(
            packets=rx_stats.packets,
            audio_frames=rx_stats.audio_frames,
            seq_gaps=rx_stats.seq_gaps,
            bytes_in=rx_stats.bytes_in,
        )


def send_kiss_setup(ser: serial.Serial, mode: int, txdelay_ms: int) -> None:
    # TXDELAY (units of 10 ms).
    txdelay_units = max(0, min(255, txdelay_ms // 10))
    ser.write(kiss_encode(KISS_TXDELAY, bytes([txdelay_units])))
    # NinoTNC SETHW with +16 for non-persistent.
    mode_byte = (mode + NINOTNC_SETHW_NONPERSIST) & 0xFF
    ser.write(kiss_encode(KISS_SETHW, bytes([mode_byte])))
    logging.info("kiss setup sent: TXDELAY=%dms, SETHW mode=%d (+16 nonpersist)", txdelay_ms, mode)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port")
    ap.add_argument("--baud", type=int, default=57600)
    ap.add_argument("--mode", type=int, default=1)
    ap.add_argument("--no-set-mode", action="store_true")
    ap.add_argument("--txdelay-ms", type=int, default=50)
    ap.add_argument("--bitrate", type=int, default=6000)
    ap.add_argument("--frames-per-packet", type=int, default=10)
    ap.add_argument("--input", default="mic")
    ap.add_argument("--output", default="speaker")
    ap.add_argument("--ptt", choices=["space", "toggle", "cli", "always"], default="space")
    ap.add_argument("--auto-tx", action="store_true", help="alias for --ptt always")
    ap.add_argument("--input-device")
    ap.add_argument("--output-device")
    ap.add_argument("--list-devices", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--ax25", action="store_true", help="wrap each audio packet in an AX.25 UI frame (for interop with AX.25 receivers; not needed modem-to-modem)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )

    if args.list_devices:
        if sd is None:
            print(f"sounddevice not available: {_sd_import_error}", file=sys.stderr)
            return 1
        print(sd.query_devices())
        return 0

    if opuslib is None:
        print(f"opuslib not available: {_opus_import_error}", file=sys.stderr)
        print("Try: pip install opuslib", file=sys.stderr)
        return 1

    if not args.port:
        print("--port is required (unless --list-devices)", file=sys.stderr)
        return 2

    if args.auto_tx:
        args.ptt = "always"

    encoder = opuslib.Encoder(SAMPLE_RATE, 1, opuslib.APPLICATION_VOIP)
    encoder.bitrate = args.bitrate
    # CBR keeps frame size predictable.
    try:
        encoder._set_vbr(0)
    except AttributeError:
        # opuslib python wrapper API drift; try the ctl interface.
        try:
            from opuslib.api import encoder as _enc_api, ctl as _ctl
            _enc_api.encoder_ctl(encoder._state, _ctl.set_vbr, 0)
        except Exception as e:
            logging.warning("could not disable VBR: %s", e)

    decoder = opuslib.Decoder(SAMPLE_RATE, 1)

    # Open serial port. Short read timeout so the rx loop can poll the stop flag.
    ser = serial.Serial(args.port, baudrate=args.baud, timeout=0.1, write_timeout=2.0)
    try:
        if not args.no_set_mode:
            send_kiss_setup(ser, args.mode, args.txdelay_ms)
            time.sleep(0.5)  # let modem settle after SETHW

        source = build_source(args.input, args.input_device)
        sink = build_sink(args.output, args.output_device)
        ptt = build_ptt(args.ptt)

        stop = threading.Event()
        tx_stats = TxStats()
        rx_stats = RxStats()
        threads = []

        wrap = args.ax25
        # RX is unconditional; TX runs only if source != null.
        threads.append(threading.Thread(target=rx_loop, args=(ser, sink, decoder, stop, rx_stats, wrap), daemon=True))
        if not isinstance(source, NullSource):
            threads.append(
                threading.Thread(
                    target=tx_loop,
                    args=(ser, source, encoder, ptt, args.bitrate, args.frames_per_packet, stop, tx_stats, wrap),
                    daemon=True,
                )
            )
        if args.report:
            threads.append(threading.Thread(target=reporter, args=(stop, tx_stats, rx_stats), daemon=True))

        for t in threads:
            t.start()

        if args.ptt == "space":
            print("hold SPACE to transmit; Ctrl+C to quit", file=sys.stderr)
        elif args.ptt == "toggle":
            print("press SPACE to toggle TX; Ctrl+C to quit", file=sys.stderr)
        elif args.ptt == "cli":
            print("press Enter at the terminal to toggle TX; Ctrl+C to quit", file=sys.stderr)
        else:
            print("continuous TX; Ctrl+C to quit", file=sys.stderr)

        try:
            while True:
                time.sleep(0.5)
        except KeyboardInterrupt:
            print("\nshutting down", file=sys.stderr)
        finally:
            stop.set()
            for t in threads:
                t.join(timeout=1.0)
            try:
                ptt.close()
            except Exception:
                pass
            try:
                source.close()
            except Exception:
                pass
            try:
                sink.close()
            except Exception:
                pass

        print(
            f"\ntx: {tx_stats.packets} packets, {tx_stats.audio_frames} audio frames, {tx_stats.bytes_out}B",
            file=sys.stderr,
        )
        print(
            f"rx: {rx_stats.packets} packets, {rx_stats.audio_frames} audio frames, gaps={rx_stats.seq_gaps}",
            file=sys.stderr,
        )
        return 0
    finally:
        try:
            ser.close()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
