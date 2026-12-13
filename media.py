"""One FFmpeg reader per active number. No user-controlled command lines."""
import logging
import os
import re
import selectors
import subprocess
import threading
import time

SILENCE = b"\xd5" * 160
# FFmpeg pcm_alaw -> pcm_mulaw for bytes(range(128)). The other half has
# the opposite sign. Only used when Q.931 explicitly requests G.711 µ-law.
_NEG_ULAW = bytes.fromhex(
    "292a27282d2e2b2c2122202025262324393a37383d3e3b3c31322f3035363334"
    "0a0b08090e0f0c0d02030001060704051a1b18191e1f1c1d1213101116171415"
    "62636061666764655d5d5c5c5f5f5e5e747670727c7e787a6a6b68696e6f6c6d"
    "484946474c4d4a4b40413f3f44454243565754555a5b58594f4f4e4e52535051")
ALAW_TO_ULAW = _NEG_ULAW + bytes(x ^ 0x80 for x in _NEG_ULAW)
# Display aspect 4:3 (QCIF sample aspect 12:11), preserve letter/pillar boxes.
FILTER = ("fps=5,scale=w='min(176,trunc(144*dar*11/24)*2)':"
          "h='min(144,trunc(176*12/dar/22)*2)':flags=area,"
          "pad=176:144:(ow-iw)/2:(oh-ih)/2,setsar=12/11,format=yuv420p,gblur=sigma=0.6")


def ffmpeg_reason(tail):
    """Only report known diagnostics. Raw lines can contain private stream URLs."""
    data = tail.lower()
    status = re.search(rb"(?:http error|server returned) ([45][0-9]{2})\b", data)
    if status:
        return "HTTP " + status[1].decode("ascii")
    for marker, reason in (
        (b"no such file or directory", "file or path missing"),
        (b"permission denied", "permission denied"),
        (b"failed to resolve hostname", "DNS resolution failed"),
        (b"connection refused", "connection refused"),
        (b"timed out", "timeout"),
        (b"network is unreachable", "network unreachable"),
        (b"matches no streams", "required video or audio track missing"),
        (b"invalid data found", "invalid media data"),
        (b"error while decoding", "decoding error"),
        (b"error while opening encoder", "encoder failed to start"),
        (b"error initializing filters", "filter failed to start"),
    ):
        if marker in data:
            return reason
    return "unknown FFmpeg message" if data else "no FFmpeg error message"


def command(source, audio_fd):
    if source.startswith("test:"):
        hz = int(source[5:])
        inputs = ["-f", "lavfi", "-i",
                  f"testsrc2=s=320x240:r=10[out0];sine=f={hz}:r=8000[out1]"]
    else:
        inputs = ["-i", source]
    return [
        "ffmpeg", "-nostdin", "-loglevel", "error", "-filter_threads", "1",
        "-threads", "2", "-re", *inputs,
        "-map", "0:v:0", "-an", "-vf", FILTER, "-c:v", "h261",
        "-g", "1", "-q:v", "12", "-threads", "1", "-flush_packets", "1",
        "-f", "h261", "pipe:1",
        "-map", "0:a:0", "-vn", "-ar", "8000", "-ac", "1", "-c:a", "pcm_alaw",
        "-flush_packets", "1", "-f", "alaw", f"pipe:{audio_fd}"]


class Pictures:
    """FFmpeg's raw H.261 muxer emits byte-aligned 20-bit start codes."""
    def __init__(self):
        self.buf = bytearray()

    def feed(self, data):
        self.buf.extend(data)
        pos = 2
        while True:
            i = self.buf.find(b"\0\1", pos)
            if i < 0 or i + 2 >= len(self.buf):
                break
            if self.buf[i+2] & 0xf0:
                pos = i + 2  # Group-of-blocks start, not picture start.
                continue
            if (4 <= i <= 8000 and self.buf[:2] == b"\0\1" and
                    self.buf[2] < 16 and not self.buf[3] & 8):
                yield bytes(self.buf[:i])
            del self.buf[:i]
            pos = 2
        if len(self.buf) > 16000:
            del self.buf[:-2]


