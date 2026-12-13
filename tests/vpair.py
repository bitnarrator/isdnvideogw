"""Integration with an isolated, virtual osmo-e1d, never a live PRI line."""
import argparse
import array
import logging
import os
from pathlib import Path
import subprocess
import tempfile
import time

from bridge import Bridge
from demo import readback
from h221 import LSB, service
from h242 import Endpoint, MARK
from media import SILENCE
from osmo import E1, Timeslots, SOCKET, check

TEST = Path(__file__).parent.resolve()


def align(first, second):
    # Recover the two independent octet offsets from the OS socket captures.
    def signature(tick, channel, code):
        bits = service(tick, channel, False, code)
        return bits[:16] + bytes(64) + bits[16:]

    f1 = first.translate(LSB)
    f2 = second.translate(LSB)
    start = f1.find(signature(0, 1, MARK)[:16])
    if start < 0:
        raise RuntimeError("Missing initial FAS/BAS")
    a = first[start:]
    # Find *the first* valid additional-channel SMF and resolve its
    # position in the descending multiframe counter cycle.
    offsets = []
    for tick in range(128):
        sig = signature(tick, 2, 0x32)
        pos = f2.find(sig[:16])
        while pos >= 0:
            if all(f2[pos+j*160:pos+j*160+16] == signature(tick+j, 2, 0x32)[:16]
                   and f2[pos+j*160+80:pos+j*160+82] == signature(tick+j, 2, 0x32)[80:82]
                   for j in range(16)):
                offsets.append((pos, tick))
                break
            pos = f2.find(sig[:16], pos+1)
    if not offsets:
        raise RuntimeError("No valid multiframe on additional channel")
    pos, tick = min(offsets)
    # Choose the matching 2.56 s cycle using both capture end points.
    while len(a) - (len(second)-pos) - tick*160 > 64*160:
        tick += 128
    b = b"\xff"*(tick*160) + second[pos:]
    return [(a[i:i+160], b[i:i+160]) for i in range(0, min(len(a),len(b))-159, 160)]


def check_tone(alaw):
    raw = subprocess.check_output(["ffmpeg", "-v", "error", "-f", "alaw", "-ar", "8000",
                                   "-i", "-", "-f", "s16le", "-"], input=alaw)
    samples = array.array("h", raw)[-16000:]
    assert len(samples) == 16000
    freq = sum(a <= 0 < b for a, b in zip(samples, samples[1:])) / 2
    assert 432 <= freq <= 448, freq
    return freq


