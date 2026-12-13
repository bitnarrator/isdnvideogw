"""osmo-e1d v1 control socket + libpri, one channelized line."""
import ctypes as C
import logging
import os
from pathlib import Path
import socket
import struct
import time
from bridge import Event

SOCKET = "/tmp/osmo-e1d.ctl"
MAGIC = 0x01e1
LINE_QUERY, TS_OPEN, RAW, HDLC = 1, 4, 0x10, 0x11
Trace = C.CFUNCTYPE(None, C.c_char_p, C.c_int, C.c_int)


class Timeslots:
    def __init__(self, intf, line, path=SOCKET):
        if not (0 <= intf < 255 and 0 <= line < 255):
            raise ValueError("Interface and line must be between 0 and 254")
        self.intf, self.line, self.path = intf, line, path

    def request(self, cmd, ts=255, payload=b""):
        # osmo-e1d proto.h: packed native-endian, SCM_RIGHTS. One short
        # connection per request so asynchronous events cannot accumulate.
        operation = "LINE_QUERY" if cmd == LINE_QUERY else f"TS_OPEN TS={ts}"
        logging.debug("osmo-e1d %s E1=%d/%d Socket=%s", operation, self.intf, self.line, self.path)
        hdr = struct.pack("=HHBBBB", MAGIC, 8+len(payload), cmd, self.intf, self.line, ts)
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as ctl:
            ctl.settimeout(0.5)
            try:
                ctl.connect(self.path)
            except OSError as err:
                raise OSError(f"{self.path}: {err.strerror}. Check the service and socket permissions.") from err
            ctl.sendall(hdr + payload)
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                data, fds, flags, _ = socket.recv_fds(ctl, 4096, 1)
                try:
                    if len(data) < 8 or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
                        raise OSError("Incomplete response from osmo-e1d")
                    magic, size, kind = struct.unpack_from("=HHB", data)
                    if magic != MAGIC or len(data) != size:
                        raise OSError("Unexpected osmo-e1d protocol version")
                    if kind & 0xc0 == 0x40:
                        continue
                    if kind != (cmd | 0x80):
                        raise OSError(f"osmo-e1d {operation} error code {kind:#04x}")
                    if cmd == LINE_QUERY:
                        return data[8:]
                    if len(data) != 14 or data[8:10] != bytes([ts, payload[0]]) or len(fds) != 1:
                        raise OSError(f"TS {ts} unavailable or already in use")
                    os.set_inheritable(fds[0], False)
                    os.set_blocking(fds[0], False)
                    return fds.pop()
                finally:
                    for fd in fds:
                        os.close(fd)
            raise TimeoutError("osmo-e1d did not respond")

    def check(self):
        info = self.request(LINE_QUERY)
        if len(info) != 3 or info[:2] != bytes([self.line, 0x20]):
            raise OSError(f"Interface {self.intf}, line {self.line} missing or not channelized")
        logging.debug("osmo-e1d E1=%d/%d channelized", self.intf, self.line)

    def open(self, ts):
        if not 1 <= ts <= 31:
            raise ValueError("Invalid timeslot")
        mode, size = (HDLC, 264) if ts == 16 else (RAW, 160)
        # flags = 0. Never forcibly seize a busy timeslot.
        fd = self.request(TS_OPEN, ts, struct.pack("=BBH", mode, 0, size))
        logging.debug("TS=%d opened, %s Block=%d bytes", ts, "HDLC-FCS" if ts == 16 else "RAW", size)
        return fd


class RawEvent(C.Structure):
    _fields_ = [("kind", C.c_int), ("key", C.c_int), ("size", C.c_int),
                ("called", C.c_char*256), ("caller", C.c_char*256), ("data", C.c_ubyte*160)]


def check(rc):
    if rc < 0:
        raise OSError(-rc, os.strerror(-rc))


def digits(value):
    return value.decode("ascii") if value.isdigit() else ""