class Source:
    def __init__(self, number, url):
        self.number, self.url = number, url
        self.lock = threading.Lock()
        self.audio = bytearray()
        self.end = 0
        self.picture = None
        self.stop = threading.Event()
        self.worker = threading.Thread(target=self.run, name=f"stream-{number}", daemon=True)
        self.worker.start()

    def read(self, pos):
        with self.lock:
            # One independent audio cursor per caller. Start ~320 ms behind
            # the producer to cover pipe bursts and part of the video delay.
            if pos is None or pos < self.end - len(self.audio) or self.end - pos > 6400:
                pos = self.end - 2560 if len(self.audio) >= 2560 else None
            if pos is None or self.end - pos < 160:
                return SILENCE, self.picture, pos
            start = len(self.audio) - (self.end - pos)
            return bytes(self.audio[start:start+160]), self.picture, pos + 160

    def close(self):
        self.stop.set()

    def run(self):
        while not self.stop.is_set():
            try:
                self.pump()
            except (OSError, ValueError, subprocess.SubprocessError) as err:
                logging.error("FFmpeg %s: %s", self.number, type(err).__name__)
            with self.lock:
                self.picture = None
                self.audio.clear()
            if not self.stop.is_set():
                logging.warning("Source %s interrupted, restarting in 2 s", self.number)
            self.stop.wait(2)

    def pump(self):
        debug = logging.getLogger().isEnabledFor(logging.DEBUG)
        tail = bytearray()
        started = time.monotonic()
        samples = frames = 0
        reason = "Stop"
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb", buffering=0) as audio:
            with os.fdopen(write_fd, "wb", buffering=0):
                p = subprocess.Popen(command(self.url, write_fd), pass_fds=(write_fd,),
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE if debug else subprocess.DEVNULL,
                                     stdin=subprocess.DEVNULL, bufsize=0)
            try:
                logging.debug("Destination=%s FFmpeg PID=%d started, H.261 QCIF + G.711 A-law",
                              self.number, p.pid)
                with selectors.DefaultSelector() as sel:
                    sel.register(audio, selectors.EVENT_READ)
                    sel.register(p.stdout, selectors.EVENT_READ)
                    if p.stderr:
                        sel.register(p.stderr, selectors.EVENT_READ)
                    parser = Pictures()
                    last_audio = last_video = time.monotonic()
                    next_report = started + 5.0
                    while not self.stop.is_set():
                        for key, _ in sel.select(0.1):
                            data = os.read(key.fd, 65536)
                            if key.fileobj is p.stderr:
                                if not data:
                                    sel.unregister(p.stderr)
                                else:
                                    tail.extend(data)
                                    del tail[:-8192]
                                continue
                            if not data:
                                reason = "EOF Audio" if key.fileobj is audio else "EOF Video"
                                return
                            if key.fileobj is audio:
                                with self.lock:
                                    self.audio.extend(data)
                                    self.end += len(data)
                                    del self.audio[:-8000]
                                last_audio = time.monotonic()
                                if not samples:
                                    logging.debug("Destination=%s first audio after %.0fms", self.number,
                                                  (last_audio - started) * 1000)
                                samples += len(data)
                            else:
                                for pic in parser.feed(data):
                                    with self.lock:
                                        self.picture = pic
                                    last_video = time.monotonic()
                                    if not frames:
                                        logging.debug("Destination=%s first H.261 picture after %.0fms (%d bytes)",
                                                      self.number, (last_video - started) * 1000, len(pic))
                                    frames += 1
                        now = time.monotonic()
                        if debug and now >= next_report:
                            logging.debug("Destination=%s FFmpeg PID=%d Audio=%dB Pictures=%d "
                                          "Age Audio=%.0fms Video=%.0fms",
                                          self.number, p.pid, samples, frames,
                                          (now - last_audio)*1000, (now - last_video)*1000)
                            next_report = now + 5.0
                        if now - min(last_audio, last_video) > 20:
                            reason = "Timeout " + ("Audio" if last_audio < last_video else "Video")
                            return
            finally:
                p.stdout.close()
                if debug and reason.startswith("EOF"):
                    try:
                        p.wait(timeout=0.15)
                    except subprocess.TimeoutExpired:
                        pass
                if p.poll() is None:
                    p.terminate()
                    try:
                        p.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        p.kill()
                        p.wait()
                if p.stderr:
                    with p.stderr:
                        tail.extend(p.stderr.read(65536))
                    if self.stop.is_set():
                        logging.debug("Destination=%s FFmpeg PID=%d stopped as requested, Audio=%dB Pictures=%d",
                                      self.number, p.pid, samples, frames)
                    else:
                        logging.debug("Destination=%s FFmpeg PID=%d ended, Reason=%s Code=%d "
                                      "Audio=%dB Pictures=%d Diagnostic=%s", self.number, p.pid,
                                      reason, p.returncode, samples, frames, ffmpeg_reason(tail[-8192:]))
