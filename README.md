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

- **Codec**: Opus, 6 kbps CBR by default. 20 ms frames; we pack 10 per
  KISS packet, so end-to-end audio latency is ~200 ms plus TXDELAY plus
  the radio's key-up.
- **Modem mode**: NinoTNC mode 1 (19200 4FSK) by default. Mode 0
  (9600 GFSK) and mode 2 (9600 GFSK IL2P+CRC) also work — set with
  `--mode`. Plenty of headroom for 6 kbps audio plus packet overhead.
- **Transport**: plain KISS Data (command 0x00), port 0. No AX.25, no
  ACKMODE. Audio is a lossy stream — drop a packet, move on. NinoTNCs
  pass arbitrary KISS Data through without requiring AX.25 framing; if
  you want to ride alongside AX.25 receivers, pass `--ax25` to wrap each
  packet in a UI frame.
- **Half-duplex**: PTT via the space bar (`pynput`). The NinoTNC keys
  the radio's PTT line for us.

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
--mode N                 NinoTNC mode 0-15 (default 1 = 19200 4FSK)
--no-set-mode            skip sending SETHW at startup
--txdelay-ms MS          KISS TXDELAY, ms (default 50)
--bitrate BPS            Opus bitrate (default 6000)
--frames-per-packet N    Opus frames per KISS packet (default 10 = 200ms)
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
