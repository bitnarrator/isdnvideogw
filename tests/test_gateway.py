from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from bridge import ALAW, ULAW, Bridge, Event, load_config, stream_for_log
from fec import block, Video
from h221 import (BAS, BITS, Receiver, REVERSE, decode_bas, mux, number, remainder,
                  service, synchronized)
from h242 import Exchange, Endpoint, Incompatible, MARK, AUDIO, ONE, ON
from media import ALAW_TO_ULAW, Pictures, SILENCE, ffmpeg_reason
from osmo import Timeslots


class Framing(unittest.TestCase):
    def test_bch_reference(self):
        # ITU-T H.261 (1993) §5.4.2, Fi = 0 followed by 492 ones.
        self.assertEqual(int.from_bytes(block(0), "big") & 0x3ffff, 0b011011010100011011)
        for i in range(8):
            w = int.from_bytes(block(i, 1234567*i), "big")
            self.assertEqual(w >> 511, int("00011011"[i]))
            self.assertEqual(remainder(w & ((1 << 511)-1), 0x495c9), 0)

    def test_bas_distance_and_correction(self):
        self.assertEqual(number(BAS[MARK]), 0xf450)
        self.assertEqual(number(BAS[ON]), 0x1138)
        words = [number(b) for b in BAS]
        self.assertEqual(min((a ^ b).bit_count() for a in words for b in words if a != b), 5)
        for i in range(16):
            for j in range(i+1, 16):
                bad = bytearray(BAS[MARK])
                bad[i] ^= 1
                bad[j] ^= 1
                self.assertEqual(decode_bas(bad), MARK)

    def test_multiframe(self):
        fs = [service(i, 1, True, 0x12) for i in range(16)]
        self.assertEqual(fs[0][:8], BITS[0x1b])
        self.assertEqual(fs[0][16:24], BITS[0x4f])
        self.assertEqual([x[16] for x in fs[:6]], [0,0,1,0,1,1])
        self.assertEqual([x[0] for x in fs[:8]], [0,0,0,0,1,1,0,0])
        self.assertEqual([x[0] for x in fs[8:]], [1,1,1,1,1,1,0,0])

    def test_video_order(self):
        bits = bytes([0,1,0,0,0,0,1]*16+[1]+[0]*7+[1]+[1]*9+[0]*1246)
        a, b = mux(0, SILENCE, 0x41, True, True, True, bits)
        self.assertEqual(b[0] >> 1, 0b0100001)
        self.assertEqual((a[16] & 1, b[16], a[17] & 1, b[17]), (1, 1, 1, 255))
        self.assertEqual(bytes(x & 254 for x in a), b'\xd4'*160)

    def test_unaligned_and_loss(self):
        rx = Receiver()
        data = b"\x00"*53 + b"".join(mux(i, SILENCE, 0x41, True, False, False)[0]
                                   for i in range(24))
        codes = []
        for j in range(0, len(data), 33):
            codes.extend(rx.feed(data[j:j+33]))
        self.assertEqual(codes, [(True,0x41)]*24)
        self.assertEqual(rx.seq, 14)
        rx.feed(bytes(3*160))
        self.assertFalse(rx.aligned)
        self.assertEqual(len(rx.feed(data)), 24)

    def test_differential_delay(self):
        first, second = Receiver(), Receiver()
        for i in range(26):
            a,b = mux(i, SILENCE, ONE, True, True, True)
            first.feed(a)
            if i < 17:
                second.feed(b)
        self.assertTrue(synchronized(first, second))
        self.assertFalse(synchronized(first, first))
        second.last_code = 0x33
        self.assertFalse(synchronized(first, second))

    def test_filler_and_bit_order(self):
        v = Video()
        self.assertEqual(v.take(512, None), b''.join(BITS[c] for c in block(0)))
        self.assertEqual(b'\x12'.translate(REVERSE), b'\x48')
        self.assertEqual(REVERSE.translate(REVERSE), bytes(range(256)))

    def test_picture_reassembly(self):
        p = Pictures()
        packet = b'\0\1\x00\x16\0\1\x10\xaa'
        chunks = [packet[:2], packet[2:] + b'\0\1', packet[2:], packet]
        self.assertEqual([x for chunk in chunks for x in p.feed(chunk)], [packet, packet])


