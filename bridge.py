"""Call routing and bearer pacing common to both hardware backends."""
from dataclasses import dataclass, field
import configparser
import logging
import re
import time
from urllib.parse import unquote_plus, urlsplit

from h221 import REVERSE, TICK, skew_ms
from h242 import Endpoint, Incompatible
from media import ALAW_TO_ULAW, SILENCE, Source

PHONE_BEARERS = (0x00, 0x10)  # Q.931 speech, 3.1 kHz audio
H320_BEARERS = (0x08, 0x11, 0x18)
ULAW, ALAW, UNSPECIFIED = 0x22, 0x23, 0xff

SECRET_FIELDS = ("key", "secret", "pass", "token", "auth", "sign", "credential",
                 "session", "cookie", "policy", "hdnea", "hdnts", "bearer", "ticket")


@dataclass
class Event:
    kind: str
    key: int
    data: bytes = b""
    called: str = ""
    caller: str = ""
    role: int = 0  # 0 unknown, 1 initial, 2 additional
    caller_visible: bool = True  # Presentation affects diagnostics only, never 2B pairing.
    bearer: int = 0x08
    layer1: int = UNSPECIFIED


def stream_for_log(source):
    """Render a route for diagnostics without changing the address passed to FFmpeg."""
    if source is None:
        return "-"
    if not source.isprintable():
        return "<invalid>"
    if source.startswith("test:"):
        return source if source[5:].isdigit() else "<test source>"
    try:
        url = urlsplit(source)
    except ValueError:
        return "<invalid>"
    if not url.netloc:
        return "<local file>" if not url.scheme or url.scheme == "file" else "<Source>"
    host = url.netloc
    if url.username or url.password is not None:
        host = "***@" + host.rsplit("@", 1)[1]
    parts = []
    for pair in url.query.split("&"):
        if not pair:
            parts.append("")
            continue
        name, sep, _ = pair.partition("=")
        key = re.sub("[^a-z0-9]", "", unquote_plus(name).lower())
        if not sep:
            pair = "***"
        elif key in ("sig", "pwd", "jwt", "user", "username") or any(s in key for s in SECRET_FIELDS):
            pair = name + "=***"
        parts.append(pair)
    return url._replace(netloc=host, query="&".join(parts), fragment="").geturl()


def load_config(path):
    cfg = configparser.ConfigParser(interpolation=None)
    with open(path, encoding="utf-8") as f:
        cfg.read_file(f)
    routes = dict(cfg["streams"])
    if not routes or any(not n.isascii() or not n.isdigit() or not u for n, u in routes.items()):
        raise ValueError("[streams] expects digits = source")
    for url in routes.values():
        if url.startswith("test:"):
            try:
                hz = int(url[5:])
            except ValueError:
                raise ValueError("Test frequency must be an integer") from None
            if not 100 <= hz <= 3000:
                raise ValueError("Test frequency outside 100–3000 Hz")
    return cfg["line"], routes


@dataclass
class Timing:
    last: float | None = None
    gap: float = 0
    max_gap: float = 0
    max_work: float = 0

    def arrive(self, now):
        if self.last is not None:
            self.gap = (now - self.last) * 1000
            self.max_gap = max(self.max_gap, self.gap)
        self.last = now


@dataclass
class Call:
    main: int
    number: str
    caller: str
    label: str
    endpoint: Endpoint | None  # Plain telephony uses the entire B channel for G.711.
    ulaw: bool = False
    started: float = field(default_factory=time.monotonic)
    extra: int = None
    cursor: int = None
    pending: bytearray = field(default_factory=bytearray)
    ready: set = field(default_factory=set)
    last: dict = field(default_factory=dict)
    rx: dict = field(default_factory=dict)
    tx: dict = field(default_factory=dict)
    timing: dict = field(default_factory=dict)
    silence_ticks: int = 0
    next_report: float = 5.0

    @property
    def keys(self):
        return [self.main] if self.extra is None else [self.main, self.extra]

    @property
    def offer_two(self):
        return self.endpoint is not None and self.endpoint.exchange.offer_two

    @property
    def codec(self):
        return "µ-law" if self.ulaw else "A-law"

    def report(self, elapsed, final=False):
        if not logging.getLogger().isEnabledFor(logging.DEBUG):
            return
        ep = self.endpoint
        if ep is None:
            logging.debug("%s %s Duration=%.2fs Mode=Phone G.711 %s TS=%d "
                          "RX=%dB TX=%dB FallbackSilence=%dms", self.label,
                          "Summary" if final else "Status", elapsed, self.codec, self.main,
                          self.rx.get(self.main, 0), self.tx.get(self.main, 0), self.silence_ticks * 20)
            return
        logging.debug("%s %s Duration=%.2fs Mode=%s H.261=%s FallbackSilence=%dms "
                      "BCHBlocks=%d FillBlocks=%d B1LeadMs=%s",
                      ep.label, "Summary" if final else "Status", elapsed,
                      "2B" if ep.two else "1B" if ep.in_mode else "Negotiation",
                      ep.video, self.silence_ticks * 20, ep.fec.sequence, ep.fec.fill,
                      skew_ms(ep.first, ep.second))
        for key, rx in zip(self.keys, (ep.first, ep.second)):
            timing = self.timing.get(key, Timing())
            bas = "-" if rx.last_code is None else f"0x{rx.last_code:02x}"
            logging.debug("%s TS=%d RX=%dB TX=%dB H.221 Sync=%s PeerSync=%s Channel=%s "
                          "SMF=%d FAWErrors=%d SyncLosses=%d BAS=%s Corrected=%d Unreadable=%d "
                          "MFAErrors=%d MFJumps=%d LastJump(expected,actual)=%s "
                          "PeerChanges=%d RxInterval=%.2fms RxMax=%.2fms ProcessingMax=%.2fms",
                          ep.label, key, self.rx.get(key, 0), self.tx.get(key, 0),
                          rx.aligned, rx.peer_ok, rx.channel, rx.frames, rx.faw_bad,
                          rx.losses, bas, rx.bas_fixed, rx.bas_bad, rx.mfa_bad,
                          rx.seq_jumps, rx.last_jump, rx.peer_changes, timing.gap,
                          timing.max_gap, timing.max_work)
            timing.max_gap = timing.max_work = 0


