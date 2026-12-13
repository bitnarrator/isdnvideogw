"""Loopback, recording and independent readback of outbound bearer files."""
import logging
from pathlib import Path
import time

from bridge import ALAW, Bridge, Event
from h221 import TICK, decode_bas, remainder
from h242 import Endpoint
from media import SILENCE


class MemoryLine:
    def __init__(self, capacity):
        self.capacity = capacity
        self.frames = []
        self.accepted = []

    def decide(self, key, cause):
        if cause:
            raise RuntimeError(f"Call {key} rejected, Cause {cause}")
        self.accepted.append(key)

    def send(self, key, data):
        if key == 1:
            self.frames.append([data, b"\xff" * TICK])
        else:
            self.frames[-1][1] = data

    def drop(self, key, cause):
        self.accepted.remove(key)


def readback(frames, directory):
    video, two = False, False
    audio, pictures = bytearray(), bytearray()
    fifo = buf = n = length = blocks = fill = 0
    counts = [0, 0]
    for a, b in frames:
        audio.extend(octet & 254 for octet in a)
        bas = decode_bas(bytes(a[j] & 1 for j in (*range(8,16), *range(88,96))))
        if bas is None:
            raise ValueError("unreadable BAS word")
        if video:
            counts[int(two)] += 1
            for i, octet in enumerate(a):
                reserved = i % 80 < 16
                if not reserved:
                    fifo, n = fifo * 2 + (octet & 1), n + 1
                if two:
                    fifo = (fifo << (8 - reserved)) | (b[i] >> reserved)
                    n += 8 - reserved
                if n >= 512:
                    n -= 512
                    word = fifo >> n
                    fifo &= (1 << n) - 1
                    if word >> 511 != int("00011011"[blocks % 8]):
                        raise ValueError("incorrect FEC frame phase")
                    if remainder(word & ((1 << 511)-1), 0x495c9):
                        raise ValueError("BCH check failed")
                    blocks += 1
                    if (word >> 510) & 1:
                        buf = (buf << 492) | ((word >> 18) & ((1 << 492)-1))
                        length += 492
                        whole, length = divmod(length, 8)
                        pictures.extend((buf >> length).to_bytes(whole, "big"))
                        buf &= (1 << length) - 1
                    else:
                        fill += 1
        if bas in (0x20, 0x21):
            two = bas == 0x21
        if bas in (0x40, 0x41):
            video = bas == 0x41
    # The last picture can be cut off by hangup. Retain complete pictures only.
    starts = [i for i in range(len(pictures)-2)
              if pictures[i:i+2] == b"\0\1" and pictures[i+2] < 16]
    if len(starts) < 2:
        raise ValueError("No complete picture. Check the source or run a longer demo.")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "video.h261").write_bytes(pictures[:starts[-1]])
    (directory / "audio.alaw").write_bytes(audio)
    for i in (0, 1):
        (directory / f"channel{i+1}.bin").write_bytes(b"".join(row[i] for row in frames))
    return dict(pictures=len(starts)-1, blocks=blocks, fill=fill,
                single_ticks=counts[0], dual_ticks=counts[1])


def demo(number, routes, channels, duration, directory, phone=False):
    if number not in routes:
        raise ValueError("Unknown number")
    if phone:
        channels = 1
    line = MemoryLine(channels)
    bridge = Bridge(line, routes, channels)
    logging.debug("Simulation Destination=%s Channels=%d Duration=%ds", number, channels, duration)
    peer = None if phone else Endpoint(channels == 2, label="Demo peer")
    try:
        bridge.event(Event("offer", 1, called=number, caller="123", role=1,
                           bearer=0x00 if phone else 0x08, layer1=ALAW if phone else 0xff))
        bridge.event(Event("ready", 1))
        start = time.monotonic()
        extra = False
        for tick in range(int(duration * 50)):
            if channels == 2 and tick >= 50 and peer.exchange.peer_two and not extra:
                bridge.event(Event("offer", 2, called=number, caller="123", role=2))
                bridge.event(Event("ready", 2))
                extra = True
            if phone:
                main = SILENCE
            else:
                main, second = peer.send(SILENCE, None, extra)
                incoming = line.frames[tick]
                peer.ingest(1, incoming[0])
                if extra:
                    peer.ingest(2, incoming[1])
                    bridge.event(Event("data", 2, second))
            bridge.event(Event("data", 1, main))
            if 1 not in line.accepted:
                raise RuntimeError("Call dropped")
            time.sleep(max(0, start + (tick+1)*0.02 - time.monotonic()))
        if phone and bridge.by_id[1].cursor is None:
            raise RuntimeError("No audio from FFmpeg. Check the source and demo duration.")
    finally:
        bridge.close()
    if phone:
        # Exclude three priming frames beyond the simulated playout window.
        data = b"".join(row[0] for row in line.frames[:int(duration * 50)])
        out = Path(directory)
        out.mkdir(parents=True, exist_ok=True)
        (out / "audio.alaw").write_bytes(data)
        logging.info("Voice test G.711 A-law, %d bytes in %s", len(data), out / "audio.alaw")
        return {"audio_bytes": len(data)}
    stats = readback(line.frames, directory)
    if channels == 2 and not stats["dual_ticks"]:
        raise RuntimeError("Failed to enter 2B mode")
    logging.info("Readback test %s", stats)
    return stats