class Negotiation(unittest.TestCase):
    def test_itu_h242_appendix_i(self):
        exchange = Exchange(True)
        caps = [MARK, 0x85, 0x84, 0xb4, 0xb8, 0x91]
        for x in caps*4 + [MARK, 0x1d]:
            exchange.receive(True, x)
            exchange.next(True)
        self.assertIsNone(exchange.next(True))
        self.assertTrue(exchange.peer_video and exchange.peer_two)

    def test_no_fake_caps_in_extension(self):
        x = Exchange(True)
        for code in (MARK, 0x81, 0xf9, 3, 0xb4, 0xb7, 0x91, MARK, AUDIO):
            x.receive(True, code)
        for _ in range(15):
            x.next(True)
        self.assertFalse(x.peer_video or x.peer_two)

    def test_no_unsupported_restrict(self):
        x = Exchange(True)
        for code in (MARK, 0x81, 0x96, MARK, AUDIO):
            x.receive(True, code)
        with self.assertRaises(Incompatible):
            for _ in range(12):
                x.next(True)

    def test_no_bas_timeout(self):
        e = Endpoint(False)
        with self.assertRaises(Incompatible):
            for _ in range(601):
                e.send(SILENCE, None, False)

    def test_dual_mode(self):
        a,b = Endpoint(True), Endpoint(True)
        for tick in range(100):
            first, second = [x.send(SILENCE, None, tick >= 50) for x in (a,b)]
            for device, (main, extra) in ((a, second), (b, first)):
                device.ingest(1, main)
                if extra is not None:
                    device.ingest(2, extra)
            if tick < 58:
                self.assertFalse(a.two or b.two)
        self.assertTrue(a.two and b.two and a.video and b.video)
        with self.assertRaises(Incompatible):
            a.send(SILENCE, None, False)


class Line:
    capacity = 4
    def __init__(self):
        self.decisions = {}
        self.drops = []
        self.tx = []
    def decide(self,key,cause):
        self.decisions[key] = cause
    def send(self,key,data):
        self.tx.append((key,data))
    def drop(self,key,cause):
        self.drops.append(key)


class FakeSource:
    def __init__(self, number, url):
        self.closed = False
    def read(self, pos):
        return SILENCE, None, pos
    def close(self):
        self.closed = True


class Routing(unittest.TestCase):
    def setUp(self):
        self.line = Line()
        self.b = Bridge(self.line, {"0042":"test:440","44":"test:600"}, factory=FakeSource)

    def ring(self, k, called="0042", caller="123"):
        self.b.event(Event("offer", k, called=called, caller=caller))
        return self.line.decisions[k]

    def test_exact_routing_and_capacity(self):
        self.assertEqual(self.ring(4,"42"), 1)
        self.assertEqual(self.ring(1), 0)
        self.assertEqual(self.ring(2, "44"), 0)
        self.assertEqual(self.ring(3, caller="456"), 17)
        self.assertEqual(self.ring(4), 0)
        self.assertEqual(self.ring(5), 17)
        self.assertEqual(self.b.by_id[1].extra, 4)
        self.b.event(Event("end",4))
        self.assertEqual(self.line.drops, [1])

    def test_no_anonymous_pairing(self):
        self.ring(1,caller="")
        self.ring(2,caller="")
        self.assertEqual(len(self.b.calls()), 2)
        self.assertFalse(self.b.by_id[1].endpoint.exchange.offer_two)

    def test_shared_source_and_partial_data(self):
        for i in (1,2):
            self.ring(i,caller=str(i))
            self.b.event(Event("ready",i))
        self.assertEqual(len(self.b.sources), 1)
        source = self.b.sources["0042"]
        self.b.event(Event("data",1,bytes(159)))
        n = len(self.line.tx)
        self.b.event(Event("data",1,bytes(1)))
        self.assertEqual(len(self.line.tx),n+1)
        self.b.event(Event("end",1))
        self.assertFalse(source.closed)
        self.b.event(Event("reset",0))
        self.assertTrue(source.closed)
        self.assertFalse(self.b.by_id)

    def test_ini(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)/"test.ini"
            p.write_text("[line]\n[streams]\n0042 = https://example.org/a%20b\n")
            self.assertEqual(load_config(p)[1]["0042"], "https://example.org/a%20b")
            p.write_text("[line]\n[streams]\n004* = test:200\n")
            with self.assertRaises(ValueError):
                load_config(p)

    def test_no_ts_zero(self):
        with self.assertRaises(ValueError):
            Timeslots(0,0).open(0)


