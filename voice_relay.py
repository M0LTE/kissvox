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
    import pycodec2  # type: ignore
except Exception as e:  # pragma: no cover
    pycodec2 = None
    _codec2_import_error = e
else:
    _codec2_import_error = None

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
KISS_PERSIST = 0x02
KISS_SLOTTIME = 0x03
KISS_SETHW = 0x06

# NinoTNC SETHW offset: add 16 to the mode to make it non-persistent.
NINOTNC_SETHW_NONPERSIST = 16

# Raw on-air bps for each NinoTNC mode, from wiki.oarc.uk/packet:ninotnc.
# Used to auto-pick an Opus bitrate that fits the channel.
NINOTNC_MODE_BPS = {
    0: 9600,   1: 19200,  2: 9600,   3: 9600,
    4: 4800,   5: 3600,   6: 1200,   7: 1200,
    8: 300,    9: 600,   10: 1200,  11: 2400,
    12: 300,  13: 300,   14: 300,
    # 15 is the SETHW config mode; no payload bps.
}


def auto_opus_bitrate(mode: int) -> int:
    """Pick an Opus bitrate that fits alongside KISS/IL2P/AX.25 framing and
    TXDELAY in the chosen NinoTNC mode. Targets ~30% of raw channel bps,
    rounded down to the nearest 500. Empirically 6 kbps works on mode 1
    (19200 bps), i.e. ~31%, so this preserves that headroom across modes."""
    raw = NINOTNC_MODE_BPS.get(mode)
    if raw is None:
        return 6000
    target = int(raw * 0.30)
    target = int(round(target / 500.0)) * 500  # nearest 500 (so mode 1 -> 6000)
    return max(500, target)


# Codec2 mode bps values supported by pycodec2 (which keys its internal
# _MODES dict by bps). 700 is the 700C variant in current libcodec2.
CODEC2_MODE_CONSTANTS = {3200, 2400, 1600, 1400, 1300, 1200, 700}
CODEC2_AUTO_MODES_BPS = (3200, 2400, 1600, 1400, 1300, 1200, 700)  # high to low


def auto_codec2_mode(mode: int) -> int:
    """Pick the highest Codec2 mode bps that comfortably fits the channel.
    Codec2's 40 ms frames keep per-packet overhead low, so we allow ~35%
    of raw bps. Falls back to 700C if nothing fits."""
    raw = NINOTNC_MODE_BPS.get(mode)
    if raw is None:
        return 1200
    target = int(raw * 0.35)
    for c2 in CODEC2_AUTO_MODES_BPS:
        if c2 <= target:
            return c2
    return 700


def auto_pick_codec(mode: int) -> tuple[str, int]:
    """Return (codec_name, codec_param) for the chosen NinoTNC mode,
    derived empirically from closed-loop testing across two cross-wired
    NinoTNCs (see loop_test_out/). Each pick is the highest-scoring
    config that delivered ≥90% RX coverage on an 8-second clip — i.e.
    won't randomly drop chunks of speech.

    Summary:
      - raw >= 9600 (modes 0, 1, 2, 3): Opus 6000 — score ~0.73-0.75, 91-94% rx
      - raw 4800 (mode 4): Opus 4500 — score 0.545, 91% rx (Opus 6000
        saturates this channel to 75% rx and is dropped)
      - raw 3600 (mode 5): Codec2 1200 — score 0.297, 97% rx (any Opus
        config falls below 90% here)
      - raw <= 2400 (modes 6+): Codec2 700 — score 0.18, 97-100% rx.
        Mode 6 is the bandwidth edge for intelligibility; modes 7+ are
        below the 90% threshold even with this pick and aren't
        recommended for actual voice use (mode 7 specifically suffers
        from IL2P-without-CRC corrupting our packet magic byte)."""
    raw = NINOTNC_MODE_BPS.get(mode)
    if raw is None:
        return ("opus", 6000)
    if raw >= 9600:
        return ("opus", 6000)
    if raw >= 4800:
        return ("opus", 4500)
    if raw >= 3600:
        return ("codec2", 1200)
    return ("codec2", 700)


