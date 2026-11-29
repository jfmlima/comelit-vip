"""The long debug capture: everything the integration sees and does, for days, as JSON Lines on disk.

One gzip file an hour under ``capture/YYYY-MM-DD/HH.jsonl.gz``. A record is
one line: ``t`` the time, ``k`` the kind, and the fields of that kind.

    meta    the version and our own address, at the start and every hour
    frame   one protocol frame, in or out: channel, and for CTPP the
            connection, numbers, opcode, addresses and the bytes in hex
    log     one line of a subsystem logger, at debug level
    event   what the integration reported: rings, call ends, door presses
    call    the figures of a call that is over

Kept out: the content of sound and video (a media frame is its length,
payload type, sequence number, timestamp and source), the token, and any
spoken text unless the live transcript is switched on.
"""

from __future__ import annotations

import gzip
import json
import logging
import shutil
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .viper.ctp import describe_body, parse_ctp_packet
from .viper.frames import MGMT_HANDLE
from .viper.wire import describe_frame, scrub

FLUSH_SECONDS = 5.0
MIN_FREE_BYTES = 5 * 1024**3
DEFAULT_MAX_MB = 2048
MAX_DAYS = 14
DEFAULT_BUNDLE_HOURS = 24
MAX_PENDING = 200_000  # lines waiting to be written; more are dropped and counted
_OPCODES = {
    0x0001: "invite",
    0x0003: "capabilities",
    0x000C: "answer",
    0x000E: "release",
    0x0011: "media request",
    0x0020: "open actuator",
    0x002D: "open door",
    0x0040: "register",
    0x0041: "register response",
    0x0070: "voice status",
}
_TEXT_KEYS = ("text", "partial", "turns", "heard", "said")


