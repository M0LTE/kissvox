#!/usr/bin/env python3
"""loop_test.py — closed-loop optimisation harness for kissvox.

Drives both NinoTNCs (TX on COM6, RX on COM8 by default, audio cross-wired)
and sweeps NinoTNC modes + codec settings against a fixed sample WAV.
Each test:
  1. Starts RX subprocess writing to rx_<mode>_<settings>.wav
  2. Starts TX subprocess reading sample.wav with --auto-tx
  3. Runs for --duration seconds, then terminates TX, drains, terminates RX
  4. Scores received audio against the source (RMS + cross-correlation)
  5. Prints per-test result; final summary table at the end
"""

from __future__ import annotations

import argparse
import dataclasses
import logging
import subprocess
import sys
import time
import wave
from pathlib import Path
from typing import Optional

import numpy as np

REPO = Path(__file__).resolve().parent
SAMPLE = REPO / "sample.wav"
PYTHON = sys.executable


def load_wav_mono_8k(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        nch = w.getnchannels()
        sw = w.getsampwidth()
        sr = w.getframerate()
        nf = w.getnframes()
        raw = w.readframes(nf)
    if sw != 2:
        raise ValueError(f"{path}: expected 16-bit PCM")
    samples = np.frombuffer(raw, dtype=np.int16)
    if nch > 1:
        samples = samples.reshape(-1, nch)[:, 0].copy()
    if sr != 8000:
        new_len = int(len(samples) * 8000 / sr)
        xp = np.linspace(0, len(samples) - 1, new_len)
        samples = np.interp(xp, np.arange(len(samples)), samples.astype(np.float32)).astype(np.int16)
    return samples


def rms(x: np.ndarray) -> float:
    if len(x) == 0:
        return 0.0
    return float(np.sqrt(np.mean(x.astype(np.float64) ** 2)))


def score(src: np.ndarray, rx: np.ndarray) -> tuple[float, float, int]:
    """Return (correlation_peak [0..1], rx_rms, lag_samples).

    Cross-correlates rx against src on the first ~5 seconds of overlap.
    Lag is RX delay relative to source in 8 kHz samples."""
    if len(rx) < 4000 or len(src) < 4000:
        return 0.0, rms(rx), 0
    n = min(len(src), len(rx), 8000 * 5)
    a = src[:n].astype(np.float64)
    b = rx[:n].astype(np.float64)
    a -= a.mean()
    b -= b.mean()
    nfft = 1 << ((2 * n - 1).bit_length())
    A = np.fft.rfft(a, nfft)
    B = np.fft.rfft(b, nfft)
    corr = np.fft.irfft(A * np.conj(B), nfft)
    lags = np.arange(nfft)
    lags = np.where(lags > nfft // 2, lags - nfft, lags)
    # Restrict to reasonable lag window: RX can be up to 2 s late.
    mask = (lags >= -16000) & (lags <= 16000)
    cm = corr[mask]
    lm = lags[mask]
    idx = int(np.argmax(np.abs(cm)))
    peak = abs(cm[idx])
    norm = float(np.sqrt(np.sum(a * a)) * np.sqrt(np.sum(b * b)))
    if norm == 0:
        return 0.0, rms(rx), 0
    return float(peak / norm), rms(rx), int(lm[idx])


@dataclasses.dataclass
class Config:
    mode: int
    codec: str = "auto"
    bitrate: Optional[int] = None
    codec2_mode: Optional[int] = None
    frames_per_packet: Optional[int] = None
    ax25: bool = False

    def slug(self) -> str:
        bits = [f"m{self.mode}", f"c-{self.codec}"]
        if self.bitrate:
            bits.append(f"bps{self.bitrate}")
        if self.codec2_mode:
            bits.append(f"c2-{self.codec2_mode}")
        if self.frames_per_packet:
            bits.append(f"fpp{self.frames_per_packet}")
        if self.ax25:
            bits.append("ax25")
        return "_".join(bits)


def build_cmd(cfg: Config, port: str, input_spec: str, output_spec: str, auto_tx: bool) -> list[str]:
    cmd = [
        PYTHON, str(REPO / "voice_relay.py"),
        "--port", port,
        "--mode", str(cfg.mode),
        "--codec", cfg.codec,
        "--input", input_spec,
        "--output", output_spec,
    ]
    if auto_tx:
        cmd.append("--auto-tx")
    if cfg.bitrate is not None:
        cmd += ["--bitrate", str(cfg.bitrate)]
    if cfg.codec2_mode is not None:
        cmd += ["--codec2-mode", str(cfg.codec2_mode)]
    if cfg.frames_per_packet is not None:
        cmd += ["--frames-per-packet", str(cfg.frames_per_packet)]
    if cfg.ax25:
        cmd.append("--ax25")
    return cmd


def run_one(cfg: Config, tx_port: str, rx_port: str, duration_s: float, out_dir: Path) -> dict:
    out_wav = out_dir / f"rx_{cfg.slug()}.wav"
    tx_log = out_dir / f"tx_{cfg.slug()}.log"
    rx_log = out_dir / f"rx_{cfg.slug()}.log"

    # Drive both sides via --max-duration so they shut down cleanly (flush
    # OS serial buffers) instead of getting killed mid-write. RX runs
    # longer to capture trailing packets after TX has finished sending.
    rx_cmd = build_cmd(cfg, rx_port, "null", f"wav:{out_wav}", auto_tx=False) + \
        ["--max-duration", str(duration_s + 6.0)]
    tx_cmd = build_cmd(cfg, tx_port, f"wav:{SAMPLE}", "null", auto_tx=True) + \
        ["--max-duration", str(duration_s)]

    with open(rx_log, "wb") as rxl, open(tx_log, "wb") as txl:
        rx = subprocess.Popen(rx_cmd, stdout=subprocess.DEVNULL, stderr=rxl)
        time.sleep(0.7)  # RX startup: python imports + serial open + SETHW
        tx = subprocess.Popen(tx_cmd, stdout=subprocess.DEVNULL, stderr=txl)

        try:
            tx.wait(timeout=duration_s + 15.0)
        except subprocess.TimeoutExpired:
            tx.kill()
        try:
            rx.wait(timeout=15.0)
        except subprocess.TimeoutExpired:
            rx.kill()
        # Inter-test breather so saturating modes don't leak queued bytes
        # into the next test.
        time.sleep(2.0)

    if not out_wav.exists() or out_wav.stat().st_size < 1024:
        return {"cfg": cfg, "score": 0.0, "rms": 0.0, "lag": 0, "rx_s": 0.0, "rx_path": str(out_wav), "err": "no rx audio"}
    try:
        src = load_wav_mono_8k(SAMPLE)
        rx_pcm = load_wav_mono_8k(out_wav)
    except Exception as e:
        return {"cfg": cfg, "score": 0.0, "rms": 0.0, "lag": 0, "rx_s": 0.0, "rx_path": str(out_wav), "err": str(e)}
    s, r, lag = score(src, rx_pcm)
    return {
        "cfg": cfg,
        "score": s,
        "rms": r,
        "lag": lag,
        "rx_s": len(rx_pcm) / 8000,
        "rx_path": str(out_wav),
        "err": None,
    }


def parse_modes(spec: str) -> list[int]:
    out: list[int] = []
    for chunk in spec.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "-" in chunk:
            lo, hi = chunk.split("-")
            out.extend(range(int(lo), int(hi) + 1))
        else:
            out.append(int(chunk))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tx-port", default="COM6")
    ap.add_argument("--rx-port", default="COM8")
    ap.add_argument("--duration", type=float, default=8.0)
    ap.add_argument("--out-dir", default="loop_test_out")
    ap.add_argument("--modes", default="0-14", help="Modes to test, e.g. '1,4,5' or '0-7'.")
    ap.add_argument("--configs", default="auto",
                    help="Comma-separated config keys: 'auto', 'lowc2' (force Codec2 to next-lower mode), "
                         "'fpp10' (frames-per-packet=10), 'ax25'.")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    out_dir = Path(args.out_dir)
    out_dir.mkdir(exist_ok=True)

    modes = parse_modes(args.modes)
    config_keys = [c.strip() for c in args.configs.split(",") if c.strip()]

    results: list[dict] = []
    for mode in modes:
        for key in config_keys:
            cfg = Config(mode=mode)
            # A config key is a '+'-joined list of atoms: "auto", "ax25",
            # "fpp:N", "c2:N", "opus:N", "lowc2".
            ok = True
            for atom in key.split("+"):
                if atom == "auto":
                    continue
                elif atom == "ax25":
                    cfg.ax25 = True
                elif atom.startswith("fpp:"):
                    cfg.frames_per_packet = int(atom[4:])
                elif atom.startswith("c2:"):
                    cfg.codec = "codec2"
                    cfg.codec2_mode = int(atom[3:])
                elif atom.startswith("opus:"):
                    cfg.codec = "opus"
                    cfg.bitrate = int(atom[5:])
                elif atom == "lowc2":
                    cfg.codec = "codec2"
                    from voice_relay import auto_codec2_mode, CODEC2_AUTO_MODES_BPS
                    base = auto_codec2_mode(mode)
                    idx = CODEC2_AUTO_MODES_BPS.index(base)
                    cfg.codec2_mode = CODEC2_AUTO_MODES_BPS[min(idx + 1, len(CODEC2_AUTO_MODES_BPS) - 1)]
                else:
                    logging.warning("unknown config atom: %s", atom)
                    ok = False
                    break
            if not ok:
                continue
            logging.info("running mode=%d cfg=%s", mode, key)
            r = run_one(cfg, args.tx_port, args.rx_port, args.duration, out_dir)
            results.append(r)
            err = f" ERR: {r['err']}" if r["err"] else ""
            logging.info("  score=%.3f rms=%.0f lag=%d rx_s=%.1f%s",
                         r["score"], r["rms"], r["lag"], r["rx_s"], err)

    print()
    print(f"{'mode':>4} {'config':<30} {'score':>6} {'rms':>6} {'lag_ms':>7} {'rx_s':>5}")
    print("-" * 64)
    for r in results:
        cfg = r["cfg"]
        cfg_s = cfg.slug()[len(f"m{cfg.mode}_"):]
        lag_ms = r["lag"] * 1000 // 8000
        err = "  ERR" if r["err"] else ""
        print(f"{cfg.mode:>4} {cfg_s:<30} {r['score']:>6.3f} {r['rms']:>6.0f} {lag_ms:>7} {r['rx_s']:>5.1f}{err}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
