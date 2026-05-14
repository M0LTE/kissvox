"""Local round-trip test: encode -> KISS-frame -> KISS-decode -> decode.

No hardware. Verifies the codec and framing plumbing in isolation.
"""

import math
import sys
import numpy as np

import voice_relay as vr


def main() -> int:
    if vr.opuslib is None:
        print("opuslib not available:", vr._opus_import_error)
        return 1

    enc = vr.opuslib.Encoder(vr.SAMPLE_RATE, 1, vr.opuslib.APPLICATION_VOIP)
    enc.bitrate = 6000
    dec = vr.opuslib.Decoder(vr.SAMPLE_RATE, 1)

    # 200 ms of 1 kHz tone at -6 dBFS.
    n = vr.SAMPLES_PER_FRAME * 10  # 10 frames per packet
    t = np.arange(n) / vr.SAMPLE_RATE
    src = (np.sin(2 * math.pi * 1000 * t) * 0.5 * 32767).astype(np.int16)
    src_frames = [src[i : i + vr.SAMPLES_PER_FRAME].tobytes() for i in range(0, n, vr.SAMPLES_PER_FRAME)]

    encoded = [enc.encode(f, vr.SAMPLES_PER_FRAME) for f in src_frames]
    print(f"opus frame sizes: {[len(e) for e in encoded]}")

    # Pack -> KISS -> unKISS -> unpack.
    payload = vr.pack_audio(seq=0, frames=encoded)
    framed = vr.kiss_encode(vr.KISS_DATA, payload)
    print(f"framed packet: {len(framed)}B (header {len(framed) - len(payload)}B + payload {len(payload)}B)")

    kd = vr.KissDecoder()
    decoded_payloads = list(kd.feed(framed))
    assert len(decoded_payloads) == 1, decoded_payloads
    cmd, body = decoded_payloads[0]
    assert cmd == vr.KISS_DATA
    assert body == payload, "KISS round-trip mismatched payload"

    unpacked = vr.unpack_audio(body)
    assert unpacked is not None
    seq, rx_frames = unpacked
    assert seq == 0
    assert len(rx_frames) == len(encoded)
    assert all(a == b for a, b in zip(rx_frames, encoded))

    # Decode and check we recovered something resembling a 1 kHz tone.
    decoded_pcm = b"".join(dec.decode(f, vr.SAMPLES_PER_FRAME) for f in rx_frames)
    out = np.frombuffer(decoded_pcm, dtype=np.int16).astype(np.float32) / 32767.0

    # Energy check: output should be roughly the same RMS as input.
    src_rms = np.sqrt(np.mean((src.astype(np.float32) / 32767.0) ** 2))
    out_rms = np.sqrt(np.mean(out ** 2))
    print(f"src RMS: {src_rms:.3f}  out RMS: {out_rms:.3f}")
    assert 0.3 < out_rms < 0.7, f"output RMS suspicious: {out_rms}"

    # Spectral check: dominant freq in output should be ~1 kHz.
    spectrum = np.fft.rfft(out)
    freqs = np.fft.rfftfreq(len(out), 1 / vr.SAMPLE_RATE)
    peak_hz = freqs[np.argmax(np.abs(spectrum))]
    print(f"dominant frequency in decoded audio: {peak_hz:.1f} Hz")
    assert 800 < peak_hz < 1200, f"expected ~1 kHz, got {peak_hz} Hz"

    # Test KISS framing with payload that contains FEND/FESC bytes.
    nasty_frame = bytes([vr.FEND, vr.FESC, vr.TFEND, vr.TFESC])
    nasty = vr.pack_audio(seq=0, frames=[nasty_frame])
    framed_nasty = vr.kiss_encode(vr.KISS_DATA, nasty)
    kd2 = vr.KissDecoder()
    decoded_nasty = list(kd2.feed(framed_nasty))
    assert len(decoded_nasty) == 1
    assert decoded_nasty[0][1] == nasty, "escape-coding round-trip broken"
    unpacked_nasty = vr.unpack_audio(decoded_nasty[0][1])
    assert unpacked_nasty == (0, [nasty_frame])

    print("ALL CHECKS PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
