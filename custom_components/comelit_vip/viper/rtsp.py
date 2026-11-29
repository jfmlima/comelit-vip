"""RTSP server that re-serves the panel's video and sound.

Three tracks. Track 0 is the H.264 video. Track 1 is the sound of the entrance,
G.711 A-law. Track 2 is a backchannel for the viewer's microphone, offered
only to a client that asks for it with the ONVIF header
``Require: www.onvif.org/ver20/backchannel``, as go2rtc does. The SDP rules
for the backchannel (a second audio media, marked sendonly, never offered
unasked) are described in mnestrud/comelit-man docs/PROTOCOL.md section 11.2.

RTSP server that re-serves the panel's video.

Video only exists inside a call, so the first client starts one and the last
to leave ends it. Payload type, sequence and SSRC are rewritten so a client
survives a call restarting. Binds loopback by default; a DESCRIBE starts a
call on the panel.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import secrets
import struct
from collections import deque
from collections.abc import Awaitable, Callable, Sequence

from .call import VideoCall
from .h264 import NAL_IDR, nal_units, starts_key_frame
from .rtp import NAL_PPS, NAL_SPS, RtpPacket, parse_rtp_packet
from .tasks import end_task

_LOGGER = logging.getLogger(__name__)

RTSP_VERSION = "RTSP/1.0"
SERVER_NAME = "comelit-vip"
PAYLOAD_TYPE = 96
CLOCK_RATE = 90000
AUDIO_PAYLOAD_TYPE = 8  # G.711 A-law, a static payload type
AUDIO_CLOCK_RATE = 8000
BACKCHANNEL_REQUIRE = "www.onvif.org/ver20/backchannel"
TRACK_VIDEO, TRACK_AUDIO, TRACK_BACKCHANNEL = 0, 1, 2
DEFAULT_PATH = "comelit"
DEFAULT_HOST = "127.0.0.1"
EXPOSED_HOST = "0.0.0.0"
IDLE_GRACE = 2.0

MAX_LINE = 4096
MAX_HEADERS = 32
MAX_HEADER_BYTES = 8192
MAX_BODY = 8192
REQUEST_TIMEOUT = 15.0
# Loopback clients are exempt: the snapshot and clip ffmpeg pull from here.
MAX_REMOTE_CLIENTS = 4
MAX_WRITE_BUFFER = 1 << 20
# Timestamp gap between one call's last packet and the next call's first.
RESTART_GAP = CLOCK_RATE // 10
AUDIO_RESTART_GAP = AUDIO_CLOCK_RATE // 10

# The bus is shared with the other flats, and a call holds it. What a viewer
# may cost: this many restarts of a call that ended, and this many seconds of
# call per minute. A call that fails, or brings no video, starts a cool-down
# that doubles each time, so that nothing here can loop.
MAX_RESTARTS = 2
CALL_BUDGET = 45.0
BUDGET_WINDOW = 60.0
COOLDOWN = 30.0
COOLDOWN_MAX = 600.0
REFUSAL_LOG_INTERVAL = 60.0

CallFactory = Callable[[str], Awaitable[VideoCall]]


class BusGuard:
    """Limits how much of the shared bus the relay's calls may take."""

    def __init__(self, logger: logging.Logger | None = None) -> None:
        self.log = logger or _LOGGER
        self.restarts = MAX_RESTARTS
        self.budget = CALL_BUDGET
        self.trips = 0
        self.last_trip = ""
        self.blocked_until = 0.0
        self.calls = 0
        self.call_seconds = 0.0
        self.on_trip: Callable[[], None] | None = None
        self._strikes = 0
        self._recent: deque[tuple[float, float]] = deque()

    def used(self, now: float) -> float:
        """Return the seconds of call within the last window."""
        while self._recent and self._recent[0][1] <= now - BUDGET_WINDOW:
            self._recent.popleft()
        return sum(end - max(start, now - BUDGET_WINDOW) for start, end in self._recent)

    def remaining(self, now: float) -> float:
        """Return the seconds of call still allowed now."""
        return max(0.0, self.budget - self.used(now))

    def tripped(self, now: float) -> bool:
        """Return whether calls are refused for now."""
        return now < self.blocked_until

    def refusal(self, now: float) -> str | None:
        """Return why a call may not start now, or None if it may."""
        if self.tripped(now):
            return f"bus guard: {self.last_trip}; no call for another {self.blocked_until - now:.0f} s"
        if self.remaining(now) <= 0:
            return f"bus guard: {self.budget:.0f} s of call per minute are used up"
        return None

    def record(self, start: float, end: float, *, good: bool) -> None:
        """Count a call that is over. A good one, with video, ends the row of failures."""
        self.calls += 1
        self.call_seconds += end - start
        self._recent.append((start, end))
        if good:
            self._strikes = 0

    def trip(self, now: float, reason: str) -> None:
        """Refuse calls for a while; twice as long as the last time in a row."""
        self._strikes += 1
        cooldown = min(COOLDOWN * 2 ** min(self._strikes - 1, 10), COOLDOWN_MAX)
        self.blocked_until = now + cooldown
        self.trips += 1
        self.last_trip = reason
        self.log.warning("bus guard tripped: %s. No call to the entrance for %.0f s", reason, cooldown)
        if self.on_trip is not None:
            self.on_trip()


