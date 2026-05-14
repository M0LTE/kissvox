"""Hardware loop test for voice-relay.

Starts an RX instance on one port (writing to a WAV) and a TX instance on
the other (sending a tone), waits a few seconds, then checks the captured
WAV recovered the tone.

Usage:
    python test_hwloop.py --tx-port COM6 --rx-port COM8

Defaults: mode 1 (19200 4FSK), 1 kHz tone, 5 seconds, 6 kbps Opus.
"""

import argparse
import math
import os
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

import numpy as np


HERE = Path(__file__).resolve().parent
PYTHON = HERE / ".venv" / "Scripts" / "python.exe"
SCRIPT = HERE / "voice_relay.py"
WAV = HERE / "_hwloop_rx.wav"


def run_rx(port: str, mode: int, duration_s: float, verbose: bool, ax25: bool) -> subprocess.Popen:
    cmd = [
        str(PYTHON),
        str(SCRIPT),
        "--port", port,
        "--mode", str(mode),
        "--input", "null",
        "--output", f"wav:{WAV}",
        "--ptt", "always",  # ignored since input is null, but keeps logic happy
        "--report",
    ]
    if ax25:
        cmd.append("--ax25")
    if verbose:
        cmd.append("-v")
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def run_tx(port: str, mode: int, duration_s: float, freq_hz: int, bitrate: int, frames_per_packet: int, verbose: bool, ax25: bool) -> subprocess.Popen:
    cmd = [
        str(PYTHON),
        str(SCRIPT),
        "--port", port,
        "--mode", str(mode),
        "--input", f"tone:{freq_hz}:{duration_s}",
        "--output", "null",
        "--ptt", "always",
        "--bitrate", str(bitrate),
        "--frames-per-packet", str(frames_per_packet),
        "--report",
    ]
    if ax25:
        cmd.append("--ax25")
    if verbose:
        cmd.append("-v")
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def analyse_wav(path: Path, expect_hz: int) -> tuple[bool, str]:
    if not path.exists():
        return False, f"no wav file at {path}"
    with wave.open(str(path), "rb") as w:
        n = w.getnframes()
        rate = w.getframerate()
        raw = w.readframes(n)
    if n == 0:
        return False, "wav is empty"
    pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32767.0
    duration_s = len(pcm) / rate
    rms = float(np.sqrt(np.mean(pcm ** 2)))
    # Find the strongest sustained chunk for spectral analysis.
    if duration_s < 0.5:
        return False, f"wav too short: {duration_s:.2f}s"
    # Take the loudest 500ms window.
    win = int(rate * 0.5)
    energies = np.array([np.mean(pcm[i : i + win] ** 2) for i in range(0, len(pcm) - win, win // 2)])
    best_off = int(np.argmax(energies)) * (win // 2)
    chunk = pcm[best_off : best_off + win]
    spectrum = np.abs(np.fft.rfft(chunk))
    freqs = np.fft.rfftfreq(len(chunk), 1 / rate)
    peak_hz = float(freqs[int(np.argmax(spectrum))])
    info = f"wav: {duration_s:.2f}s, RMS={rms:.3f}, peak freq in loudest window: {peak_hz:.1f} Hz (expect {expect_hz})"
    if rms < 0.01:
        return False, info + " — too quiet (no audio came through)"
    if not (expect_hz * 0.85 < peak_hz < expect_hz * 1.15):
        return False, info + " — wrong dominant frequency"
    return True, info


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tx-port", default="COM6")
    ap.add_argument("--rx-port", default="COM8")
    ap.add_argument("--mode", type=int, default=1)
    ap.add_argument("--duration", type=float, default=5.0)
    ap.add_argument("--freq", type=int, default=1000)
    ap.add_argument("--bitrate", type=int, default=6000)
    ap.add_argument("--frames-per-packet", type=int, default=10)
    ap.add_argument("--settle", type=float, default=2.0, help="seconds to wait after RX before TX")
    ap.add_argument("--tail", type=float, default=3.0, help="seconds RX runs after TX completes")
    ap.add_argument("--ax25", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    if WAV.exists():
        WAV.unlink()

    print(f"== hwloop test: TX {args.tx_port} -> RX {args.rx_port}, mode {args.mode}, {args.freq} Hz, {args.duration}s")

    rx = run_rx(args.rx_port, args.mode, args.duration + args.settle + args.tail, args.verbose, args.ax25)
    time.sleep(args.settle)
    if rx.poll() is not None:
        out, err = rx.communicate()
        print("RX died early:")
        print(out)
        print(err)
        return 1

    tx = run_tx(args.tx_port, args.mode, args.duration, args.freq, args.bitrate, args.frames_per_packet, args.verbose, args.ax25)

    # Drain stderr from TX in background while it runs.
    def _drain(proc, label):
        for line in proc.stderr:
            sys.stderr.write(f"[{label}] {line}")
        proc.stderr.close()

    threads = [
        threading.Thread(target=_drain, args=(rx, "rx"), daemon=True),
        threading.Thread(target=_drain, args=(tx, "tx"), daemon=True),
    ]
    for t in threads:
        t.start()

    # Wait for TX to finish (it'll exit on its own when the tone runs out, or
    # we'll signal it).
    tx_deadline = time.time() + args.duration + 5.0
    while time.time() < tx_deadline and tx.poll() is None:
        time.sleep(0.5)
    if tx.poll() is None:
        tx.terminate()
        tx.wait(timeout=2.0)

    time.sleep(args.tail)
    rx.terminate()
    try:
        rx.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        rx.kill()

    for t in threads:
        t.join(timeout=1.0)

    ok, info = analyse_wav(WAV, args.freq)
    print(info)
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
