import unittest
from unittest.mock import patch

from bridge import Timing
from h221 import Receiver, mux, skew_ms
from h242 import Endpoint, ONE
from media import SILENCE


def stream(start, end):
    return b"".join(mux(i, SILENCE, ONE, True, False, False)[0]
                    for i in range(start, end))


class SyncDiagnostics(unittest.TestCase):
    def test_octet_slip_and_recovery(self):
        for delta in (-1, 1):
            with self.subTest(delta=delta):
                ep = Endpoint(False)
                rx = ep.first
                ep.ingest(1, stream(0, 8))
                data = stream(8, 40)
                data = data[1:] if delta < 0 else b"\xff" + data
                with self.assertLogs(level="DEBUG") as logs:
                    with patch("h221.time.monotonic", return_value=100):
                        ep.ingest(1, data[:480])
                    self.assertEqual((rx.last_loss.reason, rx.last_loss.phase), ("FAW", 2))
                    self.assertEqual(rx.last_loss.channel, 1)
                    with patch("h221.time.monotonic", return_value=100.25):
                        ep.ingest(1, data[480:])
                    self.assertTrue(rx.aligned)
                    self.assertEqual(rx.recovery_ms, 250)
                    with patch("h221.time.monotonic", return_value=105.12):
                        ep.ingest(1, bytes(640))
                self.assertEqual(rx.losses, 2)
                self.assertAlmostEqual(rx.last_loss.interval, 5.12)
                output = "\n".join(logs.output)
                for field in ("Reason=FAW", "Reacquisition=250.0ms", "Interval=5.120000s"):
                    self.assertIn(field, output)

    def test_missing_smf(self):
        ep = Endpoint(False)
        ep.ingest(1, stream(0, 8))
        with self.assertLogs(level="DEBUG") as logs:
            ep.ingest(1, stream(9, 33))
        rx = ep.first
        self.assertEqual((rx.faw_bad, rx.mfa_bad, rx.losses), (0, 3, 1))
        self.assertEqual(rx.last_loss.phase, 7)
        self.assertIn("Reason=MFA", logs.output[-1])

    def test_missing_multiframe_and_wrap(self):
        rx = Receiver()
        rx.feed(stream(0, 136))
        self.assertEqual((rx.seq_jumps, rx.seq), (0, 0))
        rx.feed(stream(144, 152))
        self.assertEqual((rx.seq_jumps, rx.last_jump), (1, (15, 14)))
        self.assertTrue(rx.aligned)
        self.assertEqual(rx.losses, 0)

    def test_skew_at_wrap(self):
        first, second = Receiver(), Receiver()
        self.assertIsNone(skew_ms(first, second))
        for tick in range(129):
            a, b = mux(tick, SILENCE, ONE, True, True, True)
            first.feed(a)
            if tick < 127:
                second.feed(b)
        self.assertEqual(skew_ms(first, second), 40)
        self.assertEqual(skew_ms(second, first), -40)

    def test_peer_changes_without_local_loss(self):
        ep = Endpoint(False)
        ep.ingest(1, stream(0, 8))
        with self.assertLogs(level="DEBUG") as logs:
            ep.ingest(1, mux(8, SILENCE, ONE, False, False, False)[0])
            ep.ingest(1, stream(9, 10))
        self.assertEqual((ep.first.peer_changes, ep.first.losses), (2, 0))
        self.assertIn("PeerSync=False", logs.output[0])
        self.assertIn("PeerSync=True", logs.output[1])

    def test_arrival_gap(self):
        timing = Timing()
        for now in (10, 10.02, 10.1, 10.12):
            timing.arrive(now)
        self.assertAlmostEqual(timing.max_gap, 80)
        self.assertAlmostEqual(timing.gap, 20)

    def test_two_minutes_dual_channel(self):
        first, second = Receiver(), Receiver()
        for tick in range(6000):
            a, b = mux(tick, SILENCE, ONE, True, True, True)
            first.feed(a)
            second.feed(b)
        for rx in (first, second):
            self.assertEqual(rx.frames, 6000)
            self.assertEqual((rx.losses, rx.seq_jumps, rx.mfa_bad, rx.faw_bad), (0, 0, 0, 0))
        self.assertEqual(skew_ms(first, second), 0)