def exercise(directory, mixed=False):
    gw = E1(Timeslots(0, 0))
    net = E1(Timeslots(1, 0), TEST / "network.so")
    bridge = Bridge(gw, {"4001": "test:440"})
    peer = Endpoint(True, label="VPair network")
    captured = {1: bytearray(), 17: bytearray(), 5: bytearray()}
    linked, ready, dialed = set(), set(), set()
    sent = 0
    start = time.monotonic()
    stopping = False
    phone_done = False
    phone_source = None

    def send():
        a, b = peer.send(SILENCE, None, 17 in ready)
        net.send(1, a)
        if b is not None:
            net.send(17, b)

    try:
        while time.monotonic() - start < (21 if mixed else 15):
            for driver in (gw, net):
                e = driver.poll()
                if not e:
                    continue
                if e.kind == "link":
                    linked.add(driver)
                elif driver is gw:
                    if e.kind == "offer":
                        assert e.called == "4001" and e.caller == "1234"
                        assert e.bearer == (0x00 if e.key == 5 else 0x08)
                        if e.key == 5:
                            assert e.layer1 == 0x23
                    bridge.event(e)
                    if e.kind == "ready" and e.key == 5:
                        assert bridge.by_id[5].endpoint is None
                        phone_source = bridge.sources["4001"]
                elif e.kind == "ready":
                    ready.add(e.key)
                    if e.key == 1:
                        for _ in range(3):
                            send()
                    elif e.key == 5:
                        for _ in range(3):
                            net.send(5, SILENCE)
                    else:
                        net.prime(e.key)
                elif e.kind == "data":
                    captured[e.key].extend(e.data)
                    if e.key == 5:
                        if 5 in ready and not phone_done:
                            net.send(5, SILENCE)
                        continue
                    if stopping or e.key not in ready:
                        continue
                    if e.key == 17:
                        peer.ingest(2, e.data)
                    else:
                        peer.ingest(1, e.data)
                        sent += len(e.data)
                        while sent >= 160:
                            send()
                            sent -= 160
                elif e.kind == "end" and not (phone_done if e.key == 5 else stopping):
                    raise RuntimeError("Test call ended early")
            bridge.expire()
            if len(linked) == 2 and time.monotonic()-start > 0.3:
                if mixed and 5 not in dialed:
                    check(net.lib.dial_phone(5, net.slots.open(5), b"4001"))
                    dialed.add(5)
                if 1 not in dialed and (not mixed or len(captured[5]) >= 8000):
                    check(net.lib.dial(1, net.slots.open(1), b"4001"))
                    dialed.add(1)
            if peer.exchange.peer_two and peer.tick > 50 and 17 not in dialed:
                check(net.lib.dial(17, net.slots.open(17), b"4001"))
                dialed.add(17)
            if not stopping and peer.two and peer.tick >= 300:
                if not bridge.by_id[1].endpoint.two:
                    raise RuntimeError("Gateway still in 1B mode")
                if mixed:
                    assert len(bridge.calls()) == 2 and bridge.sources["4001"] is phone_source
                net.drop(1, 16)
                stopping = True
            if mixed and stopping and not phone_done:
                assert 5 in bridge.by_id and bridge.sources["4001"] is phone_source
                if len(captured[5]) >= 13 * 8000:
                    assert list(bridge.by_id) == [5]
                    net.drop(5, 16)
                    phone_done = True
            if stopping and (not mixed or phone_done) and not bridge.calls():
                assert not bridge.sources
                break
        else:
            raise TimeoutError(f"VPair: Link={len(linked)}, Ready={ready}, SMF={peer.tick}")
    finally:
        bridge.close()
        gw.close()
        net.close()
    stats = readback(align(captured[1], captured[17]), directory)
    assert stats['dual_ticks'] > 120 and stats['pictures'] >= 5, stats
    subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-f", "h261", "-i",
                    str(directory / "video.h261"), "-f", "null", "-"], check=True)
    freq = check_tone((directory / "audio.alaw").read_bytes())
    print("VPair OK, TS 1 + 17, tone", freq, "Hz,", stats)
    if mixed:
        during = check_tone(captured[5][3*8000:5*8000])
        after = check_tone(captured[5][-2*8000:])
        print(f"Phone TS 5 OK, {len(captured[5])/8000:.2f} s, with video {during} Hz, afterwards {after} Hz")


def main(mixed=False):
    if os.path.lexists(SOCKET):
        raise SystemExit(f"{SOCKET} already exists. Run this test on a separate system.")
    for dev in Path("/sys/bus/usb/devices").glob("*/idVendor"):
        if (dev.read_text().strip() == "1d50" and
                dev.with_name("idProduct").read_text().strip() in {"6145", "6151"}):
            raise SystemExit("Physical Osmocom device detected. Run this test on a separate system.")
    with tempfile.TemporaryDirectory() as tmp:
        log = Path(tmp) / "daemon.log"
        with log.open("wb") as stream:
            proc = subprocess.Popen(["osmo-e1d", "-c", str(TEST / "vpair.cfg")],
                                    stderr=stream, stdout=stream, cwd=tmp)
            inode = None
            try:
                for _ in range(50):
                    if proc.poll() is not None:
                        raise RuntimeError(log.read_text(errors="replace")[-1500:])
                    if os.path.exists(SOCKET):
                        inode = os.lstat(SOCKET).st_ino
                        break
                    time.sleep(.05)
                exercise(Path(tmp), mixed)
            finally:
                proc.terminate()
                proc.wait(timeout=4)
                if inode and os.path.lexists(SOCKET) and os.lstat(SOCKET).st_ino == inode:
                    os.unlink(SOCKET)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--debug", "-v", action="store_true")
    parser.add_argument("--mixed", action="store_true", help="Add a voice call on timeslot 5")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s %(levelname)s %(module)s | %(message)s")
    main(args.mixed)
