"""Octet-synchronous H.221, one or two unrestricted B channels.

Internal byte order is network/MSB first. Each tick is one sub-multiframe
(SMF), 20 ms or 160 octets per bearer. No processing of caller media.
"""
from collections import deque
from dataclasses import dataclass
from functools import lru_cache
import time

TICK = 160
MF = TICK * 8
BITS = tuple(bytes(int(b) for b in f"{n:08b}") for n in range(256))
LSB = bytes(i & 1 for i in range(256))
REVERSE = bytes(int(f"{i:08b}"[::-1], 2) for i in range(256))
FAW = BITS[0x1B][1:]
MFA = bytes([0, 0, 1, 0, 1, 1])


def remainder(value, poly):
    while value.bit_length() >= poly.bit_length():
        value ^= poly << (value.bit_length() - poly.bit_length())
    return value


def number(bits):
    n = 0
    for bit in bits:
        n = n * 2 + bit
    return n


def bas_word(code):
    """H.221 §3.1, Table 2. b0 and p0 are the high bits."""
    b, p = BITS[code], BITS[remainder(code << 8, 0x1D7)]
    return bytes(b[i] for i in (0, 3, 2, 1, 5, 4, 6, 7)) + bytes(
        p[i] for i in (2, 1, 0, 4, 3, 5, 6, 7))


BAS = tuple(bas_word(n) for n in range(256))
WORDS = {number(w): i for i, w in enumerate(BAS)}


def decode_bas(bits):
    word = number(bits)
    if word in WORDS:
        return WORDS[word]
    distance, code = min(((word ^ w).bit_count(), c) for w, c in WORDS.items())
    return code if distance <= 2 else None


@lru_cache(maxsize=64)
def multiframe(n, channel):
    # Fig. 4. Descending counter, numbering enabled. TEA and R are zero.
    return bytes([n & 1, 0, n >> 1 & 1, 0, n >> 2 & 1, 1, n >> 3 & 1, 0,
                  1, 1, channel & 1, 1, channel >> 1 & 1, 0, 0, 0])


