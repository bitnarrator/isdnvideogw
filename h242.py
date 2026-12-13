"""Small H.242 responder for an incoming H.320 call, G.711 A + H.261."""
import logging
import time
from h221 import Receiver, mux, synchronized
from fec import Video

MARK, ALAW, AUDIO, ONE, TWO, OFF, ON = 0xf8, 0x81, 0x12, 0x20, 0x21, 0x40, 0x41


class Incompatible(Exception):
    pass


class Exchange:
    def __init__(self, offer_two, label="H.320"):
        self.label = label
        self.offer_two = offer_two
        # Table A.1: QCIF, minimum picture interval 4/29.97, no restricted mode.
        self.local = (MARK, ALAW, 0xb4, 0xb9, 0x91 if offer_two else 0x90, 0xc2)
        self.index = 0
        self.skip = 0
        self.collect = None
        self.caps = None
        self.got_command = self.finished = self.full = False
        self.wait = 0
        self.peer_video = self.peer_two = False
        self.clear_candidate = False
        self.clear_since = None
        logging.debug("%s H.242 local BAS capabilities %s", label, bytes(self.local).hex(" "))

    def receive(self, ok, code, established=False):
        if not ok:
            self.full = False
        if self.skip:
            self.skip = code if self.skip == -1 else self.skip - 1
            return
        if code in (0xf9, 0xfe, 0xff):
            self.skip = -1
        elif 0xef <= code <= 0xf7:
            self.skip = 1
        elif code == MARK:
            if self.collect:
                caps = tuple(self.collect)
                # Alice sends 90 c2 (sometimes repeated) before ONE on hangup.
                # Keep the negotiated mode until Q.931 clears or a full set arrives.
                if established and set(caps) == {0x90, 0xc2} and caps[0] == 0x90:
                    self.clear_candidate = True
                    self.collect = []
                    return
                self.clear_candidate = False
                self.clear_since = None
                if self.finished and self.got_command:
                    # Fresh sequence A. Keep transmitting the current mode.
                    self.index = self.wait = 0
                    self.finished = self.full = self.got_command = False
                if caps != self.caps:
                    logging.info("%s BAS capabilities RX %s", self.label, bytes(caps).hex(" "))
                self.caps = caps
            self.collect = []
        elif 0x80 <= code < 0xe0 and self.collect is not None:
            if len(self.collect) < 128:
                self.collect.append(code)
            else:
                self.collect = None
        elif code < 0x80:
            if self.collect == [] and self.caps:
                if self.clear_candidate and code == ONE and self.clear_since is None:
                    self.clear_since = time.monotonic()
                    logging.debug("%s H.242 90 c2 + 1B, waiting for Q.931 call clearing", self.label)
                self.clear_candidate = False
                if not self.got_command:
                    logging.debug("%s H.242 first BAS command RX=0x%02x", self.label, code)
                self.got_command = True
            self.collect = None

    def next(self, ok):
        if not self.finished or not self.got_command:
            self.wait += 1
            if self.wait > 600:
                raise Incompatible("H.242 negotiation timed out after 12 s")
        if not self.finished:
            if self.index == 0:
                if ok and self.full and self.caps:
                    self.finished = True
                self.full = ok
            code = self.local[self.index]
            self.index = (self.index + 1) % len(self.local)
            return code
        if not self.got_command or not ok:
            return AUDIO
        caps = self.caps
        if 0x96 in caps or (0x82 in caps and ALAW not in caps):
            raise Incompatible("Restricted mode or µ-law only requested")
        if not any(x in (0x81, 0x83, 0x84, 0x85, 0xc3, 0xc4, 0xc5, 0xc6, 0xc7)
                   for x in caps):
            raise Incompatible("no compatible audio encoding")
        self.peer_video = any(a in (0xb4, 0xb5) and 0xb6 <= b <= 0xb9
                              for a, b in zip(caps, caps[1:]))
        self.peer_two = self.offer_two and any(0x91 <= x <= 0x95 for x in caps)
        return None