# Modes that delivered ≥90% RX coverage with their auto-pick config in
# closed-loop testing. Other modes still get a best-effort pick but
# voice intelligibility is marginal-to-none — we warn the user at
# startup.
RELIABLE_MODES = frozenset({0, 1, 2, 3, 4, 5, 6})


# Mode/codec announce frame. TX side optionally sends this on a control
# channel (default NinoTNC mode 6 = 1200 AFSK AX.25, the most-likely-to-
# work mode that doesn't need IL2P framing) so that an RX in --mode auto
# can pick up the audio-mode parameters without out-of-band coordination.
KISSVOX_ID_MAGIC = b"KV"
KISSVOX_ID_VERSION = 1
KISSVOX_ID_DST = "KSVOX"  # AX.25 destination address for the announce


def make_id_frame(callsign: str, audio_mode: int, codec_name: str, codec_param: int) -> bytes:
    """Build an AX.25 UI frame announcing the audio mode + codec config."""
    codec_id = 0 if codec_name == "opus" else 1
    info = (
        KISSVOX_ID_MAGIC
        + bytes([KISSVOX_ID_VERSION, audio_mode & 0x0F, codec_id])
        + (codec_param & 0xFFFF).to_bytes(2, "big")
    )
    # Strip any SSID suffix in the callsign (we encode SSID separately).
    src_base = callsign.split("-")[0]
    src_ssid = 0
    if "-" in callsign:
        try:
            src_ssid = int(callsign.split("-")[1]) & 0x0F
        except ValueError:
            pass
    return wrap_ax25_ui(info, src=src_base, src_ssid=src_ssid, dst=KISSVOX_ID_DST, dst_ssid=0)


def parse_id_frame(payload: bytes) -> Optional[tuple[str, int, str, int]]:
    """Try to parse a KISSVOX announce frame. Returns
    (src_callsign, audio_mode, codec_name, codec_param) or None."""
    parsed = parse_ax25_ui(payload)
    if parsed is None:
        return None
    info, src, _dst = parsed
    if len(info) < 7 or info[:2] != KISSVOX_ID_MAGIC:
        return None
    if info[2] != KISSVOX_ID_VERSION:
        return None
    audio_mode = info[3] & 0x0F
    codec_id = info[4]
    codec_param = int.from_bytes(info[5:7], "big")
    codec_name = "opus" if codec_id == 0 else "codec2"
    return src, audio_mode, codec_name, codec_param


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


def _decode_ax25_callsign(addr7: bytes) -> str:
    """Decode a 7-byte AX.25 address field into 'CALL' or 'CALL-N'."""
    chars = []
    for b in addr7[:6]:
        c = chr(b >> 1)
        if c != " ":
            chars.append(c)
    ssid = (addr7[6] >> 1) & 0x0F
    base = "".join(chars)
    return f"{base}-{ssid}" if ssid else base


def parse_ax25_ui(frame: bytes) -> Optional[tuple[bytes, str, str]]:
    """Parse a UI frame. Returns (info_field, src_callsign, dst_callsign) or
    None if it's not a UI frame."""
    if len(frame) < AX25_HEADER_LEN:
        return None
    addrs: list[bytes] = []
    off = 0
    while off + 7 <= len(frame):
        addrs.append(frame[off : off + 7])
        if frame[off + 6] & 0x01:
            off += 7
            break
        off += 7
        if off >= 7 * 8:
            return None
    if off + 2 > len(frame) or len(addrs) < 2:
        return None
    if frame[off] != 0x03 or frame[off + 1] != 0xF0:
        return None
    return frame[off + 2 :], _decode_ax25_callsign(addrs[1]), _decode_ax25_callsign(addrs[0])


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


