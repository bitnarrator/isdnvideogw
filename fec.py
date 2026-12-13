"""H.261 §5.4. One alignment bit and one BCH(511,493) word per block."""
from h221 import BITS, remainder

GENERATOR = 0x495C9
MASK = (1 << 492) - 1
# Byte-wise polynomial division. 493 information bits are left-padded to 496.
TABLE = tuple(remainder(i << 18, GENERATOR) for i in range(256))


def block(sequence, payload=None):
    info = MASK if payload is None else (1 << 492) | payload
    crc = 0
    for b in info.to_bytes(62, "big"):
        crc = ((crc << 8) & 0x3ffff) ^ TABLE[(crc >> 10) ^ b]
    frame = (BITS[0x1B][sequence % 8] << 511) | (info << 18) | crc
    return frame.to_bytes(64, "big")


class Video:
    """Retain a partial word over fill blocks. Only whole intra pictures
    are skipped when the source outruns the channel."""
    def __init__(self):
        self.sequence = self.length = self.pending = 0
        self.fill = 0
        self.out = bytearray()
        self.last = None

    def take(self, count, latest):
        while len(self.out) < count:
            if self.length < 492 and latest is not None and latest is not self.last:
                self.last = latest
                self.length += len(latest) * 8
                self.pending = self.pending << (len(latest)*8) | int.from_bytes(latest, "big")
            payload = None
            if self.length >= 492:
                self.length -= 492
                payload = self.pending >> self.length
                self.pending &= (1 << self.length) - 1
            if payload is None:
                self.fill += 1
            encoded = block(self.sequence, payload)
            self.sequence += 1
            self.out.extend(b"".join(BITS[b] for b in encoded))
        chunk = self.out[:count]
        del self.out[:count]
        return chunk
