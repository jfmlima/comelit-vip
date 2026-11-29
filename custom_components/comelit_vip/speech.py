"""Turning text-to-speech sound into what the entrance's speaker takes, while it is still arriving."""

from __future__ import annotations

import struct

try:
    # Not in Python itself since 3.13; Home Assistant brings it.
    import audioop
except ImportError:  # pragma: no cover - then every sound goes through ffmpeg
    audioop = None

LIMIT = 0.89 * 32767  # the same ceiling as the limiter of the ffmpeg path
BLOCK = 320  # 20 ms of 8 kHz, 16 bit
HEADER_MAX = 4096


class WavToAlaw:
    """Takes a PCM WAV in pieces and gives G.711 A-law, 8 kHz, mono, piece by piece.

    The gain is applied with a limiter: a block that would go over the
    ceiling is turned down as a whole, at once, and the level comes back
    slowly. So loud is not cut off flat. ``feed`` raises ValueError when the
    sound is not 16 bit PCM WAV; ``buffer`` then holds all that was fed.
    """

    def __init__(self, gain: float = 1.0) -> None:
        if audioop is None:
            raise ValueError("no audioop")
        self.buffer = bytearray()
        self.gain = max(gain, 0.0)
        self.rate = 0
        self.channels = 0
        self._factor = self.gain
        self._state = None
        self.started = False

    def _header(self) -> bool:
        """Read the header once enough of it is there. Returns whether the sound data has begun."""
        data = self.buffer
        if len(data) < 12:
            return False
        if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
            raise ValueError("not a WAV")
        offset = 12
        while offset + 8 <= len(data):
            name, size = bytes(data[offset : offset + 4]), struct.unpack_from("<I", data, offset + 4)[0]
            if name == b"fmt ":
                if offset + 24 > len(data):
                    return False
                tag, self.channels, self.rate, _bytes, _align, bits = struct.unpack_from("<HHIIHH", data, offset + 8)
                if tag != 1 or bits != 16 or self.channels not in (1, 2) or not self.rate:
                    raise ValueError("not 16 bit PCM")
            elif name == b"data":
                if not self.rate:
                    raise ValueError("no format before the data")
                del data[: offset + 8]
                return True
            offset += 8 + size + (size & 1)
        if len(data) > HEADER_MAX:
            raise ValueError("no data in the WAV")
        return False

    def feed(self, data: bytes) -> bytes:
        """Take the next piece; return the A-law that is ready."""
        self.buffer += data
        if not self.started:
            if not self._header():
                return b""
            self.started = True
        frame = 2 * self.channels
        usable = len(self.buffer) - len(self.buffer) % frame
        pcm = bytes(self.buffer[:usable])
        del self.buffer[:usable]
        if not pcm:
            return b""
        if self.channels == 2:
            pcm = audioop.tomono(pcm, 2, 0.5, 0.5)
        if self.rate != 8000:
            pcm, self._state = audioop.ratecv(pcm, 2, 1, self.rate, 8000, self._state)
        return audioop.lin2alaw(self._level(pcm), 2)

    def _level(self, pcm: bytes) -> bytes:
        blocks = []
        for start in range(0, len(pcm), BLOCK):
            block = pcm[start : start + BLOCK]
            wanted = min(self.gain, LIMIT / (audioop.max(block, 2) or 1))
            self._factor = wanted if wanted < self._factor else min(wanted, self._factor * 1.1)
            blocks.append(audioop.mul(block, 2, self._factor))
        return b"".join(blocks)