class RelayBusyError(Exception):
    """A call is already up towards another entrance."""


class RelayClosedError(Exception):
    """The relay may not place a call now. Not a failure: the answer is 503, without a word."""


class RtspError(Exception):
    """A request that will be answered with a status and then dropped."""

    def __init__(self, code: int, reason: str) -> None:
        super().__init__(f"{code} {reason}")
        self.code = code
        self.reason = reason


class _Client:
    """One connected RTSP client."""

    def __init__(self, writer: asyncio.StreamWriter, session_id: str) -> None:
        self.writer = writer
        self.session_id = session_id
        self.interleaved: tuple[int, int] = (0, 1)
        self.playing = False
        self.gone = False
        self.sequence = secrets.randbelow(0x10000)
        self.ssrc = secrets.randbits(32)
        self.timestamp_offset: int | None = None
        self.last_output = 0
        self.generation = -1
        # The sound track and the backchannel, if the client set them up.
        self.audio_channel: int | None = None
        self.back_channel: int | None = None
        self.audio_sequence = secrets.randbelow(0x10000)
        self.audio_ssrc = secrets.randbits(32)
        self.audio_offset: int | None = None
        self.audio_last = 0
        self.audio_generation = -1
        # A viewer gets video from a key frame on; what comes before one cannot be decoded.
        self.needs_key = True

    @property
    def local(self) -> bool:
        """Return whether this client is on the loopback interface."""
        peer = self.writer.get_extra_info("peername")
        return bool(peer) and str(peer[0]) in ("127.0.0.1", "::1")

    @property
    def backed_up(self) -> bool:
        """Return whether this client has stopped reading what it asked for."""
        transport = self.writer.transport
        return transport is not None and transport.get_write_buffer_size() > MAX_WRITE_BUFFER

    def rtp_frame(self, packet: RtpPacket, generation: int) -> bytes:
        """Rewrite a packet for this client and wrap it for interleaved TCP.

        Each call from the panel starts its timestamps from an unrelated base,
        so they are rebased onto the client's own clock across restarts.
        """
        if self.timestamp_offset is None:
            self.generation = generation
            self.timestamp_offset = packet.timestamp
        elif generation != self.generation:
            self.generation = generation
            self.timestamp_offset = (packet.timestamp - self.last_output - RESTART_GAP) & 0xFFFFFFFF
        timestamp = (packet.timestamp - self.timestamp_offset) & 0xFFFFFFFF
        self.last_output = timestamp
        header = struct.pack(
            ">BBHII",
            0x80,
            (0x80 if packet.marker else 0x00) | PAYLOAD_TYPE,
            self.sequence & 0xFFFF,
            timestamp,
            self.ssrc,
        )
        self.sequence = (self.sequence + 1) & 0xFFFF
        rtp = header + packet.payload
        return b"$" + bytes((self.interleaved[0],)) + struct.pack(">H", len(rtp)) + rtp

    def audio_frame(self, packet: RtpPacket, generation: int) -> bytes:
        """Rewrite a sound packet for this client, on its own clock across calls."""
        if self.audio_offset is None:
            self.audio_generation = generation
            self.audio_offset = packet.timestamp
        elif generation != self.audio_generation:
            self.audio_generation = generation
            self.audio_offset = (packet.timestamp - self.audio_last - AUDIO_RESTART_GAP) & 0xFFFFFFFF
        timestamp = (packet.timestamp - self.audio_offset) & 0xFFFFFFFF
        self.audio_last = timestamp
        header = struct.pack(
            ">BBHII",
            0x80,
            (0x80 if packet.marker else 0x00) | AUDIO_PAYLOAD_TYPE,
            self.audio_sequence,
            timestamp,
            self.audio_ssrc,
        )
        self.audio_sequence = (self.audio_sequence + 1) & 0xFFFF
        rtp = header + packet.payload
        return b"$" + bytes((self.audio_channel or 0,)) + struct.pack(">H", len(rtp)) + rtp


