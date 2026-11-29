"""Putting protocol frames and other text in words for a log, without what must not be shared."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable

_SENSITIVE_KEYS = ("user-token", "token", "password", "viper-p2p", "credential", "serial-code", "duuid", "email")
_TOKEN = re.compile(r"\b[0-9a-fA-F]{32}\b")
_KEYED = re.compile(r'("(?:user-)?token"|"password")(\s*:\s*)"[^"]*"')
_MAC = re.compile(r"\b(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}\b")


def scrub(text: str, secrets: Iterable[str] = (), *, macs: bool = True) -> str:
    """Remove from ``text`` what must not be shared: the given secrets, anything shaped like a token, MAC addresses."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "<redacted>")
    text = _KEYED.sub(r'\1\2"<redacted>"', text)
    text = _TOKEN.sub("<redacted>", text)
    return _MAC.sub("<mac>", text) if macs else text


def describe_frame(handle: int, payload: bytes, *, media: bool) -> str:
    """Put one protocol frame in a line for the trace.

    Media is its length, payload type and sequence number, never its
    content. A JSON message that carries a secret is its name and length. The
    rest is hex.
    """
    if media:
        if len(payload) >= 4 and payload[0] >> 6 == 2:
            return f"handle={handle:#06x} media len={len(payload)} pt={payload[1] & 0x7F} seq={int.from_bytes(payload[2:4], 'big')}"
        return f"handle={handle:#06x} media len={len(payload)}"
    if payload[:1] == b"{":
        text = payload.decode("utf-8", "replace")
        try:
            message = json.loads(text)
        except ValueError:
            message = {}
        head = f"handle={handle:#06x} json message={message.get('message')} type={message.get('message-type')}"
        head += f" code={message.get('response-code')} len={len(payload)}"
        if any(key in text for key in _SENSITIVE_KEYS):
            return head + " (body withheld: it carries credentials)"
        return f"{head} {scrub(text)[:600]}"
    return f"handle={handle:#06x} len={len(payload)} {payload[:256].hex()}"