class E1:
    capacity = 30

    def __init__(self, slots, library=None):
        slots.check()
        self.slots = slots
        self.lib = C.CDLL(str(library or Path(__file__).with_name("e1.so").resolve()))
        if not hasattr(self.lib, "e1_open_v2"):
            raise OSError("Outdated E1 adapter. Run make -B and reinstall e1.so.")
        self.lib.e1_open_v2.argtypes = [C.c_int]
        self.lib.e1_decide.argtypes = [C.c_int]*3
        self.lib.e1_poll.argtypes = [C.POINTER(RawEvent)]
        self.lib.e1_drop.argtypes = [C.c_int]*2
        self.lib.e1_drop.restype = self.lib.e1_close.restype = None
        self.lib.e1_send.argtypes = [C.c_int, C.c_char_p]
        self.failed = None
        self.link_status = "waiting for Q.921"
        check(self.lib.e1_open_v2(slots.open(16)))
        if logging.getLogger().isEnabledFor(logging.DEBUG):
            if hasattr(self.lib, "e1_set_trace"):
                self.lib.e1_set_trace.argtypes = [Trace]
                self.lib.e1_set_trace.restype = None
                self._trace = Trace(self.trace)  # Keep the C callback alive.
                self.lib.e1_set_trace(self._trace)
            else:
                logging.warning("Rebuild e1.so with make for Q.931 diagnostics")

    def trace(self, message, ts, value):
        extra = ""
        if message == b"RX SETUP":
            extra = f" Bearer=0x{value:02x}"
        elif value:
            extra = f" Cause={value}"
        logging.debug("Q.931 E1=%d/%d %s TS=%d%s", self.slots.intf, self.slots.line,
                      message.decode("utf-8", "replace"), ts, extra)

    def decide(self, key, cause):
        fd = -1
        if not cause:
            try:
                fd = self.slots.open(key)
            except OSError as err:
                logging.error("No B channel: %s", err)
                self.failed = Event("end", key)
                cause = 44
        rc = self.lib.e1_decide(key, cause, fd)
        if rc < 0:
            logging.warning("Failed to answer call on TS %d: %s", key, os.strerror(-rc))
            self.failed = Event("end", key)

    def prime(self, key):
        # The second leg needs its own 60 ms reserve before the next
        # primary RX tick. Fill with idle octets before the first FAS.
        logging.debug("TS=%d Additional channel, 60 ms initial buffer", key)
        for _ in range(3):
            self.send(key, b"\xff"*160)

    def send(self, key, data):
        if len(data) != 160:
            raise ValueError("B channel requires 160 bytes")
        rc = self.lib.e1_send(key, data)
        if rc < 0:
            raise BufferError(f"TS {key}: {os.strerror(-rc)}")

    def drop(self, key, cause):
        self.lib.e1_drop(key, cause)

    def poll(self):
        if self.failed:
            result, self.failed = self.failed, None
            return result
        r = RawEvent()
        rc = self.lib.e1_poll(C.byref(r))
        check(rc)
        if rc:
            kind = ("", "offer", "ready", "data", "end", "reset", "link", "rejected")[r.kind]
            if kind in ("offer", "rejected"):
                if r.size != 3:
                    raise OSError("Invalid SETUP data from e1.so")
                return Event(kind, r.key, called=digits(r.called), caller=digits(r.caller),
                             caller_visible=r.data[0] == 0, bearer=r.data[1], layer1=r.data[2])
            if kind in ("link", "reset"):
                if kind == "link":
                    self.link_status = "link"
                elif r.key != -1:
                    self.link_status = "waiting for Q.921"
                logging.info("D-channel: %s", kind)
            return Event(kind, r.key, bytes(r.data[:r.size]))

    def close(self):
        self.lib.e1_close()
        logging.debug("E1 %d/%d closed", self.slots.intf, self.slots.line)