class _Episode:
    """One serving episode: from the first request to the last viewer gone."""

    def __init__(self, target: str) -> None:
        self.target = target
        self.task: asyncio.Task | None = None
        self.call: VideoCall | None = None
        self.ready = asyncio.Event()
        self.failure: Exception | None = None
        self.frames = 0


class RtspRelay:
    """Serve ``rtsp://<host>:<port>/<path>`` from on-demand ViP video calls."""

    def __init__(
        self,
        call_factory: CallFactory,
        *,
        targets: Sequence[str] = ("",),
        host: str = DEFAULT_HOST,
        port: int = 8554,
        path: str = DEFAULT_PATH,
        logger: logging.Logger | None = None,
    ) -> None:
        """Serve ``targets``: the first at the bare path, the rest at ``<path>/<address>``."""
        if not targets:
            raise ValueError("a relay needs at least one target")
        self._call_factory = call_factory
        self.targets = tuple(targets)
        self.host = host
        self.port = port
        self.path = path.strip("/")
        self.log = logger or _LOGGER
        self._server: asyncio.Server | None = None
        self._clients: set[_Client] = set()
        self._sessions: set[asyncio.Task] = set()
        self._episode: _Episode | None = None
        self._idle = asyncio.Event()
        self._lock = asyncio.Lock()
        # Parameter sets per entrance, for the SDP.
        self._sps: dict[str, bytes] = {}
        self._pps: dict[str, bytes] = {}
        self._generation = 0
        self.guard = BusGuard(self.log)
        # Says whether a call towards a target is free of charge for the bus:
        # one that joins a ring holds nothing the ring does not hold already.
        self.guard_exempt: Callable[[str], bool] | None = None
        # Says whether a call that could not be placed is no fault of the bus, so that it is no strike.
        self.busy_forgiven: Callable[[Exception], bool] | None = None
        self._refusal_logged = -REFUSAL_LOG_INTERVAL
        self.talk_packets = 0
        self.waiting_for_key = 0  # video packets not sent to a viewer that had no key frame yet
        # Somebody uses the call without an RTSP connection, for example to say something.
        self.holds = 0

    @property
    def viewers(self) -> int:
        """Return how many clients are playing, plus those who hold the call without being a client."""
        return sum(1 for client in self._clients if client.playing) + self.holds

    # ------------------------------------------------------------------ server
    async def start(self) -> str:
        """Bind the listener and return the stream URL."""
        self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
        self.log.info("RTSP relay listening on %s:%s/%s", self.host, self.port, self.path)
        return self.url()

    def url(self, host: str | None = None, target: str | None = None) -> str:
        """Return the URL for the default target or a named one."""
        path = self.path if target is None or target == self.targets[0] else f"{self.path}/{target}"
        return f"rtsp://{host or self.host}:{self.port}/{path}"

    @property
    def serving(self) -> str | None:
        """Return the entrance a live call is towards, if there is one."""
        episode = self._live()
        return episode.target if episode is not None else None

    async def stop(self) -> None:
        """Close the listener, drop clients and end any call.

        Clients are closed before ``wait_closed``, which blocks while any
        handler still holds a transport.
        """
        if self._server is not None:
            self._server.close()
            # Reaches connections whose handler task has not started yet.
            self._server.close_clients()
        sessions = [task for task in self._sessions if task is not asyncio.current_task()]
        self._sessions.clear()
        for task in sessions:
            await end_task(task)
        for client in list(self._clients):
            with contextlib.suppress(Exception):
                client.writer.close()
        self._clients.clear()
        if self._server is not None:
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        await self.abandon_call()

    # ------------------------------------------------------------------ media
    #
    # One task owns each call: `_serve` dials, pumps, redials when the panel
    # hangs up, and closes. Requests only start or join an episode; `_drop`
    # only reports that a client left.
    async def _ensure_call(self, target: str | None = None) -> None:
        """Start or join the episode towards ``target``; raise if it cannot serve.

        The panel allows one call, so a live episode towards another entrance
        raises ``RelayBusyError`` rather than being joined.
        """
        target = self.targets[0] if target is None else target
        async with self._lock:
            episode = self._live()
            if episode is not None and episode.target != target:
                raise RelayBusyError(f"a call towards {episode.target} is up; {target} must wait")
            if episode is None:
                episode = _Episode(target)
                episode.task = asyncio.create_task(self._serve(episode), name="comelit_vip.rtsp_call")
                self._episode = episode
        await episode.ready.wait()
        if episode.failure is not None:
            raise episode.failure

    async def prepare(self, target: str | None = None) -> None:
        """Dial ``target`` ahead of a client, so a refusal is reported in words rather than as an RTSP 503."""
        await self._ensure_call(target)

    def _live(self) -> _Episode | None:
        """Return the episode being served, if its owner is still running."""
        episode = self._episode
        if episode is None or episode.task is None or episode.task.done():
            return None
        return episode

    async def end_session(self) -> None:
        """End the call and disconnect its viewers, so that none waits on a stream that is over."""
        await self.abandon_call()
        for client in list(self._clients):
            if client.playing:
                self._drop(client)

    async def abandon_call(self) -> None:
        """End the episode, however far along it is."""
        episode = self._episode
        if episode is not None and episode.task is not None:
            await end_task(episode.task)

    async def _serve(self, episode: _Episode) -> None:
        """Own the episode's calls, from the first dial to the last viewer gone.

        Every dial passes the bus guard. A call that ends by itself is
        restarted only if it brought video, and only so often; otherwise the
        viewers are dropped. Nothing here dials in a loop.
        """
        loop = asyncio.get_running_loop()
        dialled = False
        restarts = 0
        failed = False
        try:
            while True:
                exempt = self.guard_exempt is not None and self.guard_exempt(episode.target)
                refusal = None if exempt else self.guard.refusal(loop.time())
                if refusal is not None:
                    if not dialled:
                        episode.failure = RelayBusyError(refusal)
                    else:
                        self.log.warning("not restarting the video call towards %s: %s", episode.target, refusal)
                    failed = True
                    return
                self.log.debug("starting video call towards %s for %d client(s)", episode.target, len(self._clients))
                try:
                    call = await self._call_factory(episode.target)
                except asyncio.CancelledError:
                    raise
                except RelayClosedError as err:
                    if not dialled:
                        episode.failure = err
                    failed = True
                    return
                except Exception as err:
                    if not dialled:
                        episode.failure = err
                    else:
                        self.log.warning("could not restart the video call towards %s: %s", episode.target, err)
                    failed = True
                    # Refused because the panel is still ending our last call: not a strike.
                    forgiven = self.busy_forgiven is not None and self.busy_forgiven(err)
                    if not exempt and not forgiven:
                        self.guard.trip(loop.time(), f"the call towards {episode.target} could not be placed ({err})")
                    return
                finally:
                    dialled = True
                    episode.ready.set()
                episode.call = call
                episode.frames = 0
                self._generation += 1
                started = loop.time()
                outcome = await self._relay_call(call, episode, None if exempt else self.guard.remaining(started))
                ended = loop.time()
                # Shielded, and the call kept until it is closed: a stop that
                # comes right now must not leave the call half closed.
                with contextlib.suppress(Exception):
                    await asyncio.shield(call.close())
                episode.call = None
                if not exempt:
                    self.guard.record(started, ended, good=episode.frames > 0)
                if outcome == "left" or self.viewers == 0:
                    return
                failed = True
                reason = getattr(call, "end_reason", "") or "the call ended"
                # A ring that is still up may be joined again: after an answer
                # the preview gives way to the call with sound.
                again = self.guard_exempt is not None and self.guard_exempt(episode.target)
                if episode.frames == 0 and not again:
                    if not exempt:
                        self.guard.trip(ended, f"the call towards {episode.target} brought no video ({reason})")
                    return
                if outcome == "budget":
                    self.guard.trip(ended, f"{self.guard.budget:.0f} s of call per minute are used up")
                    return
                if restarts >= self.guard.restarts:
                    self.guard.trip(ended, f"the call towards {episode.target} ended {restarts + 1} times for one viewer")
                    return
                failed = False
                restarts += 1
                self.log.debug("video call ended (%s); restart %d for %d viewer(s)", reason, restarts, self.viewers)
        finally:
            episode.ready.set()
            if episode.call is not None:
                # Shielded: this task is usually being cancelled here, and a
                # close cut short would leave the call, and the bus, held.
                call, episode.call = episode.call, None
                with contextlib.suppress(Exception):
                    await asyncio.shield(call.close())
            if self._episode is episode:
                self._episode = None
            if failed:
                # A viewer left connected would wait on a stream that is over.
                for client in list(self._clients):
                    if client.playing:
                        self._drop(client)

    async def _relay_call(self, call: VideoCall, episode: _Episode, budget: float | None) -> str:
        """Relay one call until it ends, the clients leave, or its time on the bus is used up.

        Returns ``"left"``, ``"ended"`` or ``"budget"``.
        """
        pump = asyncio.create_task(self._pump(call, episode), name="comelit_vip.rtsp_pump")
        idle = asyncio.create_task(self._wait_idle(), name="comelit_vip.rtsp_idle")
        try:
            done, _ = await asyncio.wait({pump, idle}, timeout=budget, return_when=asyncio.FIRST_COMPLETED)
        finally:
            # Cancel both before awaiting either: awaiting the first can raise
            # this task's own cancellation, and the second must not outlive it.
            pump.cancel()
            idle.cancel()
            await end_task(pump)
            await end_task(idle)
        if idle in done:
            return "left"
        return "ended" if pump in done else "budget"

    async def _pump(self, call: VideoCall, episode: _Episode) -> None:
        """Move packets to the playing clients until the call ends."""
        try:
            async for packet in call.packets():
                if packet.payload_type != AUDIO_PAYLOAD_TYPE:
                    episode.frames += 1
                    self._remember_parameter_sets(episode.target, packet)
                self._fan_out(packet)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.log.exception("video relay failed")

    async def _wait_idle(self) -> None:
        """Return once the clients have been gone for ``IDLE_GRACE``."""
        while True:
            self._idle.clear()
            if self._clients:
                await self._idle.wait()
            await asyncio.sleep(IDLE_GRACE)
            if self.viewers == 0:
                return

    def _fan_out(self, packet: RtpPacket) -> None:
        """Write one packet to every playing client, dropping any that fail."""
        dead = []
        for client in self._clients:
            if not client.playing:
                continue
            if client.backed_up:
                self.log.warning("an RTSP client stopped reading; dropping it")
                dead.append(client)

                continue
            try:
                if packet.payload_type != AUDIO_PAYLOAD_TYPE:
                    if client.needs_key or client.generation != self._generation:
                        if not starts_key_frame(packet.payload):
                            self.waiting_for_key += 1
                            continue
                        client.needs_key = False
                        self._send_parameter_sets(client, packet)
                    client.writer.write(client.rtp_frame(packet, self._generation))
                elif client.audio_channel is not None:
                    client.writer.write(client.audio_frame(packet, self._generation))
            except Exception:
                dead.append(client)
        for client in dead:
            self._drop(client)

    def _send_parameter_sets(self, client: _Client, packet: RtpPacket) -> None:
        """Give a viewer that starts at an IDR picture the parameter sets first, if the picture does not bring them."""
        kinds = {kind for kind, _first, _unit in nal_units(packet.payload)}
        episode = self._live()
        if NAL_IDR not in kinds or NAL_SPS in kinds or episode is None:
            return
        for unit in (self._sps.get(episode.target), self._pps.get(episode.target)):
            if unit:
                parameters = RtpPacket(False, packet.payload_type, 0, packet.timestamp, packet.ssrc, unit)
                client.writer.write(client.rtp_frame(parameters, self._generation))

    def _remember_parameter_sets(self, target: str, packet: RtpPacket) -> None:
        for kind, first, unit in nal_units(packet.payload):
            if kind == NAL_SPS and first:
                self._sps[target] = unit
            elif kind == NAL_PPS and first:
                self._pps[target] = unit

    # ------------------------------------------------------------------ RTSP
    def _sdp(self, target: str, backchannel: bool = False, audio: bool | None = None) -> str:
        """Describe the stream.

        The sound track is offered to a client that asked for the backchannel,
        and to any client while the call has its sound open. A client that
        only wants a picture is not offered a track that stays silent: ffmpeg
        waits five seconds for it, and those are seconds of a call.
        """
        audio = backchannel if audio is None else audio or backchannel
        lines = [
            "v=0",
            "o=- 0 0 IN IP4 0.0.0.0",
            "s=Comelit ViP entrance",
            "c=IN IP4 0.0.0.0",
            "t=0 0",
            f"m=video 0 RTP/AVP {PAYLOAD_TYPE}",
            f"a=rtpmap:{PAYLOAD_TYPE} H264/{CLOCK_RATE}",
        ]
        fmtp = f"a=fmtp:{PAYLOAD_TYPE} packetization-mode=1"
        sps, pps = self._sps.get(target), self._pps.get(target)
        if sps and pps:
            fmtp += f";profile-level-id={sps[1:4].hex()};sprop-parameter-sets={_sdp_escape(sps)},{_sdp_escape(pps)}"
        lines.append(fmtp)
        lines.append(f"a=control:trackID={TRACK_VIDEO}")
        # The entrance's sound. No direction attribute: one would be read from
        # the client's side, and "sendonly" would make this a microphone.
        if audio:
            lines += [
                f"m=audio 0 RTP/AVP {AUDIO_PAYLOAD_TYPE}",
                f"a=rtpmap:{AUDIO_PAYLOAD_TYPE} PCMA/{AUDIO_CLOCK_RATE}",
                f"a=control:trackID={TRACK_AUDIO}",
            ]
        if backchannel:
            # Only for a client that asked: unasked, a second audio media with
            # the same payload type breaks a client's track mapping.
            lines += [
                f"m=audio 0 RTP/AVP {AUDIO_PAYLOAD_TYPE}",
                f"a=rtpmap:{AUDIO_PAYLOAD_TYPE} PCMA/{AUDIO_CLOCK_RATE}",
                f"a=control:trackID={TRACK_BACKCHANNEL}",
                "a=sendonly",
            ]
        return "\r\n".join(lines) + "\r\n"

    def _sound_open(self) -> bool:
        """Return whether the live call has its sound open."""
        episode = self._live()
        return episode is not None and bool(getattr(episode.call, "voice", False))

    def _on_backchannel(self, client: _Client, channel: int, data: bytes) -> None:
        """Take a microphone packet from a client and hand its sound to the call."""
        if channel != client.back_channel:
            return  # RTCP, or a channel that is not a microphone
        try:
            packet = parse_rtp_packet(data)
        except ValueError:
            return
        if packet.payload_type != AUDIO_PAYLOAD_TYPE:
            return
        episode = self._live()
        talk = getattr(episode.call, "talk", None) if episode is not None and episode.call is not None else None
        if talk is not None:
            self.talk_packets += 1
            talk(packet.payload)

    def _drop(self, client: _Client) -> None:
        self._clients.discard(client)
        client.playing = False
        client.gone = True
        with contextlib.suppress(Exception):
            client.writer.close()
        if self.viewers == 0:
            self._idle.set()

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        client = _Client(writer, secrets.token_hex(4))
        if not self._admit(client):
            self.log.warning("refusing an RTSP client from %s: too many already connected", peer)
            with contextlib.suppress(Exception):
                await self._reply(writer, 503, "Service Unavailable", "0")
            writer.close()
            return
        task = asyncio.current_task()
        if task is not None:
            self._sessions.add(task)
        self._clients.add(client)
        self.log.debug("RTSP client connected: %s", peer)
        try:
            while True:
                first = await reader.read(1)
                if first == b"$":
                    # Interleaved binary from the client: its microphone, or RTCP.
                    header = await reader.readexactly(3)
                    data = await reader.readexactly(struct.unpack(">H", header[1:])[0])
                    self._on_backchannel(client, header[0], data)
                    continue
                request = await self._read_request(reader, first)
                if request is None:
                    break
                await self._handle_request(client, request, writer)
                if client.gone:
                    break
        except RtspError as err:
            self.log.debug("bad RTSP request from %s: %s", peer, err)
            with contextlib.suppress(Exception):
                await self._reply(writer, err.code, err.reason, "0")
        except TimeoutError, asyncio.IncompleteReadError, ConnectionResetError, OSError, ValueError:
            pass
        finally:
            self.log.debug("RTSP client gone: %s", peer)
            self._drop(client)
            if task is not None:
                self._sessions.discard(task)

    def _admit(self, client: _Client) -> bool:
        """Return whether there is room for one more client."""
        if client.local:
            return True
        return sum(1 for other in self._clients if not other.local) < MAX_REMOTE_CLIENTS

    @staticmethod
    async def _read_request(reader: asyncio.StreamReader, first: bytes = b"") -> tuple[str, str, dict[str, str]] | None:
        """Read one request.

        No deadline on the first line, since a playing client is silent for
        minutes; a deadline on the rest.
        """
        if first == b"":
            line = await reader.readline()
        else:
            line = first + (b"" if first == b"\n" else await reader.readline())
        if not line:
            return None
        if len(line) > MAX_LINE:
            raise RtspError(414, "Request-URI Too Long")
        parts = line.decode("ascii", "replace").strip().split()
        if len(parts) < 2:
            return None
        method, url = parts[0], parts[1]
        headers: dict[str, str] = {}
        async with asyncio.timeout(REQUEST_TIMEOUT):
            size = 0
            while True:
                header = await reader.readline()
                if not header or header in (b"\r\n", b"\n"):
                    break
                size += len(header)
                if len(headers) >= MAX_HEADERS or size > MAX_HEADER_BYTES:
                    raise RtspError(431, "Request Header Fields Too Large")
                name, _, value = header.decode("ascii", "replace").partition(":")
                headers[name.strip().lower()] = value.strip()
            length = _content_length(headers)
            if length:
                await reader.readexactly(length)
        return method.upper(), url, headers

    async def _reply(
        self,
        writer: asyncio.StreamWriter,
        code: int,
        reason: str,
        cseq: str,
        headers: dict[str, str] | None = None,
        body: str = "",
    ) -> None:
        lines = [f"{RTSP_VERSION} {code} {reason}", f"CSeq: {cseq}", f"Server: {SERVER_NAME}"]
        for name, value in (headers or {}).items():
            lines.append(f"{name}: {value}")
        if body:
            lines.append(f"Content-Length: {len(body)}")
        writer.write(("\r\n".join(lines) + "\r\n\r\n" + body).encode())
        with contextlib.suppress(ConnectionError, OSError):
            await writer.drain()

    async def _handle_request(
        self, client: _Client, request: tuple[str, str, dict[str, str]], writer: asyncio.StreamWriter
    ) -> None:
        method, url, headers = request
        cseq = headers.get("cseq", "0")
        target = self._target_of(url)
        if target is None:
            await self._reply(writer, 404, "Not Found", cseq)
            return
        if method == "OPTIONS":
            await self._reply(writer, 200, "OK", cseq, {"Public": "OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN, GET_PARAMETER"})
        elif method == "DESCRIBE":
            if not await self._try_call(writer, cseq, target):
                return
            await self._reply(
                writer,
                200,
                "OK",
                cseq,
                {"Content-Type": "application/sdp", "Content-Base": url.rstrip("/") + "/"},
                self._sdp(target, BACKCHANNEL_REQUIRE in headers.get("require", ""), self._sound_open()),
            )
        elif method == "SETUP":
            transport = headers.get("transport", "")
            if "tcp" not in transport.lower():
                await self._reply(writer, 461, "Unsupported Transport", cseq)
                return
            pair = _interleaved(transport)
            track = _track_of(url)
            if track == TRACK_AUDIO:
                client.audio_channel = pair[0]
            elif track == TRACK_BACKCHANNEL:
                client.back_channel = pair[0]
            else:
                client.interleaved = pair
            await self._reply(
                writer,
                200,
                "OK",
                cseq,
                {
                    "Transport": f"RTP/AVP/TCP;unicast;interleaved={pair[0]}-{pair[1]}",
                    "Session": client.session_id,
                },
            )
        elif method == "PLAY":
            if not await self._try_call(writer, cseq, target):
                return
            client.playing = True
            client.needs_key = True
            # A viewer that joins a running call waits for a key frame; ask for one.
            episode = self._live()
            ask = getattr(episode.call, "request_key_frame", None) if episode is not None and episode.call else None
            if ask is not None:
                ask()
            await self._reply(
                writer,
                200,
                "OK",
                cseq,
                {"Session": client.session_id, "RTP-Info": f"url={url};seq={client.sequence};rtptime=0"},
            )
        elif method in ("TEARDOWN", "GET_PARAMETER", "SET_PARAMETER"):
            await self._reply(writer, 200, "OK", cseq, {"Session": client.session_id})
            if method == "TEARDOWN":
                self._drop(client)
        else:
            await self._reply(writer, 405, "Method Not Allowed", cseq)

    def _target_of(self, url: str) -> str | None:
        """Return the entrance a request URL names, or None.

        A ``trackID=`` suffix may follow the path, since the SDP advertises
        ``a=control:trackID=0``.
        """
        if url == "*":
            return self.targets[0]
        path = _url_path(url).strip("/")
        if path != self.path and not path.startswith(f"{self.path}/"):
            return None
        rest = [part for part in path[len(self.path) :].split("/") if part and not part.startswith("trackID=")]
        if not rest:
            return self.targets[0]
        if len(rest) == 1 and rest[0] in self.targets:
            return rest[0]
        return None

    async def _try_call(self, writer: asyncio.StreamWriter, cseq: str, target: str) -> bool:
        """Start a call, answering 503 if it cannot."""
        try:
            await self._ensure_call(target)
        except RelayBusyError as err:
            # A card that is refused tries again every second: one line a minute, the rest at debug.
            now = asyncio.get_running_loop().time()
            quiet = now - self._refusal_logged < REFUSAL_LOG_INTERVAL
            if not quiet:
                self._refusal_logged = now
            self.log.log(logging.DEBUG if quiet else logging.INFO, "refusing an RTSP client: %s", err)
            await self._reply(writer, 503, "Service Unavailable", cseq)
            return False
        except RelayClosedError as err:
            self.log.debug("refusing an RTSP client: %s", err)
            await self._reply(writer, 503, "Service Unavailable", cseq)
            return False
        except Exception as err:
            self.log.warning("cannot start a video call: %s", err)
            await self._reply(writer, 503, "Service Unavailable", cseq)
            return False
        return True