class Bridge:
    def __init__(self, line, routes, channels=2, reverse=False, factory=Source, limit=30):
        if channels not in (1, 2):
            raise ValueError("channels must be 1 or 2")
        self.line, self.routes = line, routes
        self.channels, self.reverse = channels, reverse
        self.factory, self.limit = factory, limit
        self.by_id = {}
        self.sources = {}
        self.call_no = 0

    def calls(self):
        return [c for k, c in self.by_id.items() if k == c.main]

    def log_route(self, e, label):
        if not logging.getLogger().isEnabledFor(logging.DEBUG):
            return
        caller = e.caller or "-"
        if e.caller and not e.caller_visible:
            caller = "withheld"
        logging.debug("%s TS=%d Caller=%s Called=%s Stream-URL=%s",
                      label, e.key, caller, e.called or "-", stream_for_log(self.routes.get(e.called)))

    def offer(self, e):
        def reject(cause, reason):
            self.log_route(e, "Rejected")
            logging.debug("TS=%d Destination=%s rejected, Cause=%d, %s",
                          e.key, e.called or "-", cause, reason)
            self.line.decide(e.key, cause)

        if e.called not in self.routes:
            return reject(1, "unknown destination number")
        phone = e.bearer in PHONE_BEARERS
        if phone and e.layer1 not in (UNSPECIFIED, 0, ALAW, ULAW):
            return reject(88, f"unsupported voice encoding Layer1=0x{e.layer1:02x}")
        if not phone and e.bearer not in H320_BEARERS:
            return reject(88, "incompatible service")
        # A phone call is independent even if a video call has the same two numbers.
        candidates = [c for c in self.calls() if not phone and c.endpoint is not None and e.caller and
                      (e.called, e.caller) == (c.number, c.caller)]
        if e.key in self.by_id:
            return reject(17, "timeslot already in use")
        if candidates and self.channels == 2:
            c = candidates[0]
            if e.role == 1 or len(candidates) != 1:
                return reject(17, "ambiguous additional call")
            if c.extra is not None or not c.offer_two:
                return reject(17, "no additional channel available for this call")
            if time.monotonic() - c.started > 30:
                return reject(17, "second channel setup window expired")
            c.extra = e.key
            logging.debug("%s Additional call TS=%d paired with TS=%d", c.label, e.key, c.main)
        elif e.role == 2:
            return reject(88, "additional call without a matching primary call")
        else:
            reserved = sum(1 + int(c.offer_two) for c in self.calls())
            free = self.line.capacity - reserved
            logging.debug("B channels available=%d reserved=%d Calls=%d/%d",
                          free, reserved, len(self.calls()), self.limit)
            if free < 1 or len(self.calls()) >= self.limit:
                return reject(17, "no free B channel" if free < 1 else "max_calls reached")
            offer_two = not phone and self.channels == 2 and free >= 2 and bool(e.caller)
            self.call_no += 1
            label = f"Call={self.call_no}"
            c = Call(e.key, e.called, e.caller, label, None if phone else Endpoint(offer_two, label),
                     ulaw=phone and e.layer1 == ULAW)
            if phone:
                logging.info("%s TS=%d Mode=Phone G.711 %s 64 kbit/s Bearer=0x%02x",
                             label, e.key, c.codec, e.bearer)
            elif not offer_two:
                reason = ("configuration" if self.channels == 1 else
                          "only one channel available" if free < 2 else "missing caller ID")
                logging.debug("%s 1B only, %s", label, reason)
        c.last[e.key] = time.monotonic()
        self.by_id[e.key] = c
        self.log_route(e, c.label)
        logging.info("%s Destination=%s TS=%d B channel %d", c.label, e.called, e.key, len(c.keys))
        self.line.decide(e.key, 0)

    def finish(self, c, ended=None, cause=16):
        c.report(time.monotonic() - c.started, final=True)
        for key in c.keys:
            self.by_id.pop(key, None)
            if key != ended:
                self.line.drop(key, cause)
        if c.number in self.sources and not any(x.number == c.number for x in self.calls()):
            self.sources.pop(c.number).close()
            logging.debug("Destination=%s last caller disconnected, source stopped", c.number)
        logging.info("%s ended", c.label)

    def order(self, data):
        return data.translate(REVERSE) if self.reverse else data

    def send(self, c):
        audio, picture, c.cursor = self.sources[c.number].read(c.cursor)
        if c.endpoint is None:
            # Keep all eight sample bits. No FAS, BAS or H.261 on a phone call.
            a, b = (audio.translate(ALAW_TO_ULAW) if c.ulaw else audio), None
        else:
            a, b = c.endpoint.send(audio, picture, c.extra in c.ready)
        self.line.send(c.main, self.order(a))
        c.tx[c.main] = c.tx.get(c.main, 0) + len(a)
        if audio is SILENCE:
            c.silence_ticks += 1
        if b is not None:
            self.line.send(c.extra, self.order(b))
            c.tx[c.extra] = c.tx.get(c.extra, 0) + len(b)

    def event(self, e):
        if e.kind == "reset":
            logging.debug("Line reset, active calls=%d", len(self.calls()))
            for c in self.calls():
                self.finish(c)
            return
        if e.kind == "offer":
            self.offer(e)
            return
        if e.kind == "rejected":
            # Already released in libpri. Do not touch a call occupying the requested TS.
            self.log_route(e, "Rejected")
            return
        c = self.by_id.get(e.key)
        if c is None:
            return
        if e.kind == "end":
            logging.debug("%s Disconnected TS=%d", c.label, e.key)
            self.finish(c, e.key)
            return
        c.last[e.key] = time.monotonic()
        try:
            if e.kind == "ready" and e.key not in c.ready:
                c.ready.add(e.key)
                logging.debug("%s TS=%d ready, Destination=%s Source=%s", c.label, e.key,
                              c.number, "existing" if c.number in self.sources else "new")
                if c.number not in self.sources:
                    self.sources[c.number] = self.factory(c.number, self.routes[c.number])
                if e.key == c.main:
                    # Small playout reserve. The first bearer's RX clock drives both.
                    for _ in range(3):
                        self.send(c)
                elif hasattr(self.line, "prime"):
                    self.line.prime(e.key)
            elif e.kind == "data" and e.key in c.ready:
                timing = None
                if c.endpoint is not None and logging.getLogger().isEnabledFor(logging.DEBUG):
                    if e.key not in c.timing:
                        c.timing[e.key] = Timing()
                    timing = c.timing[e.key]
                    timing.arrive(c.last[e.key])
                if e.key not in c.rx:
                    logging.debug("%s TS=%d first B-channel data after %.0fms", c.label,
                                  e.key, 1000 * (c.last[e.key] - c.started))
                previous = c.rx.get(e.key, 0)
                c.rx[e.key] = previous + len(e.data)
                if c.endpoint is None:
                    # The incoming samples supply the E1 clock only. Discard their contents.
                    for _ in range((previous % TICK + len(e.data)) // TICK):
                        self.send(c)
                elif e.key != c.main:
                    c.endpoint.ingest(2, self.order(e.data))
                else:
                    c.pending.extend(self.order(e.data))
                    while len(c.pending) >= TICK:
                        c.endpoint.ingest(1, c.pending[:TICK])
                        del c.pending[:TICK]
                        self.send(c)
                if e.key == c.main:
                    elapsed = c.last[e.key] - c.started
                    if elapsed >= c.next_report:
                        c.report(elapsed)
                        c.next_report = elapsed + 5.0
                if timing is not None:
                    # Include synchronous report I/O in the following window.
                    timing.max_work = max(timing.max_work, (time.monotonic() - timing.last) * 1000)
        except (Incompatible, BufferError) as err:
            logging.warning("%s TS=%d %s", c.label, e.key, err)
            self.finish(c, cause=41 if isinstance(err, BufferError) else 88)

    def expire(self):
        now = time.monotonic()
        for c in self.calls():
            clear_since = c.endpoint.exchange.clear_since if c.endpoint else None
            if clear_since is not None and now - clear_since >= 2.0:
                logging.info("%s normal call clearing after H.242 shutdown", c.label)
                self.finish(c, cause=16)
                continue
            for key, when in c.last.items():
                if now - when > (3 if key in c.ready else 12):
                    logging.warning("%s TS=%d %.1fs %s", c.label, key, now - when,
                                    "without B-channel data" if key in c.ready else "waiting for readiness")
                    self.finish(c, cause=41)
                    break

    def close(self):
        sources = list(self.sources.values())
        for c in self.calls():
            self.finish(c)
        for src in sources:
            src.worker.join(timeout=2)