def _pace_to_deadline(deadline: float) -> None:
    """Sleep until *deadline* (perf_counter seconds). Windows' time.sleep
    is granular to ~15.6 ms, so we sleep most of the way then busy-wait
    the final 2 ms to avoid systematically lagging real-time."""
    now = time.perf_counter()
    if now >= deadline:
        return
    coarse = deadline - now - 0.002
    if coarse > 0:
        time.sleep(coarse)
    while time.perf_counter() < deadline:
        pass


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
        self._start: Optional[float] = None

    def get_frame(self) -> Optional[bytes]:
        if self._idx >= len(self._frames):
            if self._exhausted_at is None:
                self._exhausted_at = time.time()
            return None
        f = self._frames[self._idx]
        # Deadline-paced so we don't lag real-time on Windows.
        if self._start is None:
            self._start = time.perf_counter()
        _pace_to_deadline(self._start + (self._idx + 1) * (FRAME_DURATION_MS / 1000.0))
        self._idx += 1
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
        self._frame_count = 0
        self._start: Optional[float] = None

    def get_frame(self) -> Optional[bytes]:
        if self._idx + SAMPLES_PER_FRAME > len(self._samples):
            return None
        out = self._samples[self._idx : self._idx + SAMPLES_PER_FRAME].tobytes()
        self._idx += SAMPLES_PER_FRAME
        if self._start is None:
            self._start = time.perf_counter()
        self._frame_count += 1
        _pace_to_deadline(self._start + self._frame_count * (FRAME_DURATION_MS / 1000.0))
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


class AudioCodec:
    """Abstracts Opus vs Codec2. The TX feeds 20 ms@48 k int16 PCM frames
    into encode(); when a codec frame is ready (immediately for Opus, every
    other call for Codec2's 40 ms framing) it returns the encoded bytes.
    decode() returns one or more 20 ms@48 k PCM frames per encoded frame."""

    name: str = "abstract"
    frame_duration_ms: int = FRAME_DURATION_MS

    def encode(self, pcm_20ms_48k: bytes) -> Optional[bytes]:
        raise NotImplementedError

    def decode(self, encoded: bytes) -> list[bytes]:
        raise NotImplementedError

    def decode_lost(self) -> list[bytes]:
        raise NotImplementedError


class OpusCodec(AudioCodec):
    frame_duration_ms = FRAME_DURATION_MS  # 20

    def __init__(self, bitrate: int) -> None:
        if opuslib is None:
            raise RuntimeError(f"opuslib not available: {_opus_import_error}")
        self.name = f"opus-{bitrate}"
        self.bitrate = bitrate
        self._enc = opuslib.Encoder(SAMPLE_RATE, 1, opuslib.APPLICATION_VOIP)
        self._enc.bitrate = bitrate
        try:
            self._enc._set_vbr(0)
        except AttributeError:
            try:
                from opuslib.api import encoder as _enc_api, ctl as _ctl
                _enc_api.encoder_ctl(self._enc._state, _ctl.set_vbr, 0)
            except Exception as e:
                logging.warning("could not disable VBR: %s", e)
        self._dec = opuslib.Decoder(SAMPLE_RATE, 1)

    def encode(self, pcm: bytes) -> Optional[bytes]:
        return self._enc.encode(pcm, SAMPLES_PER_FRAME)

    def decode(self, encoded: bytes) -> list[bytes]:
        return [self._dec.decode(encoded, SAMPLES_PER_FRAME, decode_fec=False)]

    def decode_lost(self) -> list[bytes]:
        try:
            return [self._dec.decode(None, SAMPLES_PER_FRAME, decode_fec=False)]
        except Exception:
            return [bytes(SAMPLES_PER_FRAME * 2)]


CODEC2_RATE = 8000


def _resample_int16(src: np.ndarray, dst_len: int) -> np.ndarray:
    """Linear-interp resample of an int16 mono array. Aliasing-prone but
    fine for voice in the 300–3400 Hz range."""
    if len(src) == dst_len:
        return src
    xp = np.linspace(0, len(src) - 1, dst_len)
    return np.interp(xp, np.arange(len(src)), src.astype(np.float32)).astype(np.int16)


