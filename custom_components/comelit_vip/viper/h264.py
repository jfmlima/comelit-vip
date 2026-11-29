"""H.264 over RTP, as far as a relay has to understand it to pass on only what decodes.

The relay forwards RTP packets as they are. What it must not do is forward a
stream a decoder cannot follow: packets of a second stream mixed in, a stream
that starts in the middle of a group of pictures, or the rest of a group after
a packet went missing. Each of these shows as grey and coloured blocks until
the next key frame. ``VideoGate`` lets a stream through from a key frame on,
one source at a time, and closes again after a gap until the next key frame.

RTP payload formats, RFC 6184: a single NAL unit, STAP-A (type 24, several
units in one packet) and FU-A (type 28, one unit over several packets).
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from .rtp import RtpPacket

_LOGGER = logging.getLogger(__name__)

NAL_SLICE, NAL_IDR, NAL_SPS, NAL_PPS, NAL_STAP_A, NAL_FU_A = 1, 5, 7, 8, 24, 28
_PROFILES = {66: "baseline", 77: "main", 88: "extended", 100: "high"}
_HIGH_PROFILES = {100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134}
# A locked source that is silent this long has gone; another one may take over.
SOURCE_TIMEOUT = 2.0


def nal_units(payload: bytes) -> list[tuple[int, bool, bytes]]:
    """Return ``(type, starts_here, unit)`` for each NAL unit a packet carries or begins.

    For a fragment (FU-A) the unit is only what this packet holds of it, and
    ``starts_here`` says whether it is the first fragment.
    """
    if not payload:
        return []
    kind = payload[0] & 0x1F
    if kind == NAL_FU_A:
        if len(payload) < 2:
            return []
        return [(payload[1] & 0x1F, bool(payload[1] & 0x80), payload[2:])]
    if kind == NAL_STAP_A:
        units, offset = [], 1
        while offset + 2 <= len(payload):
            size = int.from_bytes(payload[offset : offset + 2], "big")
            unit = payload[offset + 2 : offset + 2 + size]
            if not unit or len(unit) < size:
                break
            units.append((unit[0] & 0x1F, True, unit))
            offset += 2 + size
        return units
    return [(kind, True, payload)]


def starts_key_frame(payload: bytes) -> bool:
    """Return whether a decoder can start at this packet: it begins an IDR picture or carries the sequence parameters."""
    return any(kind in (NAL_IDR, NAL_SPS) and first for kind, first, _unit in nal_units(payload))


def _first_slice(payload: bytes, unit: bytes) -> bool:
    """Return whether a slice is the first of its picture: its first macroblock is number 0.

    A key frame sent as several slices is one picture, and is counted once.
    """
    body = unit if payload[0] & 0x1F == NAL_FU_A else unit[1:]
    return bool(body) and bool(body[0] & 0x80)


class _Bits:
    """Reads bits and Exp-Golomb numbers from a NAL unit, with its emulation prevention bytes removed."""

    def __init__(self, data: bytes) -> None:
        self.data = data.replace(b"\x00\x00\x03", b"\x00\x00")
        self.position = 0

    def bit(self) -> int:
        byte = self.data[self.position >> 3]  # IndexError past the end: the caller gives up
        value = (byte >> (7 - (self.position & 7))) & 1
        self.position += 1
        return value

    def bits(self, count: int) -> int:
        value = 0
        for _ in range(count):
            value = (value << 1) | self.bit()
        return value

    def ue(self) -> int:
        zeros = 0
        while self.bit() == 0:
            zeros += 1
            if zeros > 32:
                raise ValueError("not an Exp-Golomb number")
        return (1 << zeros) - 1 + self.bits(zeros)

    def se(self) -> int:
        value = self.ue()
        return (value + 1) // 2 if value & 1 else -(value // 2)


def parse_sps(sps: bytes) -> dict | None:
    """Return profile, level, picture size and whether the stream is fields, from a sequence parameter set."""
    try:
        reader = _Bits(sps[1:])
        profile, _constraints, level = reader.bits(8), reader.bits(8), reader.bits(8)
        reader.ue()
        chroma = 1
        if profile in _HIGH_PROFILES:
            chroma = reader.ue()
            if chroma == 3:
                reader.bit()
            reader.ue()
            reader.ue()
            reader.bit()
            if reader.bit():
                return {"profile": _PROFILES.get(profile, str(profile)), "level": level / 10}
        reader.ue()
        order = reader.ue()
        if order == 0:
            reader.ue()
        elif order == 1:
            reader.bit()
            reader.se()
            reader.se()
            for _ in range(reader.ue()):
                reader.se()
        reader.ue()
        reader.bit()
        width_mbs, height_units = reader.ue() + 1, reader.ue() + 1
        frames_only = reader.bit()
        if not frames_only:
            reader.bit()
        reader.bit()
        left = right = top = bottom = 0
        if reader.bit():
            left, right, top, bottom = reader.ue(), reader.ue(), reader.ue(), reader.ue()
        crop_x = 1 if chroma == 0 else 2
        crop_y = (2 if chroma == 1 else 1) * (2 - frames_only)
        return {
            "profile": _PROFILES.get(profile, str(profile)),
            "level": level / 10,
            "width": width_mbs * 16 - crop_x * (left + right),
            "height": (2 - frames_only) * height_units * 16 - crop_y * (top + bottom),
            "fields": not frames_only,
        }
    except IndexError, ValueError:
        return None


class VideoGate:
    """Lets one decodable video stream through, and keeps count of what it saw."""

    def __init__(self, on_loss: Callable[[], None] | None = None, logger: logging.Logger | None = None) -> None:
        self.log = logger or _LOGGER
        self.on_loss = on_loss  # called when a key frame is needed: ask the panel for one
        self.ssrc: int | None = None
        self.handle: int | None = None
        self.sps: bytes = b""
        self.pps: bytes = b""
        self.info: dict = {}
        self._expected: int | None = None
        self._waiting = True
        self._last_seen = 0.0
        self._first_at: float | None = None
        self._last_idr: float | None = None
        self._idr_gaps: list[float] = []
        self.packets = self.forwarded = self.frames = self.bytes = 0
        self.gaps = self.lost_packets = self.dropped_waiting = self.other_stream = self.idrs = self.resyncs = 0
        self.sources: set[tuple[int, int]] = set()
        # How long the stream was held back after losses, waiting for a key frame. Not the wait at the start.
        self.withheld = 0.0
        self._closed_at: float | None = None

    def resync(self) -> None:
        """Close until the next key frame: something was lost after the gate."""
        if not self._waiting:
            self._waiting = True
            self._closed_at = self._last_seen
            self.resyncs += 1
            if self.on_loss is not None:
                self.on_loss()

    def accept(self, packet: RtpPacket, handle: int, now: float) -> bool:
        """Return whether to pass this packet on."""
        self.packets += 1
        self.sources.add((handle, packet.ssrc))
        key = starts_key_frame(packet.payload)
        if self.ssrc is None or (packet.ssrc != self.ssrc and now - self._last_seen > SOURCE_TIMEOUT and key):
            if not key:
                self.dropped_waiting += 1
                return False
            if self.ssrc is not None:
                self.log.debug("video source changed from %#x to %#x", self.ssrc, packet.ssrc)
            self.ssrc, self.handle, self._expected, self._waiting = packet.ssrc, handle, None, True
        if packet.ssrc != self.ssrc:
            # A second stream beside the one being shown. Mixed in, it would wreck the picture.
            self.other_stream += 1
            return False
        self._last_seen = now
        if self._expected is not None and packet.sequence != self._expected:
            self.gaps += 1
            self.lost_packets += (packet.sequence - self._expected) & 0xFFFF if packet.sequence > self._expected else 0
            self.resync()
        self._expected = (packet.sequence + 1) & 0xFFFF
        parameters = False
        for kind, first, unit in nal_units(packet.payload):
            if kind == NAL_SPS and first:
                parameters = True
                if unit != self.sps:
                    self.sps, self.info = unit, parse_sps(unit) or {}
            elif kind == NAL_PPS and first:
                parameters = True
                self.pps = unit
            elif kind == NAL_IDR and first and _first_slice(packet.payload, unit):
                self.idrs += 1
                if self._last_idr is not None:
                    self._idr_gaps.append(now - self._last_idr)
                self._last_idr = now
        if self._waiting:
            if key:
                self._waiting = False
                if self._closed_at is not None:
                    self.withheld += now - self._closed_at
                    self._closed_at = None
            elif not parameters:
                self.dropped_waiting += 1
                return False
        if self._first_at is None:
            self._first_at = now
        self.forwarded += 1
        self.bytes += len(packet.payload)
        self.frames += packet.marker
        return True

    def report(self, now: float) -> dict:
        """Return what this call's video was, for the diagnostics."""
        seconds = (now - self._first_at) if self._first_at is not None else 0.0
        return {
            **{key: self.info.get(key) for key in ("width", "height", "fields", "profile", "level")},
            "seconds": round(seconds, 1),
            "fps": round(self.frames / seconds, 1) if seconds > 1 else None,
            "kbps": round(self.bytes * 8 / seconds / 1000) if seconds > 1 else None,
            "key_frames": self.idrs,
            "key_frame_interval_s": round(sum(self._idr_gaps) / len(self._idr_gaps), 2) if self._idr_gaps else None,
            "packets": self.packets,
            "forwarded": self.forwarded,
            "sequence_gaps": self.gaps,
            "packets_lost": self.lost_packets,
            # Packets, not pictures: a picture of a larger stream is several packets.
            "dropped_until_key_frame": self.dropped_waiting,
            "withheld_after_loss_s": round(self.withheld, 2),
            "resyncs": self.resyncs,
            "packets_of_other_streams": self.other_stream,
            "sources": sorted(f"handle {handle:#06x} ssrc {ssrc:#010x}" for handle, ssrc in self.sources),
        }
