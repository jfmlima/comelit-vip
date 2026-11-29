"""Who is speaking: an optional, local, opt-in step. Experimental.

Home Assistant has nothing for this, so the integration defines a small
interface and one backend that asks a service on the local network over
HTTP. A reference service is in ``contrib/speaker-id``.

Voice prints are biometric data. The rules here are kept in code:

- the service has to be on the local network; any other address is refused;
- a visitor's sound is sent only to be compared and is never enrolled;
- a voice is enrolled only by the ``enroll_voice`` action;
- ``delete_voices`` removes what was enrolled.
"""

from __future__ import annotations

import io
import ipaddress
import wave
from typing import Protocol
from urllib.parse import urlsplit

import aiohttp

from .viper.errors import ViperError

TIMEOUT = aiohttp.ClientTimeout(total=10)


class SpeakerId(Protocol):
    """What a speaker identification backend offers."""

    async def identify(self, wav: bytes) -> tuple[str, float] | None:
        """Return the enrolled name and the confidence, or None for a voice that is not known."""

    async def enroll(self, name: str, wav: bytes) -> None:
        """Add a sample of a consenting person's voice under their name."""

    async def delete(self, name: str | None = None) -> None:
        """Delete one person's voice print, or all of them."""


def require_local(url: str) -> str:
    """Return ``url`` if it points into the local network, else raise: voices do not leave the house."""
    host = urlsplit(url).hostname or ""
    try:
        address = ipaddress.ip_address(host)
        local = address.is_private or address.is_loopback or address.is_link_local
    except ValueError:
        local = host == "localhost" or "." not in host or host.endswith((".local", ".lan", ".home.arpa", ".internal"))
    if urlsplit(url).scheme not in ("http", "https") or not host or not local:
        raise ViperError(f"the speaker identification service has to be on the local network, {url!r} is not")
    return url.rstrip("/")


def pcm_to_wav(pcm: bytes, rate: int = 16000) -> bytes:
    """Wrap 16 bit mono PCM in a WAV header."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(pcm)
    return buffer.getvalue()


class HttpSpeakerId:
    """Asks a local service: POST /identify, POST /enroll?name=, DELETE /voices[?name=], all with WAV bodies."""

    def __init__(self, session: aiohttp.ClientSession, url: str) -> None:
        self._session = session
        self._url = require_local(url)

    async def _call(self, method: str, path: str, *, wav: bytes | None = None, name: str | None = None) -> dict:
        try:
            async with self._session.request(
                method,
                f"{self._url}{path}",
                data=wav,
                params={"name": name} if name else None,
                headers={"Content-Type": "audio/wav"} if wav else None,
                timeout=TIMEOUT,
            ) as response:
                if response.status >= 400:
                    raise ViperError(f"the speaker identification service answered {response.status}")
                return await response.json(content_type=None) or {}
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise ViperError(f"the speaker identification service did not answer: {err}") from err

    async def identify(self, wav: bytes) -> tuple[str, float] | None:
        """Return the enrolled name and the confidence, or None for a voice that is not known."""
        result = await self._call("POST", "/identify", wav=wav)
        name = result.get("name")
        return (str(name), float(result.get("confidence") or 0.0)) if name else None

    async def enroll(self, name: str, wav: bytes) -> None:
        """Add a sample of a consenting person's voice under their name."""
        await self._call("POST", "/enroll", wav=wav, name=name)

    async def delete(self, name: str | None = None) -> None:
        """Delete one person's voice print, or all of them."""
        await self._call("DELETE", "/voices", name=name)
