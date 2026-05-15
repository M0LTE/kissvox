# voice-relay

Proof-of-concept voice streamer over a pair of [NinoTNC](https://nwdigitalradio.com/)
KISS modems and analogue radios. Speak into a mic on PC A, hear it from
the speakers on PC B. Walkie-talkie style: hold space to transmit.

Not affiliated with packet.net's main stack. This is a tech demo.

## How it works

```
mic  →  Opus encode  →  KISS Data frames  →  NinoTNC  →  radio TX
                                                          )))
                                                          (((
speakers  ←  Opus decode  ←  KISS Data frames  ←  NinoTNC  ←  radio RX
```

- **Codec**: auto-picked from the NinoTNC mode, based on closed-loop
  testing of all 15 modes through two cross-wired NinoTNCs (see
  `loop_test.py` and the table below). The short version: **Opus 6000
  for modes 0–3**, Opus 4500 for mode 4, Codec2 1200 for mode 5, Codec2
  700 for everything narrower (best-effort; voice is marginal). Each
  pick is the highest-quality config that delivered ≥90% RX coverage in
  testing. Override with `--codec`, `--bitrate`, or `--codec2-mode`.
  Codec2 needs `pip install pycodec2` plus a working `libcodec2`; on
  Windows that currently means WSL or a hand-built DLL.
- **Modem mode**: NinoTNC mode 1 (19200 4FSK IL2Pc) by default — the
  highest-bandwidth mode and the only one with comfortable headroom for
  Opus 6000. Mode is always sent with the +16 non-persistent offset so
  we don't wear out the TNC's NVRAM. See
  [wiki.oarc.uk/packet:ninotnc](https://wiki.oarc.uk/packet:ninotnc) for
  the full mode table.
- **Transport**: plain KISS Data (command 0x00), port 0. No AX.25, no
  ACKMODE. Audio is a lossy stream — drop a packet, move on. NinoTNCs
  pass arbitrary KISS Data through without requiring AX.25 framing; if
  you want to ride alongside AX.25 receivers, pass `--ax25` to wrap each
  packet in a UI frame.
- **Half-duplex**: PTT via the space bar (`pynput`). The NinoTNC keys
  the radio's PTT line for us.
- **Auto-mode handshake**: pass `--callsign M0LTE` on the TX side and
  `--mode auto` on the RX side. TX briefly switches the NinoTNC to mode
  6 (1200 AFSK AX.25), sends an AX.25 UI frame announcing its callsign
  + audio mode + codec, then switches to the audio mode and starts
  sending. RX in `--mode auto` sits on mode 6, parses the announce, and
  hops to whatever mode/codec was advertised. No out-of-band
  coordination needed.

## Quick start

### Install

Python 3.10+ recommended (3.14 beta works for everything except possibly
`pynput`'s wheel — if `pynput` fails to install, use `--ptt cli` mode and
press Enter to toggle TX).

```sh
python -m venv .venv
.venv\Scripts\activate    # Windows
# source .venv/bin/activate    # Linux/Mac
pip install -r requirements.txt
```

On **Windows**, `opuslib` needs `libopus-0.dll` on PATH. Easiest path:

```sh
# Drop libopus-0.dll into the venv's Scripts folder, or system32, or this dir.
# Pre-built DLLs: https://opus-codec.org/downloads/
# Or grab from a FreeDV install: it ships libopus.
```

On **Linux**, `apt install libopus0` (or equivalent).

### Demo run (mic ↔ speaker)

PC A (with NinoTNC on COM6, mic plugged in):

```sh
python voice_relay.py --port COM6 --input mic --output speaker
```

PC B (with NinoTNC on COM8, speakers attached):

```sh
python voice_relay.py --port COM8 --input mic --output speaker
```

Hold **space** on PC A to transmit. Release to listen. Audio comes out
of PC B's speakers. Vice versa.

### Auto-mode handshake (TX picks the mode, RX adopts it)

TX side announces its callsign + chosen audio mode on NinoTNC mode 6
(AX.25 UI frame); RX in `--mode auto` listens on mode 6 and hops to
match. No out-of-band coordination.

PC A (TX, mode 4 with Opus 4500):

```sh
python voice_relay.py --port COM6 --mode 4 --callsign M0LTE \
  --input mic --output null
```

PC B (RX, autodetect):

```sh
python voice_relay.py --port COM8 --mode auto \
  --input null --output speaker
```

RX log will show e.g. `auto: ID from M0LTE -> NinoTNC mode 4, codec opus 4500 bps`.

### Closed-loop self-test (one PC, both modems on the audio cross-wire)

```sh
# Terminal 1 — TX a 5-second 1 kHz tone on COM6:
python voice_relay.py --port COM6 --input tone:1000:5 --output null --auto-tx

# Terminal 2 — RX on COM8, dump to WAV:
python voice_relay.py --port COM8 --input null --output wav:received.wav
```

Compare `received.wav` to the source tone. `--input wav:source.wav`
plays a WAV file instead of generating a tone. `--report` prints per-second
RX stats (frames received, sequence-number gaps).

## CLI reference

```
--port PORT              serial port (e.g. COM6, /dev/ttyACM0) [required]
--baud BAUD              serial baud (default 57600)
--mode N                 NinoTNC mode 0-15 (default 1 = 19200 4FSK), or
                         'auto' to listen for an ID frame on
                         --auto-listen-mode and adopt its settings
--callsign CALL          On TX, announce mode+codec on --auto-listen-mode
                         as an AX.25 UI frame (callsign in the src field)
                         before sending audio. Lets the RX run --mode auto.
--auto-listen-mode N     NinoTNC mode for the ID/mode announce channel
                         (default 6 = 1200 AFSK AX.25)
--no-set-mode            skip sending SETHW at startup
--txdelay-ms MS          KISS TXDELAY, ms (default 0; NinoTNC self-preambles)
--persist N              KISS PERSIST 0-255 (default 255 ≈ p=1.0)
--slottime-ms MS         KISS SlotTime, ms (default 100)
--codec {auto,opus,codec2}
                         codec selection (default: auto from --mode)
--bitrate BPS            Opus bitrate (default: auto, ~30% of mode bps)
--codec2-mode BPS        Codec2 mode bps: 3200/2400/1600/1400/1300/1200/700
                         (default: auto from --mode)
--frames-per-packet N    codec frames per KISS packet (default: auto, ~200 ms)
--input SOURCE           mic | tone:HZ:SECS | wav:PATH | null
--output SINK            speaker | wav:PATH | null
--ptt {space,toggle,cli,always}
                         space  = hold space to TX (default)
                         toggle = press space to start/stop TX
                         cli    = press Enter at terminal to toggle
                         always = continuous TX (loopback testing)
--auto-tx                alias for --ptt always
--input-device DEVICE    sounddevice input device name/index
--output-device DEVICE   sounddevice output device name/index
--list-devices           list audio devices and exit
--ax25                   wrap each audio packet in an AX.25 UI frame
                         (default: off; not needed modem-to-modem)
--report                 print per-second RX stats
-v, --verbose            verbose logging
```

## Per-mode behaviour

Measured by `loop_test.py` running `sample.wav` through one NinoTNC, an
audio cross-wire, and the second NinoTNC back to a WAV — then scoring
the captured WAV against the source with normalised cross-correlation
(higher is closer; Opus passthrough caps around 0.75, Codec2 around
0.30). Each auto pick below is the highest-scoring config that
delivered ≥90% RX coverage in testing — anything that dropped chunks
of speech is rejected as a shipping default.

| Mode | Raw bps | Auto pick | Score | RX coverage | Notes |
|------|---------|-----------|-------|-------------|-------|
| 0 | 9600 GFSK AX.25 | opus:6000 | 0.75 | 90% | NinoTNC passes raw KISS Data; no `--ax25` needed |
| 1 | 19200 4FSK IL2Pc | opus:6000 | 0.75 | 100% | default; best mode |
| 2 | 9600 GFSK IL2Pc | opus:6000 | 0.75 | 100% | indistinguishable from mode 1 |
| 3 | 9600 4FSK IL2Pc | opus:6000 | 0.75 | 100% | indistinguishable from mode 1 |
| 4 | 4800 GFSK IL2Pc | opus:4500 | 0.55 | 100% | Opus 6000 saturates this channel and is rejected |
| 5 | 3600 QPSK IL2Pc | codec2:1200 | 0.32 | 100% | no Opus config stays at ≥90% here; Codec2 takes over |
| 6 | 1200 AFSK AX.25 | codec2:700 | 0.18 | 100% | bottom of the reliable range; low quality but continuous |
| 7 | 1200 AFSK IL2P | codec2:700 (best-effort) | 0.10 | ~50% | **unreliable**: IL2P (no CRC) lets corrupted bytes through; our magic-byte filter drops the garbage. Would need an app-layer CRC to fix |
| 8 | 300 BPSK IL2Pc | codec2:700 (best-effort) | 0 | 0% | **infeasible** — 300 bps raw is below Codec2's lowest mode + framing overhead |
| 9 | 600 QPSK IL2Pc | codec2:700 (best-effort) | 0 | 0% | **infeasible** |
| 10 | 1200 BPSK IL2Pc | codec2:700 (best-effort) | 0 | 0% | **infeasible** for our framing |
| 11 | 2400 QPSK IL2Pc | codec2:700 (best-effort) | varies | varies | unreliable; sometimes carries fragmentary audio, sometimes nothing |
| 12 | 300 AFSK AX.25 | codec2:700 (best-effort) | 0 | 0% | **infeasible** |
| 13 | 300 AFSK IL2P | codec2:700 (best-effort) | 0 | 0% | **infeasible** |
| 14 | 300 AFSK IL2Pc | codec2:700 (best-effort) | 0 | 0% | **infeasible** |

Modes 0–6 are the "shipping" set — each delivers ≥90% RX coverage with
its auto pick. Modes 7–14 receive a best-effort Codec2 700 config but
voice intelligibility ranges from poor to none; running in those modes
emits a warning at startup.

### Audio samples

30 seconds of the source WAV passed through one NinoTNC, an audio
cross-wire, the second NinoTNC, and back to disk — captured with
`loop_test.py --modes 0-7 --duration 30`. Source is mono 16-bit 44.1
kHz; received WAVs are mono 16-bit 48 kHz (codec resampled). Links go
to the raw file so your browser plays them directly.

| Mode | Auto pick | Score | Received WAV |
|------|-----------|-------|--------------|
| — (source) | — | — | [sample.wav](https://github.com/M0LTE/kissvox/raw/refs/heads/main/sample.wav) |
| 0 | opus:6000 | 0.748 | [rx_mode_00.wav](https://github.com/M0LTE/kissvox/raw/refs/heads/main/samples/rx_mode_00.wav) |
| 1 | opus:6000 | 0.753 | [rx_mode_01.wav](https://github.com/M0LTE/kissvox/raw/refs/heads/main/samples/rx_mode_01.wav) |
| 2 | opus:6000 | 0.753 | [rx_mode_02.wav](https://github.com/M0LTE/kissvox/raw/refs/heads/main/samples/rx_mode_02.wav) |
| 3 | opus:6000 | 0.753 | [rx_mode_03.wav](https://github.com/M0LTE/kissvox/raw/refs/heads/main/samples/rx_mode_03.wav) |
| 4 | opus:4500 | 0.543 | [rx_mode_04.wav](https://github.com/M0LTE/kissvox/raw/refs/heads/main/samples/rx_mode_04.wav) |
| 5 | codec2:1200 | 0.305 | [rx_mode_05.wav](https://github.com/M0LTE/kissvox/raw/refs/heads/main/samples/rx_mode_05.wav) |
| 6 | codec2:700 | 0.178 | [rx_mode_06.wav](https://github.com/M0LTE/kissvox/raw/refs/heads/main/samples/rx_mode_06.wav) |
| 7 | codec2:700 (best-effort) | 0.099 | [rx_mode_07.wav](https://github.com/M0LTE/kissvox/raw/refs/heads/main/samples/rx_mode_07.wav) — mostly dropouts |

## Known limits

- Half-duplex. Two people can't talk at the same time (the radios won't
  let you anyway).
- No FEC. A lost KISS packet = a 200 ms gap in the audio. Opus does its
  own concealment for missing packets, which softens it.
- No back-channel for adaptive rate. The TX side picks a rate at startup.
  Future: have the RX side report loss in its own TX windows and let the
  next session pick a lower rate.
- No identification beacons. This is a tech demo. In real licensed
  service you'd want a Morse/voice ID every 10 minutes.