class Endpoint:
    def __init__(self, offer_two, label="H.320"):
        self.label = label
        self.exchange = Exchange(offer_two, label)
        self.first = Receiver()
        self.second = Receiver()
        self.tick = self.cycle = 0
        self.two = self.video = False
        self.fec = Video()
        self.lost = 0
        self.joined_at = None
        self.in_mode = False

    def ingest(self, leg, data):
        rx = self.second if leg == 2 else self.first
        was_aligned = rx.aligned
        losses, changes = rx.losses, rx.peer_changes
        for ok, code in rx.feed(data):
            if leg == 1:
                self.exchange.receive(ok, code, self.in_mode)
        if losses != rx.losses:
            loss = rx.last_loss
            logging.debug("%s H.221 B%d Frame alignment lost, ChannelNumber=%s "
                          "Losses=%d Reason=%s mono=%.6f Interval=%s Phase=%d "
                          "MFExpected=%s MFActual=%s FAWErrors=%d MFAErrors=%d",
                          self.label, leg, loss.channel, rx.losses, loss.reason, loss.when,
                          "-" if loss.interval is None else f"{loss.interval:.6f}s",
                          loss.phase, loss.expected, loss.seq, rx.faw_bad, rx.mfa_bad)
        elif not was_aligned and rx.aligned:
            logging.debug("%s H.221 B%d Frame alignment acquired, ChannelNumber=%s "
                          "Losses=%d Reacquisition=%s", self.label, leg, rx.channel,
                          rx.losses, "-" if rx.recovery_ms is None else f"{rx.recovery_ms:.1f}ms")
        if rx.aligned and changes != rx.peer_changes:
            logging.debug("%s H.221 B%d PeerSync=%s Changes=%d mono=%.6f",
                          self.label, leg, rx.peer_ok, rx.peer_changes, time.monotonic())

    def send(self, audio, latest, secondary):
        """Generate one simultaneous SMF for all connected bearers."""
        good = self.first.aligned and self.first.peer_ok
        sync = secondary and synchronized(self.first, self.second)
        ready = sync and self.second.peer_ok
        if self.in_mode:
            self.lost = 0 if good and (not self.two or ready) else self.lost + 1
            if self.lost > 100 and self.exchange.clear_since is None:
                raise Incompatible("Synchronization lost")
        if secondary and self.joined_at is None:
            self.joined_at = self.tick
        if secondary and not self.two and self.tick - self.joined_at > 600:
            raise Incompatible("Additional channel failed to synchronize")
        if self.two and not secondary:
            raise Incompatible("Additional channel disconnected")
        x = self.exchange
        code = x.next(good)
        if code is None:
            if not self.in_mode:
                logging.debug("%s H.242 mode G.711 A-law, H.261=%s 2B supported=%s",
                              self.label, x.peer_video, x.peer_two)
            self.in_mode = True
            if self.two and not x.peer_two:
                raise Incompatible("Peer withdrew 2B support")
            target_two = self.two or (x.peer_two and ready)
            target_video = x.peer_video
            if self.video and not target_video:
                code = OFF
            elif target_two != self.two:
                code = TWO
            else:
                code = (AUDIO, TWO if self.two else ONE,
                        ON if target_video else OFF)[self.cycle % 3]
                self.cycle += 1
        bits = self.fec.take(1376 if self.two else 128, latest) if self.video else b""
        result = mux(self.tick, audio, code, self.first.aligned, secondary, sync, bits)
        # §8.2: a mode command takes effect only at the next even frame.
        if code == TWO and not self.two:
            self.two = True
            logging.info("%s Additional channel synchronized, switching to 2B", self.label)
        if code == ON and not self.video:
            self.video = True
            logging.info("%s H.261 QCIF active", self.label)
        elif code == OFF and self.video:
            logging.debug("%s H.261 disabled", self.label)
            self.video = False
            self.fec = Video()
        self.tick += 1
        return result
