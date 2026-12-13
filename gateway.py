#!/usr/bin/env python3
"""isdnvideogw – ISDN telephony and H.320 over icE1usb and osmo-e1d."""
import argparse
import configparser
import logging
import shutil
import signal
import subprocess
import sys
import time

from bridge import Bridge, load_config
from demo import demo
from osmo import E1, Timeslots


def verify():
    if not shutil.which("ffmpeg"):
        raise OSError("FFmpeg is not installed")
    encoders = subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"], text=True)
    for name in ("h261", "pcm_alaw"):
        if not any(row.split()[1:2] == [name] for row in encoders.splitlines()):
            raise OSError(f"Missing FFmpeg encoder: {name}")
    logging.debug("FFmpeg ready, h261 and pcm_alaw encoders available")


def serve(slots, routes, channels, reverse, limit):
    running = True

    def stop(signum, frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    line = E1(slots)
    bridge = Bridge(line, routes, channels, reverse, limit=limit)
    try:
        logging.info("TE, DSS1, E1 %d/%d. Waiting for D channel.", slots.intf, slots.line)
        next_expiry = time.monotonic()
        next_status = next_expiry + 15
        while running:
            event = line.poll()
            if event:
                bridge.event(event)
            now = time.monotonic()
            if now >= next_expiry:
                bridge.expire()
                next_expiry = now + 0.25
                if now >= next_status:
                    next_status = now + 15
                    if logging.getLogger().isEnabledFor(logging.DEBUG):
                        logging.debug("E1 %d/%d D-channel=%s Calls=%d BChannels=%d Sources=%d",
                                      slots.intf, slots.line, line.link_status,
                                      len(bridge.calls()), len(bridge.by_id), len(bridge.sources))
    finally:
        bridge.close()
        line.close()


def log_options(parser):
    # SUPPRESS keeps global options intact when the subparser has no override.
    level = parser.add_mutually_exclusive_group()
    level.add_argument("-v", "--debug", action="store_const", const="DEBUG",
                       dest="log_level", default=argparse.SUPPRESS,
                       help="Write detailed diagnostics to stderr")
    level.add_argument("--log-level", type=str.upper, default=argparse.SUPPRESS,
                       choices=("DEBUG", "INFO", "WARNING", "ERROR"),
                       help="Log level, overrides debug in [line]")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-c", "--config", default="gateway.ini")
    sub = parser.add_subparsers(dest="action", required=True)
    check = sub.add_parser("check", help="Check configuration and FFmpeg")
    check.add_argument("--line", action="store_true", help="Query osmo-e1d without reserving timeslots")
    d = sub.add_parser("demo", help="Simulate a local call and read back the B channels")
    d.add_argument("number")
    mode = d.add_mutually_exclusive_group()
    mode.add_argument("--channels", type=int, choices=(1, 2), help="H.320 with one or two B channels")
    mode.add_argument("--phone", action="store_true", help="Simulate a G.711 A-law voice call")
    d.add_argument("--seconds", type=int, default=12)
    d.add_argument("--out", default="demo-output")
    server = sub.add_parser("serve", help="Open timeslot 16 and accept calls")
    for p in (parser, check, d, server):
        log_options(p)
    args = parser.parse_args()
    cfg, routes = load_config(args.config)
    level = getattr(args, "log_level", None) or ("DEBUG" if cfg.getboolean("debug", False) else "INFO")
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(module)s | %(message)s"
                        if level == "DEBUG" else "%(asctime)s %(message)s")
    slots = Timeslots(cfg.getint("interface", 0), cfg.getint("port", 0))
    channels = cfg.getint("channels", 2)
    reverse = cfg.getboolean("reverse_bits", False)
    limit = cfg.getint("max_calls", 30)
    if channels not in (1, 2) or not 1 <= limit <= 30:
        raise ValueError("channels must be 1 or 2 and max_calls must be between 1 and 30")
    logging.debug("isdnvideogw Action=%s E1=%d/%d Channels=%d max_calls=%d reverse_bits=%s Destinations=%s",
                  args.action, slots.intf, slots.line, channels, limit, reverse, ",".join(routes))
    verify()
    if args.action == "check":
        print(f"FFmpeg OK. Destinations {', '.join(routes)}. Voice 1B, H.320 up to {channels}B.")
        if args.line:
            slots.check()
            print(f"osmo-e1d OK. Interface {slots.intf}, line {slots.line} channelized.")
    elif args.action == "demo":
        if not 2 <= args.seconds <= 300:
            raise ValueError("Demo duration must be between 2 and 300 seconds")
        demo(args.number, routes, args.channels or channels, args.seconds, args.out, phone=args.phone)
    else:
        serve(slots, routes, channels, reverse, limit)


if __name__ == "__main__":
    try:
        main()
    except configparser.Error as err:
        # ParsingError may echo an entire line with credentials.
        sys.exit(f"isdnvideogw: INI error {type(err).__name__}, line {getattr(err, 'lineno', '?')}")
    except (OSError, KeyError, ValueError, RuntimeError,
            subprocess.CalledProcessError) as err:
        sys.exit(f"isdnvideogw: {err}")
