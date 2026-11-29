"""A fake panel speaking enough of the wire protocol for the tests.

It answers channel opens, the JSON channels and registration, and can push an
INVITE, release a call, and drop the connection.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import struct

from custom_components.comelit_vip.viper.ctp import (
    ANSWER,
    CAUSE_BUSY,
    FLAG_DATA,
    FLAG_DATA_FIN,
    FLAG_SYN,
    MEDIUM_AUDIO,
    MEDIUM_STOP,
    MEDIUM_VIDEO,
    OP_CAPABILITIES,
    OP_INVITE,
    OP_MEDIA_REQUEST,
    OP_OPEN_ACTUATOR,
    OP_OPEN_DOOR,
    OP_REGISTER,
    OP_REGISTER_RESPONSE,
    OP_RELEASE,
    OP_SETUP_ACK,
    OP_VOICE_STATUS,
    TAG_ENTRANCE,
    build_ctp_packet,
    encode_logaddr,
    parse_ctp_packet,
    parse_media_request,
    peer_connection_id,
)
from custom_components.comelit_vip.viper.frames import (
    CLOSE_MAGIC,
    CLOSEACK_MAGIC,
    MGMT_HANDLE,
    OPEN_MAGIC,
    OPENACK_MAGIC,
    encode_frame,
    encode_open_ack,
    encode_open_channel,
    parse_header,
    parse_mgmt,
)

APARTMENT = "SB000042"
SUBADDRESS = 2
OUR_ADDRESS = f"{APARTMENT}{SUBADDRESS}"
ENTRANCE = "SB900001"

CONFIGURATION = {
    "viper-client": {"description": "Home Assistant"},
    "vip": {
        "apt-address": APARTMENT,
        "apt-subaddress": SUBADDRESS,
        "user-parameters": {
            "entrance-address-book": [{"id": 0, "name": "Entrance", "apt-address": ENTRANCE}],
            "opendoor-address-book": [
                {"id": 0, "name": "Entrance lock", "apt-address": ENTRANCE, "output-index": 1, "secure-mode": False}
            ],
            "actuator-address-book": [],
        },
    },
}


class FakePanel:
    """One client at a time, like the real panel."""

    def __init__(self) -> None:
        self.host = "127.0.0.1"
        self.port = 0
        # The call setup seen on a 6741W in Kit mode (firmware 2.1.3): its
        # capabilities, an audio request naming a handle of its own, RTP with
        # payload type 99, and video that starts the moment the audio offer
        # arrives, on the handle after the one the client will offer for video.
        self.kit_sequence = False
        self.early_video = 0
        self.panel_handle = 0x8411
        self.call_releases: list[int] = []
        self.release_flags: list[int] = []
        # Seen on a 6741W: after our release of a call of our own it still
        # sends on that call, a request to stop the sound and its own end.
        self.teardown_frames = False
        # Every empty packet from the client: (flags, connection, sequence, acknowledgement).
        self.ack_log: list[tuple[int, bytes, int, int]] = []
        # The ring in progress, and what the client has done with it. Our
        # first sequence number has to be the INVITE's acknowledgement number;
        # anything else is dropped as out of order.
        self.ring_connection: bytes | None = None
        self.ring_expected_sequence = 0xC5
        self.out_of_order = 0
        self.echoed = False
        self.capabilities_received = False
        self.answered = False
        self.hangups = 0
        self.hangup_delay = 0.0
        self.opened_in_call: list[tuple[str, int]] = []
        # Seen on a 6741W (firmware 2.1.3, Kit mode): a door release on a
        # connection of its own during a ring makes the panel close the session.
        self.drop_on_open_during_ring = True
        # Sound, for a ring and for a call the client placed. A 6741W drops a
        # voice status that is not padded, and refuses one after an empty data frame.
        self.voice_on = False
        self.voice_statuses: list[tuple[str, int]] = []
        self.voice_refused = 0
        self.empty_data_frames = 0
        self.audio_handle: int | None = None
        self.audio_stops = 0
        self.tx_handle: int | None = None
        self.talk_frames: list[bytes] = []
        # Added to what ``get-configuration`` returns.
        self.extra_configuration: dict = {}
        # A call that is already ringing when the client registers: its tag.
        # The panel delivers it to the new registration.
        self.ring_on_register: bytes | None = None
        # What the client asked for, in order.
        self.log: list[str] = []
        self.channels: dict[int, str] = {}
        self.ctpp_handle: int | None = None
        self.registrations = 0
        self.acks = 0
        self.calls = 0
        self.answer_call = True
        self.refuse_call_cause: int | None = None
        # A 6741W offers media on every ring, 0.2 s after the INVITE.
        self.offer_media_on_ring = True
        self.call_connection: bytes | None = None
        self.media_handle: int | None = None
        self.media_requests = 0
        self.open_cause = 0
        self.answer_door = True
        self.door_connection: bytes | None = None
        self.releases = 0
        self.registration_connection: bytes | None = None
        self.client_acked: list[int] = []
        self.rtpc_handles: list[int] = []
        self.opened: list[tuple[str, int]] = []
        self.fired: list[tuple[str, int, int]] = []
        self.connections = 0
        self.answer_registration = True
        self.answer_server_info = True
        self.server_infos = 0
        # How long the panel takes to answer ``get-configuration``, which
        # is the slowest step of the handshake on a real panel.
        self.configuration_delay = 0.0
        self.connected = asyncio.Event()
        self._server: asyncio.Server | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._client: asyncio.Task | None = None

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        """Bind on a free port, or on the one used before."""
        self._server = await asyncio.start_server(self._serve, self.host, self.port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def sleep(self) -> None:
        """Leave the network, as a monitor in Building mode does after a call. ``start`` wakes it on the same port."""
        await self.stop()

    async def stop(self) -> None:
        """Drop the client, then close the listener.

        In that order: ``wait_closed`` does not return while a handler still
        holds an open transport.
        """
        client, self._client = self._client, None
        if client is not None and client is not asyncio.current_task():
            client.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await client
        await self.drop()
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None

    async def drop(self) -> None:
        """Close the connection without warning."""
        writer, self._writer = self._writer, None
        self.ctpp_handle = None
        self.connected.clear()
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    # ------------------------------------------------------------------ pushing
    async def ring(
        self,
        *,
        tag: bytes = TAG_ENTRANCE,
        connection: bytes = b"\x77\x0c",  # a 6741W picks ids with the top bit clear
        source_raw: bytes | None = None,
        call_id: bytes = b"\xaa\xbb\xcc\xdd",
    ) -> bytes:
        """Push an INVITE and return the connection id used.

        ``source_raw`` replaces the ten source-address bytes in the trailer.
        """
        body = (
            struct.pack(">H", OP_INVITE)
            + encode_logaddr(ENTRANCE)
            + encode_logaddr(OUR_ADDRESS)
            + b"\x01\x20"
            + call_id
            + encode_logaddr(ENTRANCE)
            + tag
        )
        self.ring_connection = connection
        self._ring_sequence = self.ring_expected_sequence
        self.echoed = self.capabilities_received = self.answered = self.voice_on = False
        self.tx_handle = self.audio_handle = None
        # The acknowledgement field is the sequence number the client has to use first.
        await self._send_ctp(connection, body, FLAG_SYN, source_raw=source_raw, acknowledgement=self.ring_expected_sequence)
        if self.offer_media_on_ring:
            await self._send_ctp(connection, struct.pack(">H", OP_CAPABILITIES) + b"\x50\x03\x3b\x00\x00\x00", FLAG_DATA)
        return connection

    async def knock(self, opcode: int, *, connection: bytes = b"\x82\x22") -> bytes:
        """Open a connection towards the client with an opcode other than INVITE."""
        await self._send_ctp(connection, struct.pack(">H", opcode) + b"\x00" * 30, FLAG_SYN)
        return connection

    async def release(self, connection: bytes, cause: int = 0) -> None:
        """End a call the panel raised."""
        if connection == self.ring_connection:
            self.ring_connection = None
            self.voice_on = False
        await self._send_ctp(connection, struct.pack(">HB", OP_RELEASE, cause), FLAG_DATA)

    async def probe(self, connection: bytes, *, sequence: int = 0x6E, acknowledgement: int = 0x0E) -> None:
        """Send the empty data frame a 6741W uses as a keep-alive probe during a ring."""
        await self._send_ctp(connection, b"", FLAG_DATA, sequence=sequence, acknowledgement=acknowledgement)

    async def push_audio(self, payload: bytes = b"\xd5" * 160, *, sequence: int = 1, timestamp: int = 160) -> None:
        """Send one G.711 A-law packet on the client's audio channel. The panel only does so with the voice on."""
        if not self.voice_on or self.audio_handle is None:
            raise RuntimeError("the panel sends no sound before a voice status")
        header = struct.pack(">BBHII", 0x80, 8, sequence, timestamp, 0x55667788)
        await self._send(self.audio_handle, header + payload)

    async def push_video(
        self,
        payload: bytes = b"\x65\x88",
        *,
        sequence: int = 1,
        timestamp: int = 3000,
        payload_type: int = 96,
        handle: int | None = None,
    ) -> None:
        """Send one RTP packet on the handle the client is listening on, or on ``handle``."""
        handle = self.media_handle if handle is None else handle
        if handle is None:
            raise RuntimeError("the client has not opened its media channels")
        header = struct.pack(">BBHII", 0x80, 0x80 | payload_type, sequence, timestamp, 0x11223344)
        await self._send(handle, header + payload)

    async def renew_registration(self) -> None:
        """Repeat the registration answer; the client should answer with a FIN. A 6741W never does this."""
        if self.registration_connection is None:
            raise RuntimeError("the client has not registered")
        body = struct.pack(">H", OP_REGISTER_RESPONSE) + peer_connection_id(self.registration_connection) + b"\x00" * 12
        await self._send_ctp(self.registration_connection, body, FLAG_DATA)

    async def open_channel_towards_client(self, name: str = "RTPC") -> int:
        """Open a channel from this side, the way the panel opens a media one."""
        handle = 0x5000 + len(self.channels)
        await self._send(MGMT_HANDLE, encode_open_channel(name, handle))
        return handle

    async def end_call(self, cause: int = 0) -> None:
        """Release the call the client placed."""
        if self.call_connection is None:
            raise RuntimeError("no call is up")
        await self.release(self.call_connection, cause)

    # ------------------------------------------------------------------ serving
    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        self._writer = writer
        self.channels = {}
        self.ctpp_handle = None
        self.connected.set()
        self._client = asyncio.current_task()
        try:
            while True:
                header = await reader.readexactly(8)
                length, handle = parse_header(header)
                payload = await reader.readexactly(length) if length else b""
                await self._on_frame(handle, payload)
        except asyncio.IncompleteReadError, ConnectionResetError, OSError:
            pass
        finally:
            self.connected.clear()
            # Close, but do not await it here. A cancelled handler awaiting the
            # close waiter cancels that shared future, and every later
            # ``wait_closed`` on the same writer then raises.
            writer.close()

    async def _on_frame(self, handle: int, payload: bytes) -> None:
        if handle == MGMT_HANDLE:
            magic, channel, name = parse_mgmt(payload)
            if magic == OPEN_MAGIC:
                self.channels[channel] = name or ""
                if name == "CTPP":
                    self.ctpp_handle = channel
                if name == "RTPC":
                    self.rtpc_handles.append(channel)
                    # The client listens for video on the handle after the one
                    # it offers, which is the second RTPC channel it opens.
                    if len(self.rtpc_handles) == 2:
                        self.media_handle = (channel + 1) & 0xFFFF
                await self._send(MGMT_HANDLE, encode_open_ack(channel))
            elif magic == OPENACK_MAGIC:
                self.client_acked.append(channel)
            elif magic == CLOSE_MAGIC:
                self.channels.pop(channel, None)
                await self._send(MGMT_HANDLE, CLOSEACK_MAGIC + struct.pack("<I", 2) + struct.pack("<H", channel))
            return
        if handle == self.ctpp_handle:
            await self._on_ctp(payload)
            return
        if self.tx_handle is not None and handle == self.tx_handle:
            self.talk_frames.append(payload)
            return
        if payload[:1] == b"{":
            await self._on_json(handle, payload)

    async def _on_json(self, handle: int, payload: bytes) -> None:
        request = json.loads(payload)
        message = request.get("message")
        self.log.append(message)
        response: dict[str, object] = {
            "message": message,
            "message-type": "response",
            "message-id": request.get("message-id"),
            "response-code": 200,
            "response-string": "ok",
        }
        if message == "get-configuration":
            if self.configuration_delay:
                await asyncio.sleep(self.configuration_delay)
            response.update(CONFIGURATION)
            response.update(self.extra_configuration)
        elif message == "server-info":
            self.server_infos += 1
            if not self.answer_server_info:
                return
            response.update({"model": "MSVF", "version": "2.1.3"})
        await self._send(handle, json.dumps(response).encode())

    async def _on_ctp(self, payload: bytes) -> None:
        packet = parse_ctp_packet(payload)
        ring = self.ring_connection is not None and packet.connection == peer_connection_id(self.ring_connection)
        if not packet.body and packet.flags == FLAG_DATA:
            # After this frame a 6741W refuses a voice status.
            self.empty_data_frames += 1
            return
        if packet.body and ring:
            await self._on_ring_frame(packet, len(payload))
            return
        if not packet.body:
            # An ack or a FIN; counted so tests can see the client answered.
            self.acks += 1
            self.ack_log.append((packet.flags, packet.connection, packet.sequence, packet.acknowledgement))
            return
        if packet.opcode == OP_REGISTER:
            self.registrations += 1
            if not self.answer_registration:
                return
            self.registration_connection = peer_connection_id(packet.connection)
            self.log.append("register")
            body = struct.pack(">H", OP_REGISTER_RESPONSE) + packet.connection + b"\x00" * 12
            await self._send_ctp(self.registration_connection, body, FLAG_DATA)
            if self.ring_on_register is not None:
                tag, self.ring_on_register = self.ring_on_register, None
                await self.ring(tag=tag)
            return
        if packet.opcode == OP_RELEASE:
            self.releases += 1
            self.call_releases.append(packet.body[2] if len(packet.body) > 2 else -1)
            self.release_flags.append(packet.flags)
            if self.teardown_frames:
                answer = peer_connection_id(packet.connection)
                stop = struct.pack(">HBB", OP_MEDIA_REQUEST, MEDIUM_AUDIO | MEDIUM_STOP, 2) + b"\x00" * 6
                await self._send_ctp(answer, stop, FLAG_DATA, sequence=0x21, acknowledgement=(packet.sequence + 1) & 0xFF)
                end = struct.pack(">HB", OP_RELEASE, 0)
                await self._send_ctp(answer, end, FLAG_DATA_FIN, sequence=0x22, acknowledgement=(packet.sequence + 1) & 0xFF)
            return
        if packet.opcode in (OP_OPEN_DOOR, OP_OPEN_ACTUATOR) and self.ring_connection and self.drop_on_open_during_ring:
            await self.drop()
            return
        if packet.opcode in (OP_OPEN_DOOR, OP_OPEN_ACTUATOR):
            if packet.opcode == OP_OPEN_ACTUATOR:
                self.fired.append((packet.destination, packet.body[2], packet.body[3]))
            else:
                self.opened.append((packet.destination, packet.body[-1]))
            self.door_connection = peer_connection_id(packet.connection)
            if not self.answer_door:
                return
            await self._send_ctp(
                peer_connection_id(packet.connection), struct.pack(">HB", OP_RELEASE, self.open_cause), FLAG_DATA
            )
            return
        await self._on_call(packet, len(payload))

    async def _on_ring_frame(self, packet, size: int) -> None:
        """Play the panel's half of a ring the client takes part in."""
        connection = self.ring_connection
        assert connection is not None
        if packet.sequence != self._ring_sequence:
            # Acknowledged on the wire, then dropped as out of order.
            self.out_of_order += 1
            return
        self._ring_sequence = (self._ring_sequence + 1) & 0xFF
        if packet.opcode == OP_INVITE:
            self.echoed = True
        elif packet.opcode == OP_CAPABILITIES:
            self.capabilities_received = True
        elif packet.opcode == OP_SETUP_ACK:
            if not (self.echoed and self.capabilities_received) or packet.body != ANSWER:
                return
            self.answered = True
            await self._send_ctp(connection, ANSWER, FLAG_DATA)
            # Right after the answer the panel opens a media channel of its
            # own and names it; the client's sound goes there.
            await self._name_tx_handle(connection)
        elif packet.opcode == OP_OPEN_DOOR:
            if not self.answered:
                await self._send_ctp(connection, struct.pack(">HB", OP_RELEASE, CAUSE_BUSY), FLAG_DATA)
                return
            self.opened_in_call.append((packet.body[2:12].rstrip(b"\x00").decode(), packet.body[-1]))
        elif packet.opcode == OP_RELEASE:
            self.hangups += 1
            if not self.answered:
                await self._send_ctp(connection, struct.pack(">HB", OP_RELEASE, CAUSE_BUSY), FLAG_DATA)
                return
            await asyncio.sleep(self.hangup_delay)  # a real panel takes a moment to let go of a call
            self.ring_connection = None
            self.voice_on = False
            await self._send_ctp(connection, struct.pack(">HB", OP_RELEASE, 0), FLAG_DATA_FIN)
        else:
            await self._on_media_frame(packet, size)

    async def _name_tx_handle(self, connection: bytes) -> None:
        """Open a media channel towards the client and name it in an audio request."""
        if self.tx_handle is None:
            self.tx_handle = await self.open_channel_towards_client("RTPC")
        body = struct.pack(">HBB", OP_MEDIA_REQUEST, MEDIUM_AUDIO, 2) + b"\x00" * 4 + struct.pack("<H", self.tx_handle)
        await self._send_ctp(connection, body, FLAG_DATA)

    async def _on_media_frame(self, packet, size: int) -> bool:
        """Handle a media request or a voice status on a ring. Returns whether the frame was one."""
        if packet.opcode == OP_VOICE_STATUS:
            if size != 8 + 16 + 24 or self.empty_data_frames:
                self.voice_refused += 1
                return True
            flag = packet.body[12]
            self.voice_statuses.append((packet.body[2:12].rstrip(b"\x00").decode(), flag))
            self.voice_on = bool(flag)
            return True
        request = parse_media_request(packet.body)
        if request is None:
            return False
        medium, handle = request
        self.media_requests += 1
        if medium == MEDIUM_AUDIO:
            self.audio_handle = handle
        elif medium == MEDIUM_AUDIO | MEDIUM_STOP:
            self.audio_stops += 1
            self.voice_on = False
        elif medium == MEDIUM_VIDEO:
            self.media_handle = (handle + 1) & 0xFFFF
        return True

    async def _on_call(self, packet, size: int = 0) -> None:
        """Play the panel's half of an outgoing video call, answering on the peer of the client's connection."""
        answer = peer_connection_id(packet.connection)
        if packet.opcode == OP_INVITE:
            self.calls += 1
            if self.refuse_call_cause is not None:
                await self._send_ctp(answer, b"", 0)
                await self._send_ctp(answer, struct.pack(">HB", OP_RELEASE, self.refuse_call_cause), FLAG_DATA)
                return
            if not self.answer_call:
                return
            self.call_connection = answer
            self.media_requests = 0
            self.voice_on = False
            self.audio_handle = self.tx_handle = None
            await self._send_ctp(answer, struct.pack(">H", OP_INVITE) + b"\x00" * 30, FLAG_DATA)
            return
        if packet.opcode == OP_CAPABILITIES:
            caps = bytes.fromhex("50033b000000") if self.kit_sequence else b"\x00" * 6
            await self._send_ctp(answer, struct.pack(">H", OP_CAPABILITIES) + caps, FLAG_DATA)
            await self._send_ctp(answer, struct.pack(">H", OP_SETUP_ACK) + b"\x00" * 6, FLAG_DATA)
            return
        if packet.opcode == OP_VOICE_STATUS:
            # The talk key of a call the client placed: same frame, same rules as on a ring.
            await self._on_media_frame(packet, size)
            return
        if packet.opcode == OP_MEDIA_REQUEST:
            self.media_requests += 1
            request = parse_media_request(packet.body)
            if request is not None and request[0] == MEDIUM_AUDIO:
                self.audio_handle = request[1]
            elif request is not None and request[0] == MEDIUM_AUDIO | MEDIUM_STOP:
                self.audio_stops += 1
                self.voice_on = False
            # Only the audio offer (the first) is answered; the client expects no answer to the video one.
            if self.media_requests == 1:
                if not self.kit_sequence:
                    await self._send_ctp(answer, struct.pack(">H", OP_MEDIA_REQUEST) + b"\x00" * 6, FLAG_DATA)
                    return
                # The video goes to the handle two after the audio one: the
                # client opens its video channel right after its audio channel.
                audio = struct.unpack_from("<H", packet.body, 8)[0]
                self.media_handle = (audio + 2) & 0xFFFF
                for number in range(self.early_video):
                    await self.push_video(b"\x67early" if number == 0 else b"\x65early", sequence=number, payload_type=99)
                body = bytes.fromhex("0011180200000000") + struct.pack("<H", self.panel_handle)
                self.tx_handle = self.panel_handle  # where the client's sound has to go
                self.panel_handle += 1
                await self._send_ctp(answer, body, FLAG_DATA)

    # ------------------------------------------------------------------ writing
    async def _send_ctp(
        self,
        connection: bytes,
        body: bytes,
        flags: int,
        *,
        source_raw: bytes | None = None,
        sequence: int = 1,
        acknowledgement: int = 1,
    ) -> None:
        if self.ctpp_handle is None:
            raise RuntimeError("the client has not opened CTPP")
        packet = build_ctp_packet(
            flags=flags,
            connection=connection,
            sequence=sequence,
            acknowledgement=acknowledgement,
            body=body,
            source=ENTRANCE,
            destination=OUR_ADDRESS,
        )
        if source_raw is not None:
            if len(source_raw) != 10:
                raise ValueError("a source address is ten bytes")
            # Trailer layout: marker, source, destination.
            packet = packet[:-20] + source_raw + packet[-10:]
        await self._send(self.ctpp_handle, packet)

    async def _send(self, handle: int, payload: bytes) -> None:
        writer = self._writer
        if writer is None or writer.is_closing():
            return
        writer.write(encode_frame(handle, payload))
        with contextlib.suppress(ConnectionError, OSError):
            await writer.drain()


async def until(ready, passes: int = 400) -> None:
    """Poll with a real delay: ``sleep(0)`` need not poll sockets."""
    for _ in range(passes):
        if ready():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("it never happened")