class Codec2Codec(AudioCodec):
    """Codec2 wrapper. Frame duration is mode-dependent: 3200/2400 use 20 ms
    frames (160 samples@8 k), everything else uses 40 ms (320 samples@8 k).
    We buffer host-side 20 ms@48 k PCM frames as needed to feed one codec
    frame, and on decode emit the matching number of 20 ms@48 k chunks."""

    def __init__(self, mode_bps: int) -> None:
        if pycodec2 is None:
            raise RuntimeError(
                f"pycodec2 not available: {_codec2_import_error}. "
                "Try: pip install pycodec2 (needs libcodec2). On Windows, "
                "WSL or a manually built libcodec2.dll is currently the path."
            )
        if mode_bps not in CODEC2_MODE_CONSTANTS:
            raise ValueError(f"unsupported Codec2 mode: {mode_bps} bps")
        self.name = f"codec2-{mode_bps}"
        self.mode_bps = mode_bps
        # pycodec2's __cinit__ takes the bps value directly (3200, 2400, ...,
        # 700) and looks up the libcodec2 mode enum internally.
        self._c2 = pycodec2.Codec2(mode_bps)
        # Ask the codec how many 8 kHz samples make up one frame, derive
        # everything else from that. 3200/2400 = 160 (20 ms), others = 320 (40 ms).
        self._codec_samples_per_frame = self._c2.samples_per_frame()
        self._codec_frame_ms = self._codec_samples_per_frame * 1000 // CODEC2_RATE
        self._host_frames_per_codec_frame = self._codec_frame_ms // FRAME_DURATION_MS  # 1 or 2
        self.frame_duration_ms = self._codec_frame_ms
        self._encode_buf: list[bytes] = []

    def encode(self, pcm_20ms_48k: bytes) -> Optional[bytes]:
        self._encode_buf.append(pcm_20ms_48k)
        if len(self._encode_buf) < self._host_frames_per_codec_frame:
            return None
        joined = np.frombuffer(b"".join(self._encode_buf), dtype=np.int16)
        self._encode_buf = []
        ds = _resample_int16(joined, self._codec_samples_per_frame)
        out = self._c2.encode(ds)
        return bytes(out)

    def decode(self, encoded: bytes) -> list[bytes]:
        decoded = self._c2.decode(encoded)
        if isinstance(decoded, np.ndarray):
            arr = decoded if decoded.dtype == np.int16 else decoded.astype(np.int16)
        else:
            arr = np.frombuffer(decoded, dtype=np.int16)
        # Codec produces _codec_samples_per_frame samples @ 8 k. Upsample
        # to host_frames_per_codec_frame × 20 ms@48 k.
        upsampled_len = self._host_frames_per_codec_frame * SAMPLES_PER_FRAME
        us = _resample_int16(arr, upsampled_len)
        return [
            us[i * SAMPLES_PER_FRAME : (i + 1) * SAMPLES_PER_FRAME].tobytes()
            for i in range(self._host_frames_per_codec_frame)
        ]

    def decode_lost(self) -> list[bytes]:
        # pycodec2 doesn't reliably expose Codec2's internal PLC. Emit
        # silence frames matching the codec's frame duration.
        silence = bytes(SAMPLES_PER_FRAME * 2)
        return [silence] * self._host_frames_per_codec_frame


def build_codec(name: str, param: int) -> AudioCodec:
    if name == "opus":
        return OpusCodec(param)
    if name == "codec2":
        return Codec2Codec(param)
    raise ValueError(f"unknown codec: {name}")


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
    codec: AudioCodec,
    ptt: PttBase,
    frames_per_packet: int,
    stop_event: threading.Event,
    stats: TxStats,
    wrap_ax25: bool = False,
) -> None:
    """Pull PCM from *source*, encode when PTT is active, send KISS Data."""
    seq = 0
    frame_buf: list[bytes] = []
    logging.info(
        "tx: codec %s; %d codec frames per KISS packet (%d ms)",
        codec.name,
        frames_per_packet,
        frames_per_packet * codec.frame_duration_ms,
    )

    while not stop_event.is_set():
        pcm = source.get_frame()
        if pcm is None:
            # Source exhausted (tone/wav) — flush any partial packet and idle.
            if frame_buf and ptt.is_active():
                _flush(ser, seq, frame_buf, stats, wrap_ax25=wrap_ax25)
                seq = (seq + 1) & 0xFF
                frame_buf = []
            time.sleep(0.01)
            continue

        if not ptt.is_active():
            # Drop the frame; PTT off.
            if frame_buf:
                frame_buf = []
            continue

        try:
            encoded = codec.encode(pcm)
        except Exception as e:
            logging.error("%s encode failed: %s", codec.name, e)
            continue

        # Codec may buffer internally (Codec2 pairs 2× 20 ms PCM frames into
        # one 40 ms codec frame); only push on actual output.
        if encoded is None:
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
    codec: AudioCodec,
    stop_event: threading.Event,
    stats: RxStats,
    wrap_ax25: bool = False,
) -> None:
    """Read KISS frames; decode into the sink."""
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

            # Sequence-gap detection: emit codec PLC for each missing codec frame.
            if stats.last_seq is not None:
                expected = (stats.last_seq + 1) & 0xFF
                gap = (seq - expected) & 0xFF
                if 0 < gap < 64:  # reasonable lookahead; ignore wild jumps
                    stats.seq_gaps += gap
                    for _ in range(gap):
                        for _ in range(len(frames)):
                            for plc_pcm in codec.decode_lost():
                                sink.put_frame(plc_pcm)
            stats.last_seq = seq

            for frame in frames:
                try:
                    for pcm in codec.decode(frame):
                        sink.put_frame(pcm)
                    stats.audio_frames += 1
                except Exception as e:
                    logging.debug("%s decode failed: %s", codec.name, e)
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


