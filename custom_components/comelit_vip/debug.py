"""Log levels, the protocol trace and the debug bundle. Everything here hides what must not leave the house.

Each part of the integration logs to a logger of its own under
``custom_components.comelit_vip``:

    link        connect, authenticate, register, keep-alive, renewals, why it reconnected
    call        the state of a call: ring, answered, ended and why
    door        door and actuator presses and their timing
    media       calls for video, handles, frames, ffmpeg
    rtsp        clients of the RTSP relay
    bus_guard   what the calls cost the shared bus, and trips
    satellite   the Assist satellite and the responder: turns and decisions, never what was said
    speaker_id  speaker identification
    viper.wire  every protocol frame, in hex; media as length and sequence number only
"""

from __future__ import annotations

import io
import json
import logging
import zipfile
from collections import deque
from collections.abc import Iterable
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .viper.wire import describe_frame, scrub

__all__ = ["describe_frame", "scrub"]

ROOT = "custom_components.comelit_vip"
SUBSYSTEMS = ("link", "call", "door", "media", "rtsp", "bus_guard", "satellite", "speaker_id", "viper.wire")
LEVELS = {"warning": logging.WARNING, "info": logging.INFO, "debug": logging.DEBUG}
DEFAULT_LEVEL = "info"

TRACE_FRAMES = 2000
TRACE_FILE_BYTES = 10 * 1024 * 1024
TRACE_FILES = 3


def logger(subsystem: str) -> logging.Logger:
    """Return the logger of one part of the integration."""
    return logging.getLogger(f"{ROOT}.{subsystem}")


def set_levels(level: str, subsystems: Iterable[str] = ()) -> None:
    """Set the log level of the chosen parts; the others go to INFO, so that causes are always in the log.

    No part chosen means all of them. The wire trace is never switched on
    here: it has a switch of its own, which also switches itself off.
    """
    chosen = set(subsystems) or set(SUBSYSTEMS)
    for name in SUBSYSTEMS:
        if name == "viper.wire":
            continue
        wanted = LEVELS.get(level, logging.INFO) if name in chosen else logging.INFO
        logger(name).setLevel(wanted)


class Trace(logging.Handler):
    """Keeps the last protocol frames in memory, and in a rotating file if asked."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: deque[str] = deque(maxlen=TRACE_FRAMES)
        self.file: RotatingFileHandler | None = None
        self.setFormatter(logging.Formatter("%(asctime)s %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        """Keep one line."""
        self.lines.append(self.format(record))
        if self.file is not None:
            self.file.emit(record)

    def start(self, path: Path | None) -> None:
        """Start tracing; with ``path`` also to a file. Blocking: run it off the event loop."""
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.file = RotatingFileHandler(path, maxBytes=TRACE_FILE_BYTES, backupCount=TRACE_FILES - 1, encoding="utf-8")
            self.file.setFormatter(self.formatter)
        wire = logger("viper.wire")
        wire.addHandler(self)
        wire.setLevel(logging.DEBUG)
        wire.propagate = False  # into the buffer, not into the Home Assistant log

    def stop(self) -> None:
        """Stop tracing. The lines in memory stay for a bundle."""
        wire = logger("viper.wire")
        wire.removeHandler(self)
        wire.setLevel(logging.WARNING)
        wire.propagate = True
        if self.file is not None:
            self.file.close()
            self.file = None


def write_bundle(folder: Path, parts: dict[str, object], secrets: Iterable[str]) -> str:
    """Write a zip with one file per part, each scrubbed. Blocking. Returns its path."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"bundle-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}.zip"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name, content in parts.items():
            text = content if isinstance(content, str) else json.dumps(content, indent=2, default=str, ensure_ascii=False)
            bundle.writestr(name, scrub(text, secrets))
    path.write_bytes(buffer.getvalue())
    return str(path)