class Phone(unittest.TestCase):
    def setUp(self):
        self.line = Line()
        self.bridge = Bridge(self.line, {"1222": "test:440"}, factory=FakeSource)

    def offer(self, key, bearer=0, **kwargs):
        self.bridge.event(Event("offer", key, called="1222", caller="2221",
                                bearer=bearer, **kwargs))
        return self.line.decisions[key]

    def test_speech_preserves_all_bits_and_ignores_input(self):
        self.assertEqual(self.offer(5), 0)
        self.bridge.event(Event("ready", 5))
        self.assertEqual(self.line.tx, [(5, SILENCE)] * 3)
        sample = bytes(range(160))
        self.bridge.sources["1222"].read = lambda pos: (sample, b"ignored", 160)
        self.bridge.event(Event("data", 5, b"\x00" * 159))
        self.assertEqual(len(self.line.tx), 3)
        self.bridge.event(Event("data", 5, b"\xff"))
        for _ in range(650):  # Beyond the H.242 timeout, without any H.221 frames.
            self.bridge.event(Event("data", 5, bytes(160)))
        self.assertEqual(self.line.tx[3:], [(5, sample)] * 651)
        self.assertIsNone(self.bridge.by_id[5].endpoint)
        self.assertFalse(self.line.drops)

    def test_mixed_calls_share_only_the_media(self):
        for ts, bearer in [(1, 0x08), (5, 0x00), (6, 0x10), (17, 0x08)]:
            self.assertEqual(self.offer(ts, bearer), 0)
            self.bridge.event(Event("ready", ts))
        self.assertEqual(len(self.bridge.calls()), 3)
        self.assertEqual(self.bridge.by_id[1].keys, [1, 17])
        self.assertEqual(self.bridge.by_id[5].keys, [5])
        self.assertEqual(self.bridge.by_id[6].keys, [6])
        self.assertEqual(self.offer(7), 17)
        source = self.bridge.sources["1222"]
        self.bridge.event(Event("end", 5))
        self.assertFalse(self.line.drops)
        self.bridge.event(Event("end", 1))
        self.assertEqual(self.line.drops, [17])
        self.assertFalse(source.closed)
        self.bridge.event(Event("end", 6))
        self.assertTrue(source.closed)

    def test_unknown_number_and_unsupported_services(self):
        self.bridge.event(Event("offer", 1, called="9999", bearer=0))
        self.assertEqual(self.line.decisions[1], 1)
        self.assertEqual(self.offer(2, 0x09), 88)
        self.assertEqual(self.offer(3, 0, layer1=0x25), 88)
        self.assertFalse(self.bridge.calls())

    def test_phone_uses_only_one_slot(self):
        self.line.capacity = 2
        self.assertEqual(self.offer(1), 0)
        self.assertEqual(self.offer(2), 0)
        self.assertEqual(self.offer(3), 17)
        self.bridge.event(Event("end", 1))
        self.assertEqual(self.offer(3), 0)

    def test_reverse_bits_and_mulaw(self):
        self.bridge.reverse = True
        for key, layer1 in [(1, ALAW), (2, ULAW)]:
            self.assertEqual(self.offer(key, layer1=layer1), 0)
            self.bridge.event(Event("ready", key))
            expected = SILENCE if layer1 == ALAW else b"\xfe" * 160
            self.assertEqual(self.line.tx[-1], (key, expected.translate(REVERSE)))

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg required")
    def test_mulaw_table(self):
        reference = subprocess.check_output(
            ["ffmpeg", "-v", "error", "-f", "alaw", "-ar", "8000", "-i", "-",
             "-f", "mulaw", "-"], input=bytes(range(256)), timeout=10)
        self.assertEqual(ALAW_TO_ULAW, reference)

    def test_speech_has_own_debug_statistics(self):
        with self.assertLogs(level="DEBUG") as logs:
            self.offer(5)
            self.bridge.event(Event("ready", 5))
            self.bridge.event(Event("data", 5, bytes(160)))
            self.bridge.event(Event("end", 5))
        out = "\n".join(logs.output)
        self.assertIn("TS=5 Caller=2221 Called=1222 Stream-URL=test:440", out)
        self.assertIn("Mode=Phone G.711 A-law TS=5 RX=160B TX=640B", out)
        self.assertNotIn("H.242", out)
        self.assertNotIn("H.221", out)