def _track_of(url: str) -> int:
    """Return the track a SETUP URL names; the video if it names none."""
    _, found, number = url.rpartition("trackID=")
    if found and number[:1] in ("1", "2"):
        return int(number[:1])
    return TRACK_VIDEO


def _url_path(url: str) -> str:
    """Return the path of an RTSP URL, which may also arrive bare."""
    rest = url.split("://", 1)[1] if "://" in url else url
    if "://" in url:
        _, _, rest = rest.partition("/")
        rest = "/" + rest
    for cut in ("?", "#"):
        rest = rest.split(cut, 1)[0]
    return rest


def _content_length(headers: dict[str, str]) -> int:
    """Return a body length this server is willing to read."""
    raw = headers.get("content-length", "0") or "0"
    try:
        length = int(raw)
    except ValueError as err:
        raise RtspError(400, "Bad Request") from err
    if length < 0 or length > MAX_BODY:
        raise RtspError(413, "Request Entity Too Large")
    return length


def _interleaved(transport: str) -> tuple[int, int]:
    """Return the interleaved channel pair from a Transport header, or the default pair."""
    for part in transport.split(";"):
        if not part.strip().startswith("interleaved="):
            continue
        values = part.split("=", 1)[1].split("-")
        try:
            first = int(values[0])
            second = int(values[1]) if len(values) > 1 else first + 1
        except ValueError:
            break
        if 0 <= first <= 255 and 0 <= second <= 255 and first != second:
            return first, second
        break
    return 0, 1


def _sdp_escape(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")
