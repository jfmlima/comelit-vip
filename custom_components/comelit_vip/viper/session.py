"""Session with a Comelit ViP panel over TCP 64100.

One TCP connection, one reader task, one CTPP channel. Registration, door
open, inbound calls and the outgoing video call are all CTP connections on
that channel.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import socket
import struct
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from itertools import count

from .ctp import (
    ANSWER,
    APP_CAPABILITIES,
    CAUSE_BUSY,
    CAUSE_NORMAL,
    FLAG_ACK,
    FLAG_DATA,
    FLAG_DATA_FIN,
    FLAG_FIN,
    FLAG_SYN,
    MEDIUM_AUDIO,
    OP_INVITE,
    OP_OPEN_ACTUATOR,
    OP_OPEN_DOOR,
    OP_REGISTER,
    OP_REGISTER_RESPONSE,
    OP_RELEASE,
    OP_SETUP_ACK,
    CtpPacket,
    build_ctp_packet,
    describe_body,
    encode_logaddr,
    parse_ctp_packet,
    parse_invite,
    parse_media_request,
    peer_connection_id,
)
from .errors import ViperError
from .frames import (
    CLOSE_MAGIC,
    CLOSEACK_MAGIC,
    MGMT_HANDLE,
    OPEN_MAGIC,
    OPENACK_MAGIC,
    Frame,
    encode_close_ack,
    encode_close_channel,
    encode_frame,
    encode_open_ack,
    encode_open_channel,
    parse_header,
    parse_mgmt,
)
from .models import PanelConfig, RingEvent
from .tasks import end_task
from .wire import describe_frame

_LOGGER = logging.getLogger(__name__)

DEFAULT_PORT = 64100
REQUEST_TIMEOUT = 10.0
CTP_TIMEOUT = 10.0
# An unanswered ring keeps a 6741W busy for about a minute and no RELEASE was
# seen after it; a call that was answered is released with a cause when it ends.
INBOUND_CALL_TIMEOUT = 120.0
# A call with sound ends about 90 s after the sound opens, and an answer may
# come late in the ring, so the watch on an answered call starts over.
ANSWERED_CALL_TIMEOUT = 180.0
# The panel confirms an answer with its own 0x000C. What follows is sent
# without it after this long; a missing one has been seen to be harmless.
ANSWER_CONFIRM_TIMEOUT = 1.5
# How long the panel gets to end a call after our hang-up.
HANGUP_TIMEOUT = 5.0
LINGER = 90.0  # how long a call we released stays routed; a 6741W was seen to send on one for 60 s
# After a door release inside a call, how long a refusal is waited for. The
# panel confirms nothing; a refusal ends the call at once.
IN_CALL_OPEN_WAIT = 0.4
_REGISTER_TAIL = b"\x10\x0e\x00"
FIRST_HANDLE = 0x7474
# First probe after 30 s of silence, then every 10 s, dead after three unanswered.
_TCP_KEEPALIVE = (("TCP_KEEPIDLE", 30), ("TCP_KEEPALIVE", 30), ("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 3))

RingCallback = Callable[[RingEvent], None]
CallEndCallback = Callable[[RingEvent, int | None], None]
DisconnectCallback = Callable[[Exception | None], None]


class ViperAuthError(ViperError):
    """The panel did not accept the user token; ``code`` is its response code."""

    def __init__(self, message: str, code: object = None) -> None:
        super().__init__(message)
        self.code = code


class ViperConnectionError(ViperError):
    """The TCP connection failed or was lost."""


class ViperPeerClosedError(ViperConnectionError):
    """The panel closed the connection."""


class ViperRefusedError(ViperError):
    """The panel released a connection instead of answering it."""

    def __init__(self, cause: int | None) -> None:
        reason = "the panel is busy with a call" if cause == CAUSE_BUSY else "the panel refused the request"
        super().__init__(f"{reason} (cause {cause})")
        self.cause = cause


class ViperTimeoutError(ViperError):
    """The panel did not answer in time."""


class CtpConnection:
    """One transaction on the CTPP channel."""

    def __init__(self, session: ViperSession, local_id: bytes, peer_id: bytes, *, source: str, destination: str) -> None:
        self.session = session
        self.local_id = local_id
        self.peer_id = peer_id
        self.source = source
        self.destination = destination
        self.sequence = secrets.randbelow(256)
        self.acknowledgement = secrets.randbelow(256)
        self.inbox: asyncio.Queue[CtpPacket | None] = asyncio.Queue()
        self.auto_ack = True
        self.persistent = False  # registration keeps routing after its FIN
        self.call_id: bytes | None = None
        self.event: RingEvent | None = None
        self.failed = False
        self.failure = ""
        self.end_reported = False
        # State of a call. ``inbound`` is a call the panel raised towards us.
        self.inbound = False
        self.invite_body = b""
        self.handshaken = False
        self.handshake_lock = asyncio.Lock()
        self.answered = False
        self.hung_up = False
        # A call of our own that we released: routed a while longer, so that
        # what the panel still sends is answered with this connection's numbers.
        self.closing = False
        self.fin_answered = False
        self.keep = False  # answered on purpose: not to be hung up as a side effect
        self.answered_at: float | None = None
        self.cause: int | None = None
        self.deadline = 0.0
        self.confirmed = asyncio.Event()  # the panel confirmed our answer
        self.ended = asyncio.Event()
        # The handle the panel wants our audio on, from its own audio request.
        self.tx_handle: int | None = None
        self.tx_ready = asyncio.Event()

    async def send(self, body: bytes, flags: int = FLAG_DATA) -> None:
        """Send a packet on this connection."""
        # A displaced connection's id belongs to the inbound call now; a
        # RELEASE or FIN sent here would end that call on the panel.
        if self.failed:
            raise ViperConnectionError(self.failure)
        packet = build_ctp_packet(
            flags=flags,
            connection=self.local_id,
            sequence=self.sequence,
            acknowledgement=self.acknowledgement,
            body=body,
            source=self.source,
            destination=self.destination,
        )
        await self.session.send_ctp(packet)
        if body:
            self.sequence = (self.sequence + 1) & 0xFF

    async def ack(self, packet: CtpPacket) -> None:
        """Acknowledge a packet. An empty one does not use up a sequence number."""
        if packet.body:
            self.acknowledgement = (packet.sequence + 1) & 0xFF
        await self.send(b"", FLAG_ACK)

    async def fin(self) -> None:
        """Close this connection."""
        await self.send(b"", FLAG_FIN)

    async def handle_incoming(self, packet: CtpPacket) -> None:
        """Take a packet the reader routed here.

        Data is acknowledged, and so is the empty data frame the panel sends
        as a keep-alive probe: unanswered, it repeats it five times over 7 s.
        """
        if self.auto_ack and (packet.body or packet.flags == FLAG_DATA):
            await self.ack(packet)
        self._note_media_request(packet)
        self.inbox.put_nowait(packet)

    def _note_media_request(self, packet: CtpPacket) -> None:
        """Remember where the panel wants our audio.

        On a call the panel raised, only a request that follows our answer
        counts; one sent during the ring is not for the conversation.
        """
        if self.tx_handle is not None or (self.inbound and not self.answered):
            return
        request = parse_media_request(packet.body)
        if request is not None and request[0] == MEDIUM_AUDIO:
            self.tx_handle = request[1]
            self.tx_ready.set()

    def fail(self, reason: str = "connection displaced by an inbound call") -> None:
        """End this connection and wake anything waiting on it."""
        self.failed = True
        self.failure = reason
        self.inbox.put_nowait(None)

    async def wait(self, *, opcode: int | None = None, timeout: float | None = None) -> CtpPacket:
        """Wait for the next packet, optionally matching an opcode."""
        timeout = CTP_TIMEOUT if timeout is None else timeout
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise ViperTimeoutError(f"no CTP packet (opcode={opcode}) within {timeout}s")
            try:
                packet = await asyncio.wait_for(self.inbox.get(), remaining)
            except TimeoutError as exc:
                raise ViperTimeoutError(f"no CTP packet (opcode={opcode}) within {timeout}s") from exc
            if packet is None:
                self.inbox.put_nowait(None)  # keep the sentinel for the next waiter
                raise ViperConnectionError(self.failure)
            if opcode is None or packet.opcode == opcode:
                return packet
            if packet.opcode == OP_RELEASE:
                raise ViperRefusedError(packet.release_cause)


class ViperSession:
    """Client for one panel."""

    def __init__(self, host: str, port: int = DEFAULT_PORT, *, logger: logging.Logger | None = None) -> None:
        self.host = host
        self.port = port
        self.log = logger or _LOGGER
        self.call_log = self.log  # what a call does
        self.wire = logging.getLogger(f"{__name__}.wire")  # every frame, for the protocol trace
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task | None = None
        self._write_lock = asyncio.Lock()
        self._handles = count(FIRST_HANDLE)
        self._msg_ids = count(1)
        self._open_waiters: dict[int, asyncio.Future[int]] = {}
        self._open_handles: set[int] = set()
        self._json_waiters: dict[tuple[int, int], asyncio.Future[dict]] = {}
        self._binary_handlers: dict[int, Callable[[int, bytes], None]] = {}
        self._incoming_channel_handler: Callable[[str, int], None] | None = None
        # Takes frames on handles nobody claimed, while a call is up. The
        # panel picks the handle its media arrives on, and not always the one
        # offered.
        self._media_sink: Callable[[int, bytes], None] | None = None
        # Handles of a call that is over, and until when their frames are
        # dropped: the panel keeps sending for a few seconds after a hang-up.
        self._muted: dict[int, float] = {}
        self._ctpp_handle: int | None = None
        # The last thing sent that asked the panel for something, and when:
        # read after a drop, to see whether we caused it.
        self.last_command = ""
        self.last_command_at = 0.0
        self._connections: dict[bytes, CtpConnection] = {}
        self._call_tasks: set[asyncio.Task] = set()
        self.config: PanelConfig | None = None
        self.source: str | None = None
        self.on_ring: RingCallback | None = None
        self.on_call_end: CallEndCallback | None = None
        self.on_disconnect: DisconnectCallback | None = None
        self.last_rx: float = 0.0
        self.registered_at: float | None = None
        self.refreshes = 0
        self.renewals = 0
        # Sees every frame, in and out: direction, handle, payload, whether it is media, whether it is CTPP.
        self.tap: Callable[[str, int, bytes, bool, bool], None] | None = None
        # Frames that came on a call after we released it, and what to tell about each.
        self.late_frames = 0
        self.on_late_frame: Callable[[], None] | None = None
        # Traffic nothing here asked for, without addresses: what kind, how often, the last few.
        self.unsolicited: deque[dict] = deque(maxlen=50)
        self.unsolicited_counts: dict[str, int] = {}
        self._registration: CtpConnection | None = None
        self._tearing_down = False

    # ------------------------------------------------------------------ transport
    @property
    def local_address(self) -> str | None:
        """Return our IP on the interface that reaches the panel."""
        if self._writer is None:
            return None
        sockname = self._writer.get_extra_info("sockname")
        return sockname[0] if sockname else None

    @property
    def connected(self) -> bool:
        """Return whether the socket is open and the reader is running."""
        return self._writer is not None and not self._writer.is_closing() and self._reader_task is not None

    @property
    def registered(self) -> bool:
        """Return whether the last registration handshake succeeded."""
        return self.registered_at is not None

    @property
    def registration_age(self) -> float | None:
        """Return how long ago the registration was last confirmed."""
        if self.registered_at is None:
            return None
        return asyncio.get_running_loop().time() - self.registered_at

    @property
    def calls_active(self) -> bool:
        """Return whether a call the panel raised is still being followed."""
        return bool(self._call_tasks)

    async def connect(self, timeout: float | None = None) -> None:
        """Open the connection and start the reader. Nothing is sent yet."""
        await self._teardown(None, notify=False)
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), REQUEST_TIMEOUT if timeout is None else timeout
            )
        except (OSError, TimeoutError) as exc:
            raise ViperConnectionError(f"cannot connect to {self.host}:{self.port}: {exc}") from exc
        sock = self._writer.get_extra_info("socket")
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            # The system default waits two hours before the first probe.
            for name, value in _TCP_KEEPALIVE:
                option = getattr(socket, name, None)
                if option is not None:
                    with contextlib.suppress(OSError):
                        sock.setsockopt(socket.IPPROTO_TCP, option, value)
        self.last_rx = asyncio.get_running_loop().time()
        self._handles = count(FIRST_HANDLE)
        self._open_handles.clear()
        self._reader_task = asyncio.create_task(self._read_loop(), name="comelit_vip.reader")

    async def close(self) -> None:
        """Close the connection without raising the disconnect callback."""
        await self._teardown(None, notify=False)

    async def _teardown(self, error: Exception | None, *, notify: bool) -> None:
        """Stop the reader and call tasks, close the socket, fail every waiter."""
        if self._tearing_down:
            return
        self._tearing_down = True
        try:
            # The reader calls this from inside itself; awaiting it would deadlock.
            current = asyncio.current_task()
            tasks = [task for task in (self._reader_task, *self._call_tasks) if task is not None and task is not current]
            self._reader_task = None
            self._call_tasks.clear()
            for task in tasks:
                await end_task(task)
            writer, self._writer, self._reader = self._writer, None, None
            if writer is not None:
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
            error = error or ViperConnectionError("session closed")
            for conn in self._connections.values():
                conn.fail(str(error))
            self._connections.clear()
            self._binary_handlers.clear()
            self._open_handles.clear()
            self._incoming_channel_handler = None
            self._media_sink = None
            self._muted.clear()
            self._ctpp_handle = None
            self._registration = None
            self.registered_at = None
            self._fail_waiters(error)
        finally:
            self._tearing_down = False
        if notify and self.on_disconnect is not None:
            try:
                self.on_disconnect(error)
            except Exception:
                self.log.exception("disconnect callback failed")

    async def _send_frame(self, handle: int, payload: bytes, *, media: bool = False) -> None:
        if self._writer is None or self._writer.is_closing():
            raise ViperConnectionError("not connected")
        if self.wire.isEnabledFor(logging.DEBUG):
            self.wire.debug("tx %s", describe_frame(handle, payload, media=media))
        if self.tap is not None:
            self.tap("tx", handle, payload, media, handle == self._ctpp_handle)
        data = encode_frame(handle, payload)
        async with self._write_lock:
            try:
                self._writer.write(data)
                await self._writer.drain()
            except (OSError, ConnectionError) as exc:
                raise ViperConnectionError(f"write failed: {exc}") from exc

    async def send_ctp(self, packet: bytes) -> None:
        """Send a raw packet on the CTPP channel."""
        if self._ctpp_handle is None:
            raise ViperError("CTPP channel is not open")
        if len(packet) >= 10 and packet[6:8] != b"\x00\x00":
            self._note_command(f"CTP flags {packet[0]:#04x} opcode {packet[8:10].hex()}")
        await self._send_frame(self._ctpp_handle, packet)

    def _note_command(self, what: str) -> None:
        self.last_command = what
        self.last_command_at = asyncio.get_running_loop().time()

    def last_command_report(self) -> str:
        """Return the last command and how long ago it went out, in words."""
        if not self.last_command:
            return "nothing sent"
        return f"{self.last_command}, {asyncio.get_running_loop().time() - self.last_command_at:.1f} s before"

    async def _read_loop(self) -> None:
        error: Exception | None = None
        try:
            assert self._reader is not None
            while True:
                header = await self._reader.readexactly(8)
                length, handle = parse_header(header)
                payload = await self._reader.readexactly(length) if length else b""
                self.last_rx = asyncio.get_running_loop().time()
                try:
                    await self._dispatch(Frame(handle, payload))
                except Exception:
                    self.log.exception("error handling frame on handle %#06x", handle)
        except asyncio.CancelledError:
            raise  # cancelled by a teardown already in progress
        except asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError:
            error = ViperPeerClosedError("panel closed the connection")
        except (OSError, ConnectionError, ValueError) as exc:
            error = ViperConnectionError(str(exc))
        await self._teardown(error or ViperConnectionError("reader stopped"), notify=True)

    def _fail_waiters(self, exc: Exception) -> None:
        for fut in list(self._open_waiters.values()) + list(self._json_waiters.values()):
            if not fut.done():
                fut.set_exception(exc)
        self._open_waiters.clear()
        self._json_waiters.clear()

    # ------------------------------------------------------------------ dispatch
    async def _dispatch(self, frame: Frame) -> None:
        traced = self.wire.isEnabledFor(logging.DEBUG)
        if traced or self.tap is not None:
            media = frame.handle in self._binary_handlers or frame.handle in self._muted
            media = media or (
                self._media_sink is not None
                and frame.handle not in (MGMT_HANDLE, self._ctpp_handle)
                and frame.payload[:1] != b"{"
            )
            if traced:
                self.wire.debug("rx %s", describe_frame(frame.handle, frame.payload, media=media))
            if self.tap is not None:
                self.tap("rx", frame.handle, frame.payload, media, frame.handle == self._ctpp_handle)
        if frame.handle == MGMT_HANDLE:
            magic, handle, name = parse_mgmt(frame.payload)
            if magic == OPENACK_MAGIC:
                fut = self._open_waiters.pop(handle, None)
                if fut is not None and not fut.done():
                    fut.set_result(handle)
            elif magic == OPEN_MAGIC:
                # The panel's handle shares our pool.
                self._open_handles.add(handle)
                await self._send_frame(MGMT_HANDLE, encode_open_ack(handle))
                if self._incoming_channel_handler is not None and name is not None:
                    self._incoming_channel_handler(name, handle)
                else:
                    self.log.debug("unexpected incoming channel %s handle=%#06x", name, handle)
            elif magic == CLOSEACK_MAGIC:
                pass
            elif magic == CLOSE_MAGIC:
                # The panel closes a channel, one of its own or one of a call that is over.
                self.log.debug("the panel closed channel %#06x", handle)
                self._open_handles.discard(handle)
                self._binary_handlers.pop(handle, None)
                await self._send_frame(MGMT_HANDLE, encode_close_ack(handle))
            else:
                self.log.debug("unknown mgmt frame: %s", frame.payload.hex())
                self._note_unsolicited("mgmt", frame.payload[:4].hex())
            return

        if frame.handle == self._ctpp_handle:
            await self._dispatch_ctp(frame.payload)
            return

        handler = self._binary_handlers.get(frame.handle)
        if handler is not None:
            handler(frame.handle, frame.payload)
            return

        muted_until = self._muted.get(frame.handle)
        if muted_until is not None:
            if asyncio.get_running_loop().time() < muted_until:
                return
            del self._muted[frame.handle]

        if frame.payload[:1] == b"{":
            try:
                obj = json.loads(frame.payload.decode("utf-8", "replace"))
            except ValueError:
                self.log.debug("bad JSON on handle %#06x: %r", frame.handle, frame.payload[:80])
                return
            key = (frame.handle, int(obj.get("message-id", -1)))
            fut = self._json_waiters.pop(key, None)
            if fut is not None and not fut.done():
                fut.set_result(obj)
            else:
                self.log.debug("unsolicited JSON on handle %#06x: %s", frame.handle, obj)
                self._note_unsolicited("json", f"{obj.get('message')}/{obj.get('message-type')}")
            return
        if self._media_sink is not None:
            self._media_sink(frame.handle, frame.payload)
            return
        self.log.debug("frame on unknown handle %#06x: %s", frame.handle, frame.payload[:32].hex())
        self._note_unsolicited("frame", f"{len(frame.payload)} bytes")

    async def _dispatch_ctp(self, payload: bytes) -> None:
        try:
            packet = parse_ctp_packet(payload)
        except ValueError as exc:
            self.log.debug("not a CTP packet (%s): %s", exc, payload.hex())
            return
        self.log.debug(
            "CTP rx flags=%#04x conn=%s seq=%d ack=%d op=%s %s->%s body=%s %s",
            packet.flags,
            packet.connection.hex(),
            packet.sequence,
            packet.acknowledgement,
            f"{packet.opcode:#06x}" if packet.opcode is not None else None,
            packet.source,
            packet.destination,
            packet.body.hex(),
            describe_body(packet.body),
        )
        conn = self._connections.get(packet.connection)
        if conn is not None and self._displaces(packet, conn):
            self._displace(conn)
            conn = None
        if conn is not None and conn.closing:
            if asyncio.get_running_loop().time() < conn.deadline:
                await self._answer_late(conn, packet)
                return
            self.release_connection(conn)
            conn = None
        if conn is not None:
            await conn.handle_incoming(packet)
            if conn.persistent and packet.opcode == OP_REGISTER_RESPONSE and not packet.is_syn:
                # A repeated registration answer is a renewal; the app answers it with a FIN.
                self.renewals += 1
                await conn.fin()
            return
        if packet.is_syn:
            await self._accept_inbound(packet)
            return
        self.log.debug("CTP packet for unknown connection %s", packet.connection.hex())
        self._note_unsolicited("ctp", self._ctp_facts(packet))
        if packet.flags & FLAG_DATA:
            await self._ack_stray(packet)

    def _ctp_facts(self, packet: CtpPacket) -> str:
        """Describe a packet without its addresses: opcode, flags, size, and whether it was meant for us."""
        opcode = f"{packet.opcode:#06x}" if packet.opcode is not None else "none"
        ours = "for us" if packet.destination == self.source else "not for us"
        return f"opcode {opcode}, flags {packet.flags:#04x}, {len(packet.body)} bytes, {ours}"

    def _note_unsolicited(self, kind: str, detail: str) -> None:
        """Count traffic nothing here asked for. No addresses are kept."""
        self.unsolicited_counts[kind] = self.unsolicited_counts.get(kind, 0) + 1
        self.unsolicited.append({"at": datetime.now(UTC).isoformat(timespec="seconds"), "kind": kind, "what": detail})

    def linger(self, conn: CtpConnection) -> None:
        """Keep a call we released routed for ``LINGER`` seconds, to finish the panel's side of the teardown.

        After our RELEASE a 6741W still sends frames on the call: a request
        to stop the sound, and its own end of the call. Left unanswered it
        repeats them, every 20 s for a minute, and refuses a new call as busy
        meanwhile.
        """
        if self._connections.get(conn.peer_id) is not conn or conn.closing:
            return
        conn.closing = True
        conn.deadline = asyncio.get_running_loop().time() + LINGER

    async def _answer_late(self, conn: CtpConnection, packet: CtpPacket) -> None:
        """Answer a frame on a call we released: acknowledge data, and close when the panel does."""
        if not packet.body and not packet.is_fin:
            return  # the panel's acknowledgement of our release: nothing to answer
        self.late_frames += 1
        self.log.debug(
            "frame on the released call %s: %s", conn.peer_id.hex(), describe_body(packet.body) or f"flags {packet.flags:#04x}"
        )
        # In the panel's own numbers, as for a connection that is gone: those are the ones it accepts.
        if packet.flags & FLAG_DATA:
            await self._ack_stray(packet)
        if (packet.opcode == OP_RELEASE or packet.is_fin) and not conn.fin_answered:
            conn.fin_answered = True
            await self._ack_stray(packet, FLAG_FIN)
        if self.on_late_frame is not None:
            self.on_late_frame()

    async def _ack_stray(self, packet: CtpPacket, flags: int = FLAG_ACK) -> None:
        """Acknowledge data on a connection that is gone, in the panel's own terms.

        The panel repeats a frame until it is acknowledged with its own
        connection id (top bit flipped) and its own sequence numbers. A call
        that was closed here still gets the panel's last frames; left
        unanswered, the panel keeps the call, and the bus, a little longer.
        """
        acknowledgement = (packet.sequence + (1 if packet.body else 0)) & 0xFF
        with contextlib.suppress(ViperError, ValueError):
            await self.send_ctp(
                build_ctp_packet(
                    flags=flags,
                    connection=peer_connection_id(packet.connection),
                    sequence=packet.acknowledgement,
                    acknowledgement=acknowledgement,
                    body=b"",
                    source=self.source or packet.destination,
                    destination=packet.source,
                )
            )

    def _displaces(self, packet: CtpPacket, conn: CtpConnection) -> bool:
        """Return whether ``packet`` is a new inbound call on an id ``conn`` holds.

        A 6741W picks inbound ids with the top bit clear, so they do not meet
        our outbound ids; what they can meet is an earlier inbound call whose
        RELEASE was missed. The panel echoes our INVITE back, so the opcode
        alone is not enough; the call id tells a retransmit from a new call.
        """
        if not packet.is_syn or packet.opcode != OP_INVITE:
            return False
        try:
            _origin, _callee, call_id, _tag = parse_invite(packet.body)
        except ValueError:
            call_id = b""
        return conn.call_id != call_id

    def _displace(self, conn: CtpConnection) -> None:
        """Hand a connection's id to the inbound call that landed on it."""
        self.log.warning(
            "inbound call landed on connection %s, which was in use towards %s; ending that one",
            conn.peer_id.hex(),
            conn.destination,
        )
        self._connections.pop(conn.peer_id, None)
        conn.fail()
        if conn is self._registration:
            self._registration = None
        if conn.event is not None:
            # Reported here so the old call's end precedes the new ring.
            self._report_call_end(conn.event, None)
            conn.end_reported = True

    async def _accept_inbound(self, packet: CtpPacket) -> None:
        """Adopt a connection the panel opened."""
        conn = CtpConnection(
            self,
            local_id=peer_connection_id(packet.connection),
            peer_id=packet.connection,
            source=self.source or packet.destination,
            destination=packet.source,
        )
        if packet.opcode != OP_INVITE:
            self.log.info("inbound CTP connection with opcode %s from %s", packet.opcode, packet.source)
            self._note_unsolicited("ctp_open", self._ctp_facts(packet))
            with contextlib.suppress(ViperError, OSError, ValueError):
                await conn.handle_incoming(packet)
            return
        # The INVITE's acknowledgement field is the sequence number the panel
        # expects from us next. Anything else is acknowledged and then dropped
        # as out of order, so no answer would ever get through.
        conn.sequence = packet.acknowledgement
        conn.inbound = True
        conn.invite_body = packet.body
        conn.deadline = asyncio.get_running_loop().time() + INBOUND_CALL_TIMEOUT
        event = self._ring_event(packet)
        conn.call_id = event.call_id
        conn.event = event
        self._connections[packet.connection] = conn
        self.call_log.info("incoming call raised by %s, carried from %s", event.origin or "?", packet.source)
        # Report the ring before the acknowledgement, which can fail.
        self._report_ring(event)
        try:
            await conn.handle_incoming(packet)
        except (ViperError, OSError, ValueError) as err:
            self.log.warning("could not acknowledge the call from %s (%s)", packet.source, err)
            self._connections.pop(packet.connection, None)
            self._report_call_end(event, None)
            return
        task = asyncio.create_task(self._watch_inbound_call(conn, event), name="comelit_vip.inbound_call")
        self._call_tasks.add(task)
        task.add_done_callback(self._call_tasks.discard)

    def _ring_event(self, packet: CtpPacket) -> RingEvent:
        """Build a RingEvent from an INVITE, leaving unreadable fields empty."""
        origin = ""
        call_id = tag = b""
        try:
            origin, _callee, call_id, tag = parse_invite(packet.body)
        except ValueError:
            self.log.debug("unreadable INVITE body: %s", packet.body.hex())
        return RingEvent(
            caller=packet.source,
            callee=packet.destination,
            connection=packet.connection,
            call_id=call_id,
            received_at=datetime.now(UTC),
            body=packet.body,
            origin=origin,
            tag=tag,
        )

    def _report_ring(self, event: RingEvent) -> None:
        if self.on_ring is not None:
            try:
                self.on_ring(event)
            except Exception:
                self.log.exception("ring callback failed")

    def _report_call_end(self, event: RingEvent, cause: int | None) -> None:
        if self.on_call_end is not None:
            try:
                self.on_call_end(event, cause)
            except Exception:
                self.log.exception("call-end callback failed")

    async def _watch_inbound_call(self, conn: CtpConnection, event: RingEvent) -> None:
        """Follow an inbound call until the panel releases it, then report its end."""
        loop = asyncio.get_running_loop()
        try:
            while True:
                remaining = conn.deadline - loop.time()
                if remaining <= 0:
                    self.log.debug("inbound call %s never released; dropping", conn.peer_id.hex())
                    break
                try:
                    packet = await conn.wait(timeout=remaining)
                except ViperTimeoutError:
                    continue  # the deadline may have moved: an answer or a hang-up
                if packet.opcode == OP_SETUP_ACK:
                    conn.confirmed.set()
                if packet.opcode == OP_RELEASE:
                    conn.cause = packet.release_cause
                if packet.opcode == OP_RELEASE or packet.is_fin:
                    with contextlib.suppress(ViperError):
                        await conn.fin()
                    break
        except ViperConnectionError:
            self.log.debug("inbound call %s ended with the connection", conn.peer_id.hex())
        finally:
            self.release_connection(conn)
            conn.ended.set()
            if not conn.end_reported:
                conn.end_reported = True
                self._report_call_end(event, conn.cause)

    # ------------------------------------------------------------------ call control
    def inbound_call(self) -> CtpConnection | None:
        """Return the newest call the panel raised that is still up."""
        for conn in reversed(list(self._connections.values())):
            if conn.inbound and not conn.failed and not conn.ended.is_set():
                return conn
        return None

    async def handshake(self, conn: CtpConnection) -> None:
        """Reply to a ring without answering it: echo the INVITE, then our capabilities.

        The wall monitor and the phones keep ringing. This has to precede an
        answer, and it is what lets media be asked for on the ring's own call.
        """
        # One at a time: an answer must not overtake a handshake under way.
        async with conn.handshake_lock:
            if conn.handshaken:
                return
            await conn.send(conn.invite_body, FLAG_DATA)
            await conn.send(APP_CAPABILITIES, FLAG_DATA)
            conn.handshaken = True

    async def answer(self, conn: CtpConnection) -> None:
        """Answer a ringing call. Only ever called for an explicit user action."""
        if conn.ended.is_set() or conn.failed:
            raise ViperError("the call is over")
        if conn.answered:
            return
        await self.handshake(conn)
        conn.answered = True
        conn.deadline = asyncio.get_running_loop().time() + ANSWERED_CALL_TIMEOUT
        await conn.send(ANSWER, FLAG_DATA)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(conn.confirmed.wait(), ANSWER_CONFIRM_TIMEOUT)
        self.call_log.info("answered the call from %s", conn.event.origin if conn.event else conn.destination)

    async def hang_up(self, conn: CtpConnection) -> None:
        """End a call we answered.

        An unanswered ring cannot be ended from here: the panel refuses that
        as busy, and the ring belongs to the other stations too.
        """
        if conn.ended.is_set() or conn.failed or conn.hung_up:
            return
        if not conn.answered:
            raise ViperError("the call has not been answered, so it cannot be hung up")
        conn.hung_up = True
        conn.deadline = asyncio.get_running_loop().time() + HANGUP_TIMEOUT
        await conn.send(struct.pack(">HB", OP_RELEASE, CAUSE_NORMAL), FLAG_DATA_FIN)
        self.call_log.info("hung up the call from %s", conn.event.origin if conn.event else conn.destination)

    async def open_door_in_call(self, conn: CtpConnection, target: str, relay: int = 1) -> None:
        """Release ``relay`` on ``target`` from inside a call we answered.

        The panel sends no confirmation for this. A refusal ends the call with
        a cause, so a call that stays up, or ends normally, means accepted.
        """
        if not 0 <= relay <= 0xFF:
            raise ValueError("relay must fit in one byte")
        if not conn.answered or conn.ended.is_set():
            raise ViperError("no answered call to open the door in")
        await conn.send(struct.pack(">H", OP_OPEN_DOOR) + encode_logaddr(target) + bytes((relay,)), FLAG_DATA)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(conn.ended.wait(), IN_CALL_OPEN_WAIT)
        if conn.ended.is_set() and conn.cause not in (None, CAUSE_NORMAL):
            raise ViperRefusedError(conn.cause)

    async def send_media(self, handle: int, payload: bytes) -> None:
        """Send one media frame on a channel handle."""
        await self._send_frame(handle, payload, media=True)

    # ------------------------------------------------------------------ channels
    async def open_channel(self, name: str, registration: bytes = b"") -> int:
        """Open a channel and return its handle."""
        handle = self._next_handle()
        fut: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        self._open_waiters[handle] = fut
        try:
            await self._send_frame(MGMT_HANDLE, encode_open_channel(name, handle, registration))
            await asyncio.wait_for(fut, REQUEST_TIMEOUT)
        except TimeoutError as exc:
            self._open_waiters.pop(handle, None)
            self._open_handles.discard(handle)
            raise ViperTimeoutError(f"no ack opening channel {name}") from exc
        except ViperConnectionError:
            self._open_waiters.pop(handle, None)
            self._open_handles.discard(handle)
            raise
        return handle

    def _next_handle(self) -> int:
        """Return an unused handle and mark it in use."""
        while True:
            handle = next(self._handles) & 0xFFFF
            if handle != MGMT_HANDLE and handle not in self._open_handles:
                self._open_handles.add(handle)
                return handle

    def reserve_handle(self, handle: int) -> None:
        """Keep ``handle`` out of the pool, for a channel the panel uses without opening it."""
        self._open_handles.add(handle)

    async def close_channel(self, handle: int) -> None:
        """Close a channel."""
        self._binary_handlers.pop(handle, None)
        self._open_handles.discard(handle)
        with contextlib.suppress(ViperConnectionError):
            await self._send_frame(MGMT_HANDLE, encode_close_channel(handle))

    def set_binary_handler(self, handle: int, handler: Callable[[int, bytes], None] | None) -> None:
        """Route raw frames on ``handle`` to ``handler``."""
        if handler is None:
            self._binary_handlers.pop(handle, None)
        else:
            self._binary_handlers[handle] = handler

    def set_media_sink(self, sink: Callable[[int, bytes], None] | None) -> None:
        """Route frames on handles nobody claimed to ``sink``."""
        self._media_sink = sink

    def mute_handle(self, handle: int, seconds: float) -> None:
        """Drop frames on ``handle`` for a while, without a word in the log."""
        self._muted[handle] = asyncio.get_running_loop().time() + seconds

    def set_incoming_channel_handler(self, handler: Callable[[str, int], None] | None) -> None:
        """Set the callback for channels the panel opens towards us."""
        self._incoming_channel_handler = handler

    async def request(self, handle: int, message: str, **fields: object) -> dict:
        """Send a JSON request and wait for its response."""
        mid = next(self._msg_ids)
        obj: dict[str, object] = {"message": message, "message-type": "request", "message-id": mid}
        obj.update(fields)
        fut: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
        self._json_waiters[(handle, mid)] = fut
        self._note_command(f"request {message}")
        await self._send_frame(handle, json.dumps(obj, separators=(",", ":")).encode())
        try:
            return await asyncio.wait_for(fut, REQUEST_TIMEOUT)
        except TimeoutError as exc:
            self._json_waiters.pop((handle, mid), None)
            raise ViperTimeoutError(f"no response to {message}") from exc

    # ------------------------------------------------------------------ high level
    async def authenticate(self, user_token: str) -> None:
        """Authenticate with an app user token."""
        handle = await self.open_channel("UAUT")
        try:
            resp = await self.request(handle, "access", **{"user-token": user_token})
        finally:
            await self.close_channel(handle)
        code = resp.get("response-code")
        if code != 200:
            raise ViperAuthError(f"authentication failed: code={code} {resp.get('response-string') or resp}", code)

    async def get_configuration(self, addressbooks: str = "all") -> PanelConfig:
        """Fetch the configuration and remember our source address."""
        handle = await self.open_channel("UCFG")
        try:
            resp = await self.request(handle, "get-configuration", addressbooks=addressbooks)
        finally:
            await self.close_channel(handle)
        if resp.get("response-code") != 200:
            raise ViperError(f"get-configuration failed: {resp}")
        config = PanelConfig.from_response(resp)
        try:
            encode_logaddr(config.source)
        except ValueError as exc:
            raise ViperError(f"the panel's address {config.source!r} is not a ViP address") from exc
        self.config = config
        self.source = config.source
        return self.config

    def adopt_configuration(self, config: PanelConfig) -> None:
        """Take a configuration read earlier, so that registering does not have to wait for a new read."""
        self.config = config
        self.source = config.source

    async def server_info(self) -> dict:
        """Return model, firmware and capabilities from the INFO channel."""
        handle = await self.open_channel("INFO")
        try:
            return await self.request(handle, "server-info")
        finally:
            await self.close_channel(handle)

    async def start_ctp(self) -> None:
        """Open the CTPP channel and register for calls."""
        if self.source is None or self.config is None:
            raise ViperError("call get_configuration() first")
        self._ctpp_handle = await self.open_channel("CTPP", encode_logaddr(self.source))
        await self.open_channel("CSPB")
        await self._register()

    async def refresh_registration(self) -> None:
        """Register again on the connection already open.

        The registration is a lease of about an hour. When it lapses the panel
        stops delivering calls but keeps the socket open and answering.
        """
        if self._ctpp_handle is None:
            raise ViperError("CTPP channel is not open")
        await self._register()
        self.refreshes += 1

    async def _register(self) -> None:
        """Run one registration handshake."""
        if self.source is None or self.config is None:
            raise ViperError("call get_configuration() first")
        previous = self._registration
        conn = self._new_connection(destination=self.config.apt_address)
        body = struct.pack(">H", OP_REGISTER) + conn.local_id + encode_logaddr(self.source) + _REGISTER_TAIL
        try:
            await conn.send(body, FLAG_SYN)
            await conn.wait(opcode=OP_REGISTER_RESPONSE)
        except Exception:
            self.release_connection(conn)
            self.registered_at = None
            raise
        # Not before the answer, or the answer itself counts as a renewal.
        conn.persistent = True
        self._registration = conn
        with contextlib.suppress(ViperError):
            await conn.fin()
        if previous is not None and previous is not conn:
            self.release_connection(previous)
        self.registered_at = asyncio.get_running_loop().time()

    def _new_connection(self, *, destination: str, source: str | None = None) -> CtpConnection:
        # Calls we released long enough ago: their ids are free again.
        now = asyncio.get_running_loop().time()
        for old in [conn for conn in self._connections.values() if conn.closing and now >= conn.deadline]:
            self.release_connection(old)
        while True:
            local = struct.pack(">H", secrets.randbelow(0x7FFE) + 1)
            peer = peer_connection_id(local)
            if peer not in self._connections and local not in self._connections:
                break
        conn = CtpConnection(self, local, peer, source=source or self.source or "", destination=destination)
        self._connections[peer] = conn
        return conn

    def release_connection(self, conn: CtpConnection) -> None:
        """Drop a finished connection, unless its id has been handed to another."""
        if self._connections.get(conn.peer_id) is conn:
            del self._connections[conn.peer_id]

    async def open_door(self, target: str, relay: int = 1, *, timeout: float = CTP_TIMEOUT) -> int:
        """Open ``relay`` on ``target``; return the release cause, 0 on success."""
        if not 0 <= relay <= 0xFF:
            raise ValueError("relay must fit in one byte")
        body = struct.pack(">H", OP_OPEN_DOOR) + encode_logaddr(target) + bytes((relay,))
        return await self._fire(target, body, timeout)

    async def open_actuator(self, target: str, module: int, output: int = 1, *, timeout: float = CTP_TIMEOUT) -> int:
        """Fire ``output`` of ``module`` on the actuator at ``target``; return the release cause, 0 on success."""
        if not 0 <= module <= 0xFF or not 0 <= output <= 0xFF:
            raise ValueError("module and output must each fit in one byte")
        body = struct.pack(">HBB", OP_OPEN_ACTUATOR, module, output)
        return await self._fire(target, body, timeout)

    async def _fire(self, target: str, body: bytes, timeout: float) -> int:
        """Send one command on a connection of its own and wait for the release."""
        if self._ctpp_handle is None:
            raise ViperError("CTPP channel is not open")
        conn = self._new_connection(destination=target)
        try:
            await conn.send(body, FLAG_SYN)
            release = await conn.wait(opcode=OP_RELEASE, timeout=timeout)
            await conn.fin()
        finally:
            self.release_connection(conn)
        cause = release.release_cause
        if cause != 0:
            raise ViperRefusedError(cause)
        return 0

    def new_call_connection(self, target: str) -> CtpConnection:
        """Create the connection for an outgoing call."""
        return self._new_connection(destination=target)