class Diagnostics(unittest.TestCase):
    def test_paired_call_and_rejection_show_route(self):
        line = Line()
        url = "https://user:PRIVATE@example.org/a.m3u8?quality=low&token=PRIVATE"
        bridge = Bridge(line, {"4001": url}, factory=FakeSource)
        with self.assertLogs(level="DEBUG") as logs:
            for key, target in ((1, "4001"), (3, "4001"), (4, "4040")):
                bridge.event(Event("offer", key, called=target, caller="91827364"))
                if key != 4:
                    bridge.event(Event("ready", key))
            bridge.event(Event("end", 3))
        out = "\n".join(logs.output)
        self.assertIn("Call=1 Additional call TS=3 paired with TS=1", out)
        self.assertIn("Cause=1, unknown destination number", out)
        self.assertIn("Call=1 Summary", out)
        for ts in (1, 3):
            self.assertIn(f"Call=1 TS={ts} Caller=91827364 Called=4001 "
                          "Stream-URL=https://***@example.org/a.m3u8?quality=low&token=***", out)
        self.assertIn("Rejected TS=4 Caller=91827364 Called=4040 Stream-URL=-", out)
        self.assertEqual(out.count("Caller="), 3)
        self.assertNotIn("PRIVATE", out)
        self.assertEqual(bridge.routes["4001"], url)

    def test_hidden_and_missing_callers(self):
        line = Line()
        bridge = Bridge(line, {"0042": "test:440"})
        with self.assertLogs(level="DEBUG") as logs:
            for key in (1, 2):
                bridge.event(Event("offer", key, called="0042", caller="009988", caller_visible=False))
            bridge.event(Event("offer", 3, called="0042"))
        out = "\n".join(logs.output)
        self.assertNotIn("009988", out)
        self.assertEqual(out.count("Caller=withheld Called=0042 Stream-URL=test:440"), 2)
        self.assertIn("Caller=- Called=0042 Stream-URL=test:440", out)
        self.assertIs(bridge.by_id[1], bridge.by_id[2])

    def test_pre_rejected_setup_is_diagnostic_only(self):
        line = Line()
        bridge = Bridge(line, {"4001": "udp://@239.1.1.1:5000"})
        with self.assertLogs(level="DEBUG") as logs:
            bridge.event(Event("rejected", 17, called="4001", caller="001234"))
        self.assertIn("Rejected TS=17 Caller=001234 Called=4001 "
                      "Stream-URL=udp://@239.1.1.1:5000", logs.output[-1])
        self.assertEqual((line.decisions, line.drops, bridge.by_id), ({}, [], {}))

    def test_source_and_url_only_in_debug(self):
        bridge = Bridge(Line(), {"4001": "https://example.org/a.m3u8"})
        with self.assertLogs(level="INFO") as logs:
            bridge.event(Event("offer", 1, called="4001", caller="98765"))
        out = "\n".join(logs.output)
        self.assertIn("Destination=4001", out)
        self.assertNotIn("98765", out)
        self.assertNotIn("example.org", out)

    def test_stream_log_redaction(self):
        readable = "udp://127.0.0.1:5004?fifo_size=4096&overrun_nonfatal=1"
        self.assertEqual(stream_for_log(readable), readable)
        self.assertEqual(stream_for_log("https://[::1]:8080/x?%74oken=PRIVATE&X-Amz-Signature=PRIVATE"),
                         "https://[::1]:8080/x?%74oken=***&X-Amz-Signature=***")
        for url in ("https://[PRIVATE", "https://example.org/\nPRIVATE", "https://example.org/#PRIVATE",
                    "https://example.org/?api_key=PRIVATE", "/home/PRIVATE/test.mp4"):
            self.assertNotIn("PRIVATE", stream_for_log(url))

    def test_periodic_statistics_are_bounded(self):
        line = Line()
        bridge = Bridge(line, {"42": "test:440"}, factory=FakeSource)
        with self.assertLogs(level="DEBUG") as logs:
            bridge.event(Event("offer", 1, called="42"))
            bridge.event(Event("ready", 1))
            call = bridge.by_id[1]
            with patch("bridge.time.monotonic", return_value=call.started + 5.2):
                for i in range(50):
                    bridge.event(Event("data", 1, bytes(160)))
            bridge.event(Event("end", 1))
        out = "\n".join(logs.output)
        self.assertIn("1B only, missing caller ID", out)
        self.assertEqual(out.count("Call=1 Status"), 1)
        self.assertIn("TS=1 RX=8000B TX=8480B", out)
        self.assertIn("Sync=False", out)
        self.assertIn("FallbackSilence=1060ms", out)
        self.assertLess(len(logs.output), 20)

    def test_bas_error_and_reacquisition_counters(self):
        ep = Endpoint(False)
        buf = bytearray(b"".join(mux(i, SILENCE, ONE, True, False, False)[0]
                                for i in range(8)))
        buf[8] ^= 1
        with self.assertLogs(level="DEBUG") as logs:
            ep.ingest(1, buf)
            ep.ingest(1, bytes(3 * 160))
            ep.ingest(1, buf)
        self.assertEqual((ep.first.bas_fixed, ep.first.losses, ep.first.faw_bad), (2, 1, 3))
        self.assertIn("Frame alignment lost", "\n".join(logs.output))

    def test_ffmpeg_diagnostics_are_allowlisted(self):
        prefix = b"https://user:PRIVATE@video.example/test.m3u8?secret=PRIVATE\n"
        self.assertEqual(ffmpeg_reason(prefix + b"HTTP error 403 Forbidden"), "HTTP 403")
        self.assertEqual(ffmpeg_reason(prefix + b"Connection refused"), "connection refused")
        self.assertNotIn("PRIVATE", ffmpeg_reason(prefix))

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg required")
    def test_debug_cli_ini_and_override(self):
        script = Path(__file__).resolve().parents[1] / "gateway.py"
        with tempfile.TemporaryDirectory() as tmp:
            ini = Path(tmp) / "gateway.ini"
            for config, options, enabled in (
                    ("", ["check"], False), ("", ["--debug", "check"], True),
                    ("", ["check", "-v"], True), ("debug = true", ["check"], True),
                    ("debug = true", ["check", "--log-level", "info"], False)):
                with self.subTest(config=config, options=options):
                    ini.write_text(f"[line]\n{config}\n[streams]\n0042 = https://host/PRIVATE\n")
                    run = subprocess.run([sys.executable, str(script), "-c", str(ini), *options],
                                         capture_output=True, text=True, check=True, timeout=10)
                    self.assertEqual("DEBUG gateway" in run.stderr, enabled)
                    self.assertIn("FFmpeg OK", run.stdout)
                    self.assertNotIn("PRIVATE", run.stdout + run.stderr)

    def test_malformed_ini_does_not_echo_secret(self):
        script = Path(__file__).resolve().parents[1] / "gateway.py"
        with tempfile.TemporaryDirectory() as tmp:
            ini = Path(tmp) / "gateway.ini"
            ini.write_text("[line]\n[streams]\ninvalid PRIVATE\n")
            run = subprocess.run([sys.executable, str(script), "-c", str(ini), "check", "--debug"],
                                 capture_output=True, text=True, timeout=10)
            self.assertNotEqual(run.returncode, 0)
            self.assertIn("INI error", run.stderr)
            self.assertNotIn("PRIVATE", run.stderr)


