#!/usr/bin/env python3
"""Summarise a debug capture of the Comelit ViP integration, day by day.

    python3 tools/capture_summary.py /config/comelit_vip/capture [--addresses]

Reads ``YYYY-MM-DD/HH.jsonl.gz`` under the folder. Prints counts and
patterns only: frames by channel and opcode, frames of a kind the
integration does not know, frames not addressed to us, link events, what the
integration reported, and the calls. Addresses of other flats are left out
unless ``--addresses`` is given. Needs nothing but Python.
"""

from __future__ import annotations

import argparse
import gzip
import json
import re
from collections import Counter
from pathlib import Path

KNOWN_MGMT = {"cdab0100": "open", "cdab0200": "open ack", "ef010300": "close", "ef010400": "close ack"}
LINK_WORDS = ("disconnect", "closed", "reconnect", "connected", "refused", "timed out", "asleep", "woke", "recycl")


def records(day: Path):
    """Yield the records of one day, skipping what a crash cut short."""
    for path in sorted(day.glob("*.jsonl.gz")):
        try:
            with gzip.open(path, "rt", encoding="utf-8") as file:
                for line in file:
                    try:
                        yield json.loads(line)
                    except ValueError:
                        continue
        except OSError, EOFError:
            continue


def pattern(text: str) -> str:
    """Take the numbers out of a log line, so that lines of one kind count as one."""
    return re.sub(r"\d+(\.\d+)?", "N", text)[:110]


def summarise(day: Path, addresses: bool) -> None:
    """Print the counts of one day."""
    frames, unknown, foreign, foreign_to, link, events, logs = (Counter() for _ in range(7))
    ours = ""
    calls = []
    total = 0
    for record in records(day):
        total += 1
        kind = record.get("k")
        if kind == "meta":
            ours = record.get("our") or ours
        elif kind == "frame":
            channel, direction = record.get("ch"), record.get("dir")
            if channel == "ctpp":
                name = record.get("name") or "?"
                frames[f"ctpp {direction} {record.get('op')} {name}"] += 1
                if name == "unknown":
                    unknown[
                        f"ctpp opcode {record.get('op')}, flags {record.get('flags'):#04x}, {record.get('len')} bytes"
                    ] += 1
                destination = record.get("dst") or ""
                if (
                    direction == "rx"
                    and ours
                    and destination
                    and not (ours.startswith(destination) or destination.startswith(ours))
                ):
                    foreign[f"{record.get('op')} {name}"] += 1
                    foreign_to[destination] += 1
            elif channel == "mgmt":
                magic = (record.get("hex") or "")[:8]
                frames[f"mgmt {direction} {KNOWN_MGMT.get(magic, magic)}"] += 1
                if magic not in KNOWN_MGMT:
                    unknown[f"mgmt {magic}, {record.get('len')} bytes"] += 1
            elif channel == "media":
                frames[f"media {direction} payload type {record.get('pt')}"] += 1
            elif channel == "json":
                message = re.search(r"message=(\S+)", record.get("text") or "")
                frames[f"json {direction} {message.group(1) if message else '?'}"] += 1
            else:
                frames[f"other {direction}"] += 1
                unknown[f"other, starts {(record.get('hex') or '')[:8]}, {record.get('len')} bytes"] += 1
        elif kind == "log":
            message = record.get("msg") or ""
            if record.get("src") == "link" and any(word in message for word in LINK_WORDS):
                link[pattern(message)] += 1
            elif record.get("level") in ("WARNING", "ERROR"):
                logs[f"{record.get('src')}: {pattern(message)}"] += 1
        elif kind == "event":
            events[record.get("type") or "?"] += 1
        elif kind == "call":
            calls.append(record)

    print(f"== {day.name} ==  {total} records, our address {ours or 'unknown'}")
    for title, counter in (
        ("frames", frames),
        ("frames of a kind the integration does not know", unknown),
        ("link", link),
        ("warnings and errors", logs),
        ("reported", events),
    ):
        if counter:
            print(f"{title}:")
            for name, count in sorted(counter.items(), key=lambda item: (-item[1], item[0])):
                print(f"  {name}: {count}")
    print(f"not addressed to us: {sum(foreign.values())}")
    for name, count in foreign.most_common():
        print(f"  {name}: {count}")
    if addresses:
        for name, count in foreign_to.most_common():
            print(f"  to {name}: {count}")
    if calls:
        print(f"calls of our own: {len(calls)}")
        for call in calls:
            video = call.get("video") or {}
            print(
                f"  {call.get('at', '')[11:19]} {call.get('seconds')} s, ended by {call.get('ended_by')}, "
                f"{video.get('width')}x{video.get('height')} {video.get('fps')} fps {video.get('kbps')} kbit/s, "
                f"first video {call.get('first_video_ms')} ms, first sound {call.get('first_audio_ms')} ms"
            )
    print()


def main() -> None:
    """Summarise every day under the folder given."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path)
    parser.add_argument("--addresses", action="store_true", help="also print the addresses of frames not meant for us")
    args = parser.parse_args()
    days = sorted(path for path in args.folder.iterdir() if path.is_dir())
    if not days:
        print(f"no capture under {args.folder}")
    for day in days:
        summarise(day, args.addresses)


if __name__ == "__main__":
    main()
