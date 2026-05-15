#!/usr/bin/env python3
"""Encode/decode sample.wav locally (no radio) at each Codec2 bitrate and
Opus 6000, write the result + a score. Isolates the codec+resampler from
the channel — if 3200 is broken here, the issue is codec-internal, not
modem bandwidth."""

from __future__ import annotations

import sys
import wave
from pathlib import Path

import numpy as np

from voice_relay import (
    Codec2Codec, OpusCodec, SAMPLES_PER_FRAME, SAMPLE_RATE,
    CODEC2_MODE_CONSTANTS,
)
from loop_test import load_wav_mono_8k, score

REPO = Path(__file__).resolve().parent
SAMPLE = REPO / "sample.wav"
OUT = REPO / "loop_test_out"
OUT.mkdir(exist_ok=True)


def load_pcm_48k_mono(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        nch, sw, sr, nf = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
        raw = w.readframes(nf)
    samples = np.frombuffer(raw, dtype=np.int16)
    if nch > 1:
        samples = samples.reshape(-1, nch)[:, 0].copy()
    if sr != SAMPLE_RATE:
        new_len = int(len(samples) * SAMPLE_RATE / sr)
        xp = np.linspace(0, len(samples) - 1, new_len)
        samples = np.interp(xp, np.arange(len(samples)), samples.astype(np.float32)).astype(np.int16)
    return samples


def passthrough(codec, pcm48k: np.ndarray) -> np.ndarray:
    """Encode then decode 20-ms@48k frames through the codec, return the
    reconstructed PCM."""
    out_frames: list[bytes] = []
    for i in range(0, len(pcm48k) - SAMPLES_PER_FRAME + 1, SAMPLES_PER_FRAME):
        frame = pcm48k[i:i + SAMPLES_PER_FRAME].tobytes()
        encoded = codec.encode(frame)
        if encoded is None:
            continue
        for decoded in codec.decode(encoded):
            out_frames.append(decoded)
    if not out_frames:
        return np.zeros(0, dtype=np.int16)
    return np.frombuffer(b"".join(out_frames), dtype=np.int16)


def write_wav_48k(path: Path, samples: np.ndarray) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(samples.tobytes())


def main() -> int:
    src48k = load_pcm_48k_mono(SAMPLE)
    # Use only first 8 seconds to keep this fast.
    src48k = src48k[: 8 * SAMPLE_RATE]
    src8k = load_wav_mono_8k(SAMPLE)[: 8 * 8000]
    print(f"source: {len(src48k)} samples @ 48k = {len(src48k)/SAMPLE_RATE:.1f}s")

    runs = [("opus", 6000, OpusCodec(6000))]
    for c2 in sorted(CODEC2_MODE_CONSTANTS, reverse=True):
        runs.append(("codec2", c2, Codec2Codec(c2)))

    print()
    print(f"{'codec':>10} {'rate':>5} {'rms_src':>8} {'rms_dec':>8} {'score':>6}")
    print("-" * 45)
    for name, rate, codec in runs:
        dec48k = passthrough(codec, src48k)
        rms_src = float(np.sqrt(np.mean(src48k.astype(np.float64) ** 2)))
        rms_dec = float(np.sqrt(np.mean(dec48k.astype(np.float64) ** 2))) if len(dec48k) else 0.0
        # Resample reconstructed to 8k for scoring.
        if len(dec48k) > 0:
            new_len = int(len(dec48k) * 8000 / SAMPLE_RATE)
            xp = np.linspace(0, len(dec48k) - 1, new_len)
            dec8k = np.interp(xp, np.arange(len(dec48k)), dec48k.astype(np.float32)).astype(np.int16)
            s, _, _ = score(src8k, dec8k)
        else:
            s = 0.0
        out_path = OUT / f"passthrough_{name}_{rate}.wav"
        if len(dec48k) > 0:
            write_wav_48k(out_path, dec48k)
        print(f"{name:>10} {rate:>5} {rms_src:>8.0f} {rms_dec:>8.0f} {s:>6.3f}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