class AliceClearing(unittest.TestCase):
    def setUp(self):
        self.line = Line()
        self.causes = []
        self.line.drop = lambda key, cause: self.causes.append((key, cause))
        self.bridge = Bridge(self.line, {"1222": "test:440"}, factory=FakeSource)
        for key in (31, 1):
            self.bridge.event(Event("offer", key, called="1222", caller="123"))
            self.bridge.event(Event("ready", key))
        self.ep = self.bridge.by_id[31].endpoint
        self.tick = 0

    def feed(self, codes):
        for code in codes:
            a, b = mux(self.tick, SILENCE, code, True, True, True)
            self.bridge.event(Event("data", 1, b))
            self.bridge.event(Event("data", 31, a))
            self.tick += 1

    def establish(self):
        self.feed([MARK, 0xc3, 0x85, 0x91, 0xb5, 0xb6, 0xc2, MARK, ONE] + [AUDIO]*24)
        self.assertTrue(self.ep.two and self.ep.video)

    def test_remote_hangup_first(self):
        self.establish()
        self.feed([MARK, 0x90, 0xc2, MARK, ONE] + [AUDIO]*30)
        self.assertIsNotNone(self.ep.exchange.clear_since)
        self.assertEqual(self.causes, [])
        self.bridge.event(Event("end", 31))
        self.assertEqual(self.causes, [(1, 16)])
        self.assertFalse(self.bridge.calls())

    def test_repeated_fragments_do_not_extend_timeout(self):
        self.establish()
        self.feed([MARK, 0x90, 0xc2, 0x90, 0xc2, MARK, ONE])
        start = self.ep.exchange.clear_since
        with patch("bridge.time.monotonic", return_value=start + 1):
            self.feed([MARK, 0x90, 0xc2, 0xc2, MARK, ONE])
            self.bridge.expire()
        self.assertFalse(self.causes)
        with patch("bridge.time.monotonic", return_value=start + 2):
            self.bridge.expire()
        self.assertEqual(self.causes, [(31, 16), (1, 16)])

    def test_valid_renegotiation_cancels_clearing(self):
        self.establish()
        self.feed([MARK, 0x90, 0xc2, MARK, ONE])
        self.establish()
        self.assertIsNone(self.ep.exchange.clear_since)
        self.assertFalse(self.causes)

    def test_incomplete_initial_offer_still_rejected(self):
        self.feed([MARK, 0x90, 0xc2, MARK, ONE] + [AUDIO]*24)
        self.assertEqual(self.causes, [(31, 88), (1, 88)])

    def test_buffer_failure_is_temporary(self):
        self.establish()
        with patch.object(self.line, "send", side_effect=BufferError("test")):
            self.feed([AUDIO])
        self.assertEqual(self.causes, [(31, 41), (1, 41)])