def service(tick, channel, aligned, code):
    pos = 2 * (tick % 8)
    m = multiframe(-(tick // 8) % 16, channel)
    # CRC-4 disabled per §2.6. E=0 and C1..C4=1111.
    even = m[pos:pos+1] + FAW + BAS[code][:8]
    odd = bytes([m[pos+1], 1, int(not aligned), 0, 1, 1, 1, 1]) + BAS[code][8:]
    return even + odd


def mux(tick, audio, code, aligned, secondary, sync, video=b""):
    """Video consists of unpacked bits, 128 (1B) or 1376 (2B) per SMF."""
    if len(audio) != TICK or len(video) not in (0, 128, 1376):
        raise ValueError("invalid SMF size")
    two = len(video) == 1376
    if two and not secondary:
        raise ValueError("missing second channel")
    a = bytearray(audio)
    b = bytearray(b'\xff' * TICK) if secondary else None
    s1 = service(tick, 1, aligned, code)
    s2 = service(tick, 2, sync, 0x32) if secondary else None
    k = 0
    for i in range(TICK):
        j = i % 80
        if j < 16:
            s = (i // 80) * 16 + j
            a[i] = (a[i] & 254) | s1[s]
            if secondary:
                b[i] = (b[i] & 254) | s2[s]
        elif video:
            a[i] = (a[i] & 254) | video[k]
            k += 1
        if two:
            # H.221 Fig. 5j, ordered by octet, then bearer, then bit.
            width = 7 if j < 16 else 8
            field = number(video[k:k+width])
            b[i] = (field << 1) | (b[i] & 1) if width == 7 else field
            k += width
    return bytes(a), bytes(b) if secondary else None


def faw_errors(bits):
    return sum(a != b for a, b in zip(bits[1:8], FAW)) + (bits[81] != 1)


@dataclass(frozen=True)
class Loss:
    when: float
    interval: float | None
    reason: str
    phase: int
    channel: int | None
    seq: int | None
    expected: int | None


class Receiver:
    """Acquire frame phase even if the driver starts mid-frame."""
    def __init__(self):
        self.buf = bytearray()
        # Lifetime counters survive a re-acquisition of frame alignment.
        self.frames = self.faw_bad = self.bas_bad = self.bas_fixed = self.losses = 0
        self.mfa_bad = self.seq_jumps = self.peer_changes = 0
        self.last_loss = self.last_jump = self.recovery_ms = None
        self.reset()

    def reset(self):
        self.aligned = self.peer_ok = False
        self.phase = self.bad = self.bad_mfa = 0
        self.channel = self.seq = None
        self.expected = self.previous_peer = None
        self.last_code = None
        self.flags = bytearray()
        self.recent = deque(maxlen=32)

    def acquire(self):
        pos = 0
        while len(self.buf) - pos >= MF:
            p = self.buf.find(FAW, pos+1)
            if p < 0:
                pos = len(self.buf) - MF + 1
                break
            pos = p - 1
            if len(self.buf) - pos < MF:
                break
            block = self.buf[pos:pos+MF]
            if (block[80:960:TICK] == MFA and
                    all(not faw_errors(block[i:i+82]) for i in range(0, MF, TICK))):
                self.aligned = True
                if self.last_loss is not None:
                    self.recovery_ms = (time.monotonic() - self.last_loss.when) * 1000
                break
            pos += 1
        del self.buf[:pos]

    def feed(self, raw):
        self.buf.extend(raw.translate(LSB))
        result = []
        while True:
            if not self.aligned:
                self.acquire()
            if not self.aligned or len(self.buf) < TICK:
                break
            part = self.buf[:TICK]
            del self.buf[:TICK]
            errors = faw_errors(part)
            self.frames += 1
            self.faw_bad += int(bool(errors))
            self.bad = self.bad + 1 if errors else 0
            self.flags.extend([part[0], part[80]])
            self.peer_ok = part[82] == 0
            if self.previous_peer is not None and self.previous_peer != self.peer_ok:
                self.peer_changes += 1
            self.previous_peer = self.peer_ok
            phase = self.phase
            self.phase += 1
            if self.phase == 8:
                f = self.flags
                self.bad_mfa = self.bad_mfa + 1 if f[1:12:2] != MFA else 0
                self.mfa_bad += int(bool(self.bad_mfa))
                self.channel = f[10] + 2*f[12] + 4*f[13]
                self.expected = (self.seq - 1) % 16 if self.seq is not None else None
                self.seq = number(f[0:8:2][::-1]) if f[8] else None
                if self.expected is not None and self.seq is not None and self.seq != self.expected:
                    self.seq_jumps += 1
                    self.last_jump = (self.expected, self.seq)
                self.flags = bytearray()
                self.phase = 0
            if self.bad >= 3 or self.bad_mfa >= 3:
                now = time.monotonic()
                reason = "FAW+MFA" if self.bad >= 3 and self.bad_mfa >= 3 else (
                    "FAW" if self.bad >= 3 else "MFA")
                self.last_loss = Loss(now, now - self.last_loss.when if self.last_loss else None,
                                      reason, phase, self.channel, self.seq, self.expected)
                self.recovery_ms = None
                self.losses += 1
                self.reset()
                break
            if self.seq is not None:
                self.recent.append(((self.seq - 1) % 16, (self.phase - 1) % 8)
                                   if self.phase else (self.seq, 7))
            if errors <= 2:
                bits = part[8:16] + part[88:96]
                code = decode_bas(bits)
                if code is not None:
                    self.bas_fixed += int(bits != BAS[code])
                    self.last_code = code
                    result.append((self.peer_ok, code))
                else:
                    self.bas_bad += 1
        return result


def skew_ms(r1, r2):
    """Signed B1 lead in decoded SMFs, modulo the 2.56 s counter cycle."""
    if any(not r.aligned or r.seq is None or not r.recent for r in (r1, r2)):
        return None
    def position(rx):
        seq, phase = rx.recent[-1]
        return -8 * seq + phase
    return ((position(r1) - position(r2) + 64) % 128 - 64) * 20


def synchronized(r1, r2):
    # Only signalling is consumed in the return direction. Match delayed
    # sub-multiframe identifiers within the last 640 ms, discard user data.
    if not (r1.aligned and r2.aligned and r1.channel == 1 and r2.channel == 2
            and r1.seq is not None and r2.seq is not None and r2.last_code == 0x32
            and r1.recent and r2.recent):
        return False
    return r1.recent[-1] in r2.recent or r2.recent[-1] in r1.recent