class Capture:
    """Collects records in memory; ``write`` puts them on disk. One per intercom."""

    def __init__(self, folder: Path, secrets: Iterable[str] = ()) -> None:
        self.folder = folder
        self.secrets = [secret for secret in secrets if secret]
        self.active = False
        self.until: datetime | None = None
        self.max_bytes = DEFAULT_MAX_MB * 1024**2
        self.min_free = MIN_FREE_BYTES
        self.with_text = False  # spoken text, only with the live transcript on
        self.meta: Callable[[], dict] = dict
        self.paused = ""  # why nothing is written now, if so
        self.size = 0
        self.files = 0
        self.dropped = 0
        self.records = 0
        self._lines: list[str] = []
        self._hour = ""

    # ------------------------------------------------------------------ collecting, on the event loop
    def note(self, kind: str, /, **fields: object) -> None:
        """Keep one record."""
        if not self.active:
            return
        if len(self._lines) >= MAX_PENDING:
            self.dropped += 1
            return
        if not self.with_text:
            fields = {key: value for key, value in fields.items() if key not in _TEXT_KEYS}
        now = datetime.now(UTC)
        hour = now.strftime("%Y-%m-%d/%H")
        if hour != self._hour and kind != "meta":
            self._hour = hour
            self.note("meta", **self.meta())
        line = json.dumps({**fields, "t": now.isoformat(timespec="milliseconds"), "k": kind}, default=str, ensure_ascii=False)
        for secret in self.secrets:
            line = line.replace(secret, "<redacted>")
        self._lines.append(line)
        self.records += 1

    def frame(self, direction: str, handle: int, payload: bytes, media: bool, ctpp: bool) -> None:
        """Keep one protocol frame. Media is figures only; a message with credentials is its name only."""
        if not self.active:
            return
        fields: dict[str, object] = {"dir": direction, "h": handle, "len": len(payload)}
        if media:
            fields["ch"] = "media"
            if len(payload) >= 12 and payload[0] >> 6 == 2:
                fields.update(
                    pt=payload[1] & 0x7F,
                    seq=int.from_bytes(payload[2:4], "big"),
                    ts=int.from_bytes(payload[4:8], "big"),
                    ssrc=payload[8:12].hex(),
                )
        elif handle == MGMT_HANDLE:
            fields.update(ch="mgmt", hex=payload.hex())
        elif ctpp:
            fields.update(ch="ctpp", hex=payload.hex())
            try:
                packet = parse_ctp_packet(payload)
            except ValueError:
                fields["what"] = "not a CTP packet"
            else:
                fields.update(
                    conn=packet.connection.hex(),
                    flags=packet.flags,
                    seq=packet.sequence,
                    ack=packet.acknowledgement,
                    op=f"{packet.opcode:#06x}" if packet.opcode is not None else None,
                    src=packet.source,
                    dst=packet.destination,
                    name=_OPCODES.get(packet.opcode, "unknown") if packet.opcode is not None else "none",
                    what=describe_body(packet.body),
                )
        elif payload[:1] == b"{":
            fields.update(ch="json", text=describe_frame(handle, payload, media=False))
            self._keep_text("frame", fields)
            return
        else:
            fields.update(ch="other", hex=payload.hex())
        self.note("frame", **fields)

    def _keep_text(self, kind: str, fields: dict[str, object]) -> None:
        """Keep a record whose ``text`` is protocol text, not anything spoken."""
        with_text, self.with_text = self.with_text, True
        try:
            self.note(kind, **fields)
        finally:
            self.with_text = with_text

    def take(self) -> list[str]:
        """Hand over what has been collected."""
        lines, self._lines = self._lines, []
        return lines

    # ------------------------------------------------------------------ on disk; blocking, off the event loop
    def write(self, lines: list[str], now: datetime | None = None) -> None:
        """Append ``lines`` to the file of this hour, then delete the oldest files over the size limit."""
        now = now or datetime.now(UTC)
        self.folder.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(self.folder).free < self.min_free:
            self.paused = f"less than {self.min_free / 1024**3:.0f} GB free on the disk"
            self.dropped += len(lines)
            return
        self.paused = ""
        if lines:
            path = self.folder / now.strftime("%Y-%m-%d") / f"{now:%H}.jsonl.gz"
            path.parent.mkdir(exist_ok=True)
            # Appended as one more gzip member: what is on disk stays readable after a crash.
            with gzip.open(path, "at", encoding="utf-8") as file:
                file.write("\n".join(lines) + "\n")
        self.measure(delete=True)

    def measure(self, *, delete: bool = False) -> None:
        """Count the files and their size; with ``delete`` remove the oldest until the limit holds."""
        files = self.list_files()
        sizes = [path.stat().st_size for path in files]
        while delete and len(files) > 1 and sum(sizes) > self.max_bytes:
            oldest = files.pop(0)
            sizes.pop(0)
            oldest.unlink(missing_ok=True)
            if not any(oldest.parent.iterdir()):
                oldest.parent.rmdir()
        self.size, self.files = sum(sizes), len(files)

    def list_files(self, since: datetime | None = None) -> list[Path]:
        """Return the capture files, oldest first; with ``since`` only those of that hour and later."""
        files = sorted(self.folder.glob("*/*.jsonl.gz")) if self.folder.is_dir() else []
        if since is None:
            return files
        first = since.strftime("%Y-%m-%d/%H")
        return [path for path in files if f"{path.parent.name}/{path.name[:2]}" >= first]

    def report(self) -> dict:
        """Return the state of the capture, for its sensor and the diagnostics."""
        state = "off" if not self.active else "paused" if self.paused else "recording"
        return {
            "state": state,
            "paused_because": self.paused or None,
            "until": self.until.isoformat() if self.until else None,
            "megabytes": round(self.size / 1024**2, 2),
            "limit_megabytes": round(self.max_bytes / 1024**2),
            "files": self.files,
            "records": self.records,
            "dropped": self.dropped,
            "folder": str(self.folder),
        }


class CaptureLogs(logging.Handler):
    """Takes the debug lines of the subsystem loggers into the capture.

    The loggers are set to debug for it and stop passing lines up by
    themselves; this passes on the ones the chosen log level lets through,
    so the Home Assistant log stays as it was.
    """

    def __init__(self, capture: Capture, root: str, wanted: Callable[[str], int]) -> None:
        super().__init__(logging.DEBUG)
        self.capture = capture
        self.root = root
        self.wanted = wanted
        self.parent = logging.getLogger(root)

    def emit(self, record: logging.LogRecord) -> None:
        """Keep one line, and pass it on if it would have been logged without the capture."""
        name = record.name[len(self.root) + 1 :]
        try:
            self.capture.note("log", src=name, level=record.levelname, msg=scrub(record.getMessage(), self.capture.secrets))
        except Exception:
            self.handleError(record)
        if record.levelno >= self.wanted(name):
            self.parent.handle(record)


def default_until(days: float) -> datetime:
    """Return when a capture started now for ``days`` stops by itself."""
    return datetime.now(UTC) + timedelta(days=min(days, MAX_DAYS))