def send_kiss_setup(
    ser: serial.Serial,
    mode: int,
    txdelay_ms: int,
    persist: int,
    slottime_ms: int,
) -> None:
    # TXDELAY (units of 10 ms). 0 = transmit data immediately after PTT.
    txdelay_units = max(0, min(255, txdelay_ms // 10))
    ser.write(kiss_encode(KISS_TXDELAY, bytes([txdelay_units])))
    # PERSIST. 255 ≈ p=1.0: transmit as soon as the channel is clear.
    persist_byte = max(0, min(255, persist))
    ser.write(kiss_encode(KISS_PERSIST, bytes([persist_byte])))
    # SlotTime (units of 10 ms). Back-off granularity for p-persistent CSMA;
    # mostly moot when PERSIST=255.
    slottime_units = max(0, min(255, slottime_ms // 10))
    ser.write(kiss_encode(KISS_SLOTTIME, bytes([slottime_units])))
    # NinoTNC SETHW with +16 for non-persistent (no NVRAM write).
    mode_byte = (mode + NINOTNC_SETHW_NONPERSIST) & 0xFF
    ser.write(kiss_encode(KISS_SETHW, bytes([mode_byte])))
    logging.info(
        "kiss setup sent: TXDELAY=%dms, PERSIST=%d, SlotTime=%dms, SETHW mode=%d (+16 nonpersist)",
        txdelay_ms, persist_byte, slottime_ms, mode,
    )


def rx_auto_listen(
    ser: serial.Serial,
    control_mode: int,
    txdelay_ms: int,
    persist: int,
    slottime_ms: int,
) -> tuple[str, int, str, int]:
    """Sit on *control_mode* and wait for a KISSVOX ID frame. Returns
    (src_callsign, audio_mode, codec_name, codec_param) once one is seen.
    Blocks until a valid frame arrives (Ctrl+C to abort)."""
    send_kiss_setup(ser, control_mode, txdelay_ms, persist, slottime_ms)
    time.sleep(0.15)
    kiss = KissDecoder()
    logging.info("auto: listening on NinoTNC mode %d for KISSVOX ID frame...", control_mode)
    while True:
        chunk = ser.read(1024)
        if not chunk:
            continue
        for cmd, payload in kiss.feed(chunk):
            if cmd != KISS_DATA:
                continue
            parsed = parse_id_frame(payload)
            if parsed is None:
                continue
            return parsed


def tx_announce_mode(
    ser: serial.Serial,
    callsign: str,
    audio_mode: int,
    codec_name: str,
    codec_param: int,
    control_mode: int,
    txdelay_ms: int,
    persist: int,
    slottime_ms: int,
    repeat: int = 3,
) -> None:
    """SETHW to control_mode, send the ID/mode announce frame *repeat*
    times, then SETHW to audio_mode."""
    send_kiss_setup(ser, control_mode, txdelay_ms, persist, slottime_ms)
    time.sleep(0.15)
    id_payload = make_id_frame(callsign, audio_mode, codec_name, codec_param)
    framed = kiss_encode(KISS_DATA, id_payload)
    logging.info(
        "announce: %s -> mode %d, %s %d bps (sending %dx on mode %d)",
        callsign, audio_mode, codec_name, codec_param, repeat, control_mode,
    )
    for _ in range(repeat):
        ser.write(framed)
        time.sleep(0.2)
    try:
        ser.flush()
    except Exception:
        pass
    time.sleep(0.3)
    send_kiss_setup(ser, audio_mode, txdelay_ms, persist, slottime_ms)
    time.sleep(0.15)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parse_mode_arg(s: str):
    if s.lower() == "auto":
        return "auto"
    try:
        n = int(s)
    except ValueError:
        raise argparse.ArgumentTypeError("--mode must be 0-15 or 'auto'")
    if not 0 <= n <= 15:
        raise argparse.ArgumentTypeError("--mode must be 0-15 or 'auto'")
    return n


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port")
    ap.add_argument("--baud", type=int, default=57600)
    ap.add_argument("--mode", type=_parse_mode_arg, default=1,
                    help="NinoTNC mode 0-15 (default 1) or 'auto' to listen for "
                         "a KISSVOX ID frame on --auto-listen-mode and adopt its settings.")
    ap.add_argument("--callsign", default=None,
                    help="Callsign for the ID/mode announce. When set on TX, "
                         "kissvox announces audio_mode+codec on --auto-listen-mode "
                         "as an AX.25 UI frame before starting audio.")
    ap.add_argument("--auto-listen-mode", type=int, default=6,
                    help="NinoTNC mode for the ID/mode announce channel (default 6, "
                         "the most-likely-to-work 1200 AFSK AX.25 mode).")
    ap.add_argument("--no-set-mode", action="store_true")
    ap.add_argument("--txdelay-ms", type=int, default=0,
                    help="KISS TXDELAY in ms (default 0). NinoTNC generates its own preamble.")
    ap.add_argument("--persist", type=int, default=255,
                    help="KISS PERSIST byte 0-255 (default 255 ~ p=1.0, TX as soon as channel clears).")
    ap.add_argument("--slottime-ms", type=int, default=100,
                    help="KISS SlotTime in ms (default 100). Barely matters with PERSIST=255.")
    ap.add_argument(
        "--codec",
        choices=["auto", "opus", "codec2"],
        default="auto",
        help="Audio codec. Default: auto (Opus for mode 1, Codec2 for narrower modes).",
    )
    ap.add_argument(
        "--bitrate",
        type=int,
        default=None,
        help="Opus bitrate in bps (when --codec=opus). Default: auto, ~30%% of mode bps.",
    )
    ap.add_argument(
        "--codec2-mode",
        type=int,
        default=None,
        choices=sorted(CODEC2_MODE_CONSTANTS),
        help="Codec2 mode bps (when --codec=codec2). Default: auto from --mode.",
    )
    ap.add_argument(
        "--frames-per-packet",
        type=int,
        default=None,
        help="Codec frames per KISS packet. Default: auto, targeting ~200 ms.",
    )
    ap.add_argument("--input", default="mic")
    ap.add_argument("--output", default="speaker")
    ap.add_argument("--ptt", choices=["space", "toggle", "cli", "always"], default="space")
    ap.add_argument("--auto-tx", action="store_true", help="alias for --ptt always")
    ap.add_argument("--input-device")
    ap.add_argument("--output-device")
    ap.add_argument("--list-devices", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--ax25", action="store_true", help="wrap each audio packet in an AX.25 UI frame (for interop with AX.25 receivers; not needed modem-to-modem)")
    ap.add_argument("--max-duration", type=float, default=None,
                    help="Auto-shut-down cleanly after N seconds (for harness/scripting; drains serial buffer before exit).")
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

    if not args.port:
        print("--port is required (unless --list-devices)", file=sys.stderr)
        return 2

    if args.auto_tx:
        args.ptt = "always"

    # Open serial port. Short read timeout so the rx loop can poll the stop flag.
    ser = serial.Serial(args.port, baudrate=args.baud, timeout=0.1, write_timeout=2.0)
    try:
        # --mode auto: sit on the control channel until an ID frame arrives,
        # then adopt its audio mode + codec + bitrate.
        was_auto = args.mode == "auto"
        if was_auto:
            src, mode, codec_name_rx, codec_param_rx = rx_auto_listen(
                ser, args.auto_listen_mode, args.txdelay_ms, args.persist, args.slottime_ms,
            )
            logging.info(
                "auto: ID from %s -> NinoTNC mode %d, codec %s %d bps",
                src, mode, codec_name_rx, codec_param_rx,
            )
            args.mode = mode
            args.codec = codec_name_rx
            if codec_name_rx == "opus":
                args.bitrate = codec_param_rx
            else:
                args.codec2_mode = codec_param_rx

        # Resolve codec + per-codec parameter.
        raw_bps = NINOTNC_MODE_BPS.get(args.mode)
        if args.codec == "auto":
            codec_name, auto_param = auto_pick_codec(args.mode)
            logging.info(
                "auto codec: %s for mode %d (%s raw channel bps)",
                codec_name, args.mode, raw_bps if raw_bps is not None else "unknown",
            )
        else:
            codec_name = args.codec
            auto_param = (
                auto_opus_bitrate(args.mode) if codec_name == "opus"
                else auto_codec2_mode(args.mode)
            )

        if codec_name == "opus":
            codec_param = args.bitrate if args.bitrate is not None else auto_param
            if codec_param < 4000:
                logging.warning(
                    "Opus bitrate %d bps is well below the practical voice "
                    "floor (~4000 bps); speech may not be intelligible",
                    codec_param,
                )
        else:  # codec2
            codec_param = args.codec2_mode if args.codec2_mode is not None else auto_param
            if raw_bps is not None and codec_param > raw_bps * 0.5:
                logging.warning(
                    "Codec2 %d bps uses >50%% of mode %d's %d bps raw channel; "
                    "expect dropouts under any framing overhead",
                    codec_param, args.mode, raw_bps,
                )

        try:
            codec = build_codec(codec_name, codec_param)
        except RuntimeError as e:
            print(str(e), file=sys.stderr)
            return 1
        logging.info("codec: %s (%d ms frame)", codec.name, codec.frame_duration_ms)

        if args.mode not in RELIABLE_MODES:
            logging.warning(
                "mode %d is below the 90%%-RX-coverage bar in closed-loop testing -- "
                "expect dropped speech or silence. Use mode 1-5 for actual voice.",
                args.mode,
            )

        if args.frames_per_packet is None:
            args.frames_per_packet = max(1, 200 // codec.frame_duration_ms)

        # SETHW the modem to the audio mode.
        # Three paths:
        #   --callsign  -> announce on --auto-listen-mode first, then SETHW audio
        #   --mode auto -> we already SETHW'd to the control mode during listen;
        #                  now flip to the announced audio mode
        #   otherwise   -> straight SETHW to args.mode
        if args.no_set_mode:
            pass
        elif args.callsign and not was_auto:
            tx_announce_mode(
                ser, args.callsign, args.mode, codec_name, codec_param,
                args.auto_listen_mode, args.txdelay_ms, args.persist, args.slottime_ms,
            )
        else:
            send_kiss_setup(ser, args.mode, args.txdelay_ms, args.persist, args.slottime_ms)
            time.sleep(0.15)

        source = build_source(args.input, args.input_device)
        sink = build_sink(args.output, args.output_device)
        ptt = build_ptt(args.ptt)

        stop = threading.Event()
        tx_stats = TxStats()
        rx_stats = RxStats()
        threads = []

        wrap = args.ax25
        # RX is unconditional; TX runs only if source != null.
        threads.append(threading.Thread(target=rx_loop, args=(ser, sink, codec, stop, rx_stats, wrap), daemon=True))
        if not isinstance(source, NullSource):
            threads.append(
                threading.Thread(
                    target=tx_loop,
                    args=(ser, source, codec, ptt, args.frames_per_packet, stop, tx_stats, wrap),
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
            deadline = time.time() + args.max_duration if args.max_duration else None
            while True:
                time.sleep(0.5)
                if deadline is not None and time.time() >= deadline:
                    print("\nmax-duration reached; shutting down", file=sys.stderr)
                    break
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
            # Block until any bytes still in the OS write buffer have been
            # handed to the device. Important when --max-duration is used:
            # without this, the trailing 1-4 s of audio packets sit in the
            # buffer and get discarded by ser.close().
            ser.flush()
        except Exception:
            pass
        try:
            ser.close()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
