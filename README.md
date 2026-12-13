# isdnvideogw

⚠️ ATTENTION: Built with AI

Stream live video and local media to ISDN videophones and ordinary ISDN
telephones. The dialed number selects the media source. FFmpeg runs once
per active destination number, so callers to the same number share a stream.
Media flows from the gateway to the caller.

- **Video calls** use H.320 with H.221 framing, H.242 negotiation, H.261 QCIF
  video and G.711 A-law audio over one or two B channels.
- **Voice calls** use G.711 A-law or µ-law at 64 kbit/s on one B channel.

Two-channel calls work with AVM Alice and a Yate PBX in the test setup.
Intermittent H.221 synchronization losses on the physical line remain
under investigation. See the [diagnostics guide](DIAGNOSTICS.md).

## Hardware Requirements

For live calls you need:

- An [Osmocom icE1usb E1-to-USB adapter](https://shop.sysmocom.de/Osmocom-icE1usb-E1-interface-for-USB/icE1usb-kit)
  from the sysmocom shop.
- A host with a USB port running Debian 13.
- A channelized E1 connection with DSS1 signaling and suitable cabling.
  The gateway operates as terminal equipment (TE).

The local demos and unit tests run without E1 hardware.

## Try it locally

Install Python 3, Make and FFmpeg with the `h261` and `pcm_alaw` encoders.
Run these commands from the project directory.

```sh
sudo apt install python3 ffmpeg make
cp -n gateway.ini.example gateway.ini
python3 gateway.py check
make test
python3 gateway.py demo 1222 --channels 2 --seconds 12
python3 gateway.py demo 1222 --phone --out demo-output/phone
```

The example number `1222` plays a test pattern and a 440 Hz tone.
The video demo reads back both B channels and writes `video.h261`,
`audio.alaw`, `channel1.bin` and `channel2.bin` to `demo-output/`.
The voice demo writes only `demo-output/phone/audio.alaw`.

## Run on E1

**Install `osmo-e1d` from the official Osmocom repository.** Configure
[osmocom:latest for Debian 13](https://downloads.osmocom.org/packages/osmocom:/latest/Debian_13/)
as an APT source, then check the candidate version.

```sh
sudo apt update
apt-cache policy osmo-e1d
```

Verify that the candidate comes from `downloads.osmocom.org`, then build
the libpri adapter.

```sh
sudo apt install build-essential libpri-dev osmo-e1d
make
```

Configure and start osmo-e1d for your hardware. The gateway user needs
access to `/tmp/osmo-e1d.ctl`. Check the line before starting the gateway.

```sh
python3 gateway.py check --line
python3 gateway.py serve
```

The check queries the line without reserving any timeslots. The server
opens timeslot 16 for the D channel. When the log shows `D-channel: link`,
the gateway is ready to accept calls.

## Configuration

In the `[line]` section of `gateway.ini`, set `interface` and `port` to select
the E1 line. With `channels = 2`, the gateway can pair two calls with matching
caller IDs and destination numbers. Without a caller ID, it offers one B channel.

Under `[streams]`, add one entry per destination, for example
`1223 = /srv/video/talk.mp4`. FFmpeg-compatible stream URLs also work.
Provide both audio and video tracks.

Keep local configuration, debug logs and channel captures private.
Redact sensitive data before sharing them.

## Integration tests

Run these tests on a separate machine with no running osmo-e1d instance
and no physical E1 hardware attached. Use the Osmocom package source above.

- `make test-vpair` starts a virtual E1 pair and tests a two-channel libpri call.
- `make test-vpair VPAIR_ARGS=--mixed` adds a simultaneous voice call.
