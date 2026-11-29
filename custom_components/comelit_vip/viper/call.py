"""A call with an entrance panel: one we place, or a ring we take part in.

A ring is joined on its own connection. Before an answer only video is asked
for, and the other stations keep ringing: the preview. After an answer the
sound is opened as the Comelit app does it: audio request, the panel's own
audio request naming where it wants ours, voice status on, audio request
again, video request. The order is the one of zmanuel1234's
homebridge-comelit-doorbell (Apache-2.0), verified there on a 6741W with
firmware 2.1.3; the voice status layout and its padding are documented in
simllll/hass-comelit-icona pull request 80. No empty data frame is ever sent:
after one a 6741W refuses the voice status.

Outgoing video call towards an entrance panel.

Setup sequence on the CTPP channel:

    -> 0x0001 INVITE towards the entrance panel
    <- panel answers, we adopt its sequence
    -> open UDPM
    -> 0x0003 capabilities
    <- 0x0003 then 0x000C, call accepted
    -> open two RTPC channels, audio and video
    -> 0x0011 audio media request
    <- 0x0011 naming the handle it wants our audio on
    -> 0x0011 video media request with the settings block

Media arrives as RTP on the media handles, inside the same TCP connection.
Closing sends 0x000E.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import struct
from collections.abc import AsyncIterator, Callable, Coroutine

from .ctp import (
    FLAG_DATA,
    FLAG_DATA_FIN,
    FLAG_SYN,
    OP_CAPABILITIES,
    OP_MEDIA_REQUEST,
    OP_RELEASE,
    OP_SETUP_ACK,
    build_voice_status,
    encode_logaddr,
    parse_media_request,
)
from .h264 import VideoGate
from .rtp import RtpPacket, build_rtp_packet, parse_rtp_packet
from .session import CtpConnection, ViperError, ViperRefusedError, ViperSession, ViperTimeoutError
from .tasks import end_task

_LOGGER = logging.getLogger(__name__)

_CAPABILITIES = bytes.fromhex("00 03 49 00 27 00 00 00".replace(" ", ""))
_AUDIO_OFFER = bytes.fromhex("00 11 18 02 00 00 00 00".replace(" ", ""))
_AUDIO_STOP = bytes.fromhex("00 11 98 02 00 00 00 00".replace(" ", ""))
_VIDEO_OFFER = bytes.fromhex("00 11 14 32 00 00 00 00".replace(" ", ""))

# G.711 A-law, 8 kHz: 160 bytes are 20 ms. The panel plays our sound only if
# it arrives over TCP, in a frame on the handle it named.
AUDIO_PAYLOAD_TYPE = 8
TALK_FRAME = 160
TALK_INTERVAL = 0.02
TALK_BUFFER = TALK_FRAME * 40  # 800 ms; older sound is dropped rather than played late
TALK_SILENCE = b"\xd5" * TALK_FRAME
SPEECH_MAX = 8000 * 60  # a minute of speech waiting to be said
# After our audio request, how long the panel's own is waited for.
PANEL_AUDIO_WAIT = 3.0
# On a call of our own with no sound yet: wait, then ask again; the second time with the voice status.
AUDIO_NUDGES = ((0.5, False), (1.0, True), (2.0, True))
# Sound comes fifty times a second; a pause this long means the call is gone.
VOICE_MEDIA_SILENCE = 5.0

# The panel rounds the request to a mode it has; a 6741W offers 320x240 and 640x240.
SD_RESOLUTION = (320, 240)
HD_RESOLUTION = (800, 480)
MAX_RESOLUTION = (800, 480)
HD_BITRATE = 1000
VIDEO_FPS = 16
MAX_PAYLOAD = 0xFFFF

VIDEO_QUEUE_SIZE = 512
# A 6741W sends about 36 s of video per media request, about 60 s per call if
# the request is repeated, and then nothing, with no RELEASE.
MEDIA_REFRESH = 15.0
# A call that brings no media this soon is hung up: it holds the shared bus
# for nothing.
MEDIA_START_TIMEOUT = 5.0
# The panel keeps sending for a few seconds after a hang-up. Those frames
# belong to no call and must not reach the next one.
LATE_MEDIA = 5.0
AUDIO_PAYLOAD_TYPES = (0, 8)  # G.711
MEDIA_SILENCE = 2.0
_MEDIA_POLL = 0.2


class VideoCall:
    """A receive-only video call; open it, then iterate :meth:`packets`."""

    def __init__(
        self,
        session: ViperSession,
        target: str,
        *,
        hd: bool = False,
        bitrate: int | None = None,
        logger: logging.Logger | None = None,
        inbound: CtpConnection | None = None,
        sound: bool = False,
        size: tuple[int, int] | None = None,
        fps: int = VIDEO_FPS,
    ) -> None:
        self.session = session
        self.target = target
        # A ring in progress to take part in, instead of placing a call. The
        # session owns that connection: closing this never hangs it up.
        self.inbound = inbound
        # For a call we place: open the sound as part of its setup, as pressing
        # the talk key after a self activation does on a monitor.
        self.sound = sound
        self.done = asyncio.Event()  # set when the call is closed
        # Passes on one decodable video stream; closed after a loss until the next key frame.
        self.gate = VideoGate(self.request_key_frame, logger or _LOGGER)
        self._key_asked = 0.0
        # Whether the sound is open. Only ever on a call that was answered.
        self.voice = False
        self.talk_received = 0
        self.talk_sent = 0
        self._talk_buffer = bytearray()
        self._speech = bytearray()
        self.speech_started_at: float | None = None  # when the first frame of the utterance went out
        self._talker: asyncio.Task | None = None
        self._audio_offered = 0
        self.queue_drops = 0
        # Loop times, for the timeline of a ring.
        self.first_video_at: float | None = None
        self.first_audio_at: float | None = None
        self.voice_asked_at: float | None = None
        self.opened = False  # a call of our own that the panel accepted
        # How often the sound was asked for again because none came, and after which of them it came.
        self.audio_nudges = 0
        self._voice_conn: CtpConnection | None = None
        self.log = logger or _LOGGER
        # What is asked for. The panel rounds it to a mode it has; what came is in the video report.
        self.resolution = size or (HD_RESOLUTION if hd else SD_RESOLUTION)
        large = self.resolution != SD_RESOLUTION
        self.bitrate = (HD_BITRATE if large else 0) if bitrate is None else bitrate
        self.fps = fps
        self.conn: CtpConnection | None = None
        self.udp_handle: int | None = None
        self.audio_handle: int | None = None
        self.video_handle: int | None = None
        self.media_handle: int | None = None
        self.remote_media_handle: int | None = None
        self._video_q: asyncio.Queue[RtpPacket | None] = asyncio.Queue(maxsize=VIDEO_QUEUE_SIZE)
        self._video_handles: set[int] = set()
        self._closed = False
        # What the call did, for the bus guard and the diagnostics.
        self.frames = 0
        self.audio_frames = 0
        self.media_handles: set[int] = set()
        self.tx_handle: int | None = None
        self.released = False  # the panel ended the call
        self.pictures = 0  # video packets with the marker bit: one per picture
        self.on_close: Callable[[], None] | None = None
        self.on_audio: Callable[[bytes], None] | None = None  # the entrance's sound, A-law, as it arrives
        self.release_cause: int | None = None
        self.end_reason = ""
        self._watcher: asyncio.Task | None = None
        self._media_watcher: asyncio.Task | None = None
        self._refresher: asyncio.Task | None = None
        self._nudger: asyncio.Task | None = None
        self._last_media: float | None = None
        # What the panel still has to be told, if a close was cut short.
        self._release_conn: CtpConnection | None = None
        self._pending_handles: list[int] = []

    # ------------------------------------------------------------------ setup
    async def open(self, timeout: float = 20.0) -> None:
        """Run the call setup; raise if the panel refuses or does not answer."""
        if self.conn is not None:
            return
        source = self.session.source
        if source is None:
            raise ViperError("session has no source address; call get_configuration()")

        self.session.set_incoming_channel_handler(self._on_incoming_channel)
        if self.inbound is not None:
            try:
                await self._open_inbound(self.inbound)
            except BaseException:
                await self.close()
                raise
            return
        conn = self.session.new_call_connection(self.target)
        self.conn = conn
        try:
            call_id = secrets.token_bytes(4)
            conn.call_id = call_id  # the panel echoes the INVITE back
            invite = (
                struct.pack(">H", 0x0001)
                + encode_logaddr(source)
                + encode_logaddr(self.target)
                + b"\x01\x20"
                + call_id
                + encode_logaddr(source)
                + b"II"
            )
            await conn.send(invite, FLAG_SYN)
            initial = await conn.wait(timeout=timeout)
            conn.acknowledgement = initial.sequence

            self.udp_handle = await self.session.open_channel("UDPM")
            await conn.send(_CAPABILITIES, FLAG_DATA)
            await conn.wait(opcode=OP_CAPABILITIES, timeout=timeout)
            await conn.wait(opcode=OP_SETUP_ACK, timeout=timeout)

            await self._open_media_channels()

            await conn.send(_AUDIO_OFFER + struct.pack("<H", self.audio_handle) + b"\x00\x00", FLAG_DATA)
            with contextlib.suppress(ViperTimeoutError):
                reply = await conn.wait(opcode=OP_MEDIA_REQUEST, timeout=timeout)
                request = parse_media_request(reply.body)
                if request is not None:
                    self.tx_handle = request[1]  # where the panel wants our audio

            if self.sound:
                # The order of an answered ring, at the setup of our own call:
                # a panel has been seen to ignore a voice status that comes later.
                await self._voice_on(conn, offered=True)
            else:
                await self._request_video()
            self.opened = True
            self._start_tasks(self._watch_release())
        except BaseException as err:
            if isinstance(err, ViperRefusedError):
                # The panel ended it, for instance as busy: that is answered with a FIN, not with a release of our own.
                self.released = True
                self.release_cause = err.cause
                self.end_reason = f"the panel refused the call (cause {err.cause})"
            await self.close()
            raise

    async def _open_media_channels(self) -> None:
        """Open the audio and video channels and listen on them."""
        self.audio_handle = await self.session.open_channel("RTPC")
        self.video_handle = await self.session.open_channel("RTPC")
        # The panel sends video on the handle after the one offered.
        self.media_handle = (self.video_handle + 1) & 0xFFFF
        self.session.reserve_handle(self.media_handle)
        self._video_handles = {self.video_handle, self.media_handle}
        # Listen before asking: media must not arrive at a handle nobody
        # reads. And listen everywhere: the panel chooses the handle, and
        # a frame it sends elsewhere is still this call's.
        for handle in (self.audio_handle, self.video_handle, self.media_handle):
            self.session.set_binary_handler(handle, self._on_media)
        self.session.set_media_sink(self._on_media)

    async def _open_inbound(self, conn: CtpConnection) -> None:
        """Ask for media on a ring: video only before an answer, video and sound after one."""
        self.conn = conn
        await self.session.handshake(conn)
        self.udp_handle = await self.session.open_channel("UDPM")
        await self._open_media_channels()
        if conn.answered:
            await self.open_voice()
        else:
            await self._request_video()
        self._start_tasks(self._watch_inbound(conn))

    def _start_tasks(self, watch: Coroutine) -> None:
        """Start what follows the call, unless it was closed while it was being set up."""
        if self._closed:
            watch.close()
            return
        self._watcher = asyncio.create_task(watch, name="comelit_vip.call_watch")
        self._media_watcher = asyncio.create_task(self._watch_media(), name="comelit_vip.call_media")
        self._refresher = asyncio.create_task(self._refresh_video(), name="comelit_vip.call_refresh")

    async def open_voice(self) -> None:
        """Open the sound on the channels this call already has.

        For a preview that is running when its ring is answered: nothing is
        closed and opened again, so the viewers stay. Also for a call of our
        own that was placed without sound; whether a panel takes the voice
        status that late is not certain.
        """
        conn = self.inbound or self.conn
        if conn is None or self.voice or self._closed or self.audio_handle is None:
            return
        if self.inbound is not None and not conn.answered:
            return
        await self._voice_on(conn)

    async def _voice_on(self, conn: CtpConnection, *, offered: bool = False) -> None:
        """Audio request, the panel's own audio request, voice status on, audio request again, video request.

        ``offered``: the audio request went out already and the panel
        answered it, as at the setup of a call of our own. It is not sent a
        second time before the voice status, so the order is the same as on
        an answered ring.
        """
        self.voice_asked_at = asyncio.get_running_loop().time()
        offer = _AUDIO_OFFER + struct.pack("<H", self.audio_handle) + b"\x00\x00"
        if not offered:
            await conn.send(offer, FLAG_DATA)
        if self.inbound is not None:
            # The panel usually sends its own audio request right after the answer.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(conn.tx_ready.wait(), PANEL_AUDIO_WAIT)
            self.tx_handle = conn.tx_handle
        if self.tx_handle is None:
            self.log.warning("the panel named no channel for our sound; talk-back goes to our audio channel")
        # Without the voice status the panel takes the audio request and sends no sound.
        address = (conn.event.origin if conn.event is not None else "") or self.target
        await conn.send(build_voice_status(address, True), FLAG_DATA)
        self.voice = True
        self._voice_conn = conn
        await conn.send(offer, FLAG_DATA)
        await self._request_video()
        if not self._closed:
            self._talker = asyncio.create_task(self._talk(), name="comelit_vip.call_talk")
            if self.inbound is None:
                self._nudger = asyncio.create_task(self._nudge_audio(conn, offer, address), name="comelit_vip.call_nudge")

    async def _nudge_audio(self, conn: CtpConnection, offer: bytes, address: str) -> None:
        """Ask for the sound again if none has come.

        On a call of our own a 6741W was seen to send its first sound 5.5 s
        after the setup, 4 s after the first video. First the audio request
        alone, then the voice status with it. ``audio_nudges`` and the time
        of the first sound tell whether either helped. The waits add up: at
        0.5 s, 1.5 s and 3.5 s after the setup.
        """
        for delay, with_status in AUDIO_NUDGES:
            await asyncio.sleep(delay)
            if self.first_audio_at is not None or self._closed or conn.closing or conn.failed:
                return
            self.audio_nudges += 1
            with contextlib.suppress(ViperError, OSError):
                if with_status:
                    await conn.send(build_voice_status(address, True), FLAG_DATA)
                await conn.send(offer, FLAG_DATA)

    async def _watch_inbound(self, conn: CtpConnection) -> None:
        """Finish when the ring this call takes part in is over."""
        try:
            await conn.ended.wait()
            self.released = True
            self.release_cause = conn.cause
            self.end_reason = f"the call ended (cause {conn.cause})"
        finally:
            self._signal_end()

    # ------------------------------------------------------------------ talk-back
    def talk(self, alaw: bytes) -> None:
        """Take G.711 A-law for the entrance's speaker. Dropped unless the call was answered."""
        if not self.voice or self._closed:
            return
        self.talk_received += len(alaw)
        self._talk_buffer += alaw
        # Sound from a browser comes in bursts; what is older than the buffer would be heard late.
        if len(self._talk_buffer) > TALK_BUFFER:
            del self._talk_buffer[: len(self._talk_buffer) - TALK_BUFFER]

    def say(self, alaw: bytes) -> None:
        """Queue G.711 A-law speech, a whole sentence at a time. It is said before anything from a microphone."""
        if not self.voice or self._closed:
            return
        if not self._speech:
            self.speech_started_at = None  # a new utterance: timed from its first frame
        self._speech += alaw[: max(SPEECH_MAX - len(self._speech), 0)]

    @property
    def speech_left(self) -> float:
        """Return the seconds of queued speech not yet sent."""
        return len(self._speech) / 8000

    async def _talk(self) -> None:
        """Send one 20 ms frame every 20 ms: what was given to ``talk``, or silence, as the app does."""
        loop = asyncio.get_running_loop()
        sequence = secrets.randbelow(0x10000)
        timestamp = secrets.randbits(32)
        ssrc = secrets.randbits(32)
        first = True
        due = loop.time()
        while True:
            due += TALK_INTERVAL
            delay = due - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            elif delay < -0.2:
                due = loop.time()  # fell behind: do not send a burst to catch up
            if self._speech:
                payload = bytes(self._speech[:TALK_FRAME]).ljust(TALK_FRAME, TALK_SILENCE[:1])
                del self._speech[:TALK_FRAME]
                if self.speech_started_at is None:
                    self.speech_started_at = loop.time()
            elif len(self._talk_buffer) >= TALK_FRAME:
                payload = bytes(self._talk_buffer[:TALK_FRAME])
                del self._talk_buffer[:TALK_FRAME]
            else:
                payload = TALK_SILENCE
            handle = self.tx_handle if self.tx_handle is not None else self.audio_handle
            if handle is None:
                return
            packet = build_rtp_packet(
                payload_type=AUDIO_PAYLOAD_TYPE,
                sequence=sequence,
                timestamp=timestamp,
                ssrc=ssrc,
                payload=payload,
                marker=first,
            )
            try:
                await self.session.send_media(handle, packet)
            except ViperError:
                return
            first = False
            sequence = (sequence + 1) & 0xFFFF
            timestamp = (timestamp + TALK_FRAME) & 0xFFFFFFFF
            self.talk_sent += 1

    def _on_incoming_channel(self, name: str, handle: int) -> None:
        """Route a media channel the panel opens towards us."""
        if name != "RTPC":
            return
        self.remote_media_handle = handle
        self._video_handles.add(handle)
        self.session.set_binary_handler(handle, self._on_media)

    def _on_media(self, handle: int, payload: bytes) -> None:
        if self._closed:
            return
        try:
            packet = parse_rtp_packet(payload)
        except ValueError:
            return
        self._last_media = asyncio.get_running_loop().time()
        if handle not in self.media_handles:
            self.media_handles.add(handle)
            self.log.debug(
                "media on handle %#06x, payload type %d (offered: audio %s, video %s)",
                handle,
                packet.payload_type,
                f"{self.audio_handle:#06x}" if self.audio_handle is not None else None,
                f"{self.video_handle:#06x}" if self.video_handle is not None else None,
            )
        if packet.payload_type in AUDIO_PAYLOAD_TYPES:
            self.audio_frames += 1
            if self.first_audio_at is None:
                self.first_audio_at = self._last_media
            if not self.voice or packet.payload_type != AUDIO_PAYLOAD_TYPE:
                return
            if self.on_audio is not None:
                self.on_audio(packet.payload)
        else:
            if not self.gate.accept(packet, handle, self._last_media):
                return
            self.frames += 1
            self.pictures += packet.marker
            if self.first_video_at is None:
                self.first_video_at = self._last_media
        if self._video_q.full():
            # Nobody reads fast enough. What is thrown away leaves a hole, so
            # the stream is closed until the next key frame.
            with contextlib.suppress(asyncio.QueueEmpty):
                self._video_q.get_nowait()
            self.queue_drops += 1
            self.gate.resync()
        with contextlib.suppress(asyncio.QueueFull):
            self._video_q.put_nowait(packet)

    async def _watch_release(self) -> None:
        """Finish when the panel releases the call."""
        conn = self.conn
        if conn is None:
            return
        try:
            while True:
                packet = await conn.wait(timeout=3600)
                if packet.opcode == OP_RELEASE or packet.is_fin:
                    self.released = True
                    self.release_cause = packet.release_cause
                    self.end_reason = f"the panel released the call (cause {self.release_cause})"
                    self.log.debug(
                        "panel released the video call, cause %s, after %d video frame(s)", self.release_cause, self.frames
                    )
                    break
        except ViperTimeoutError, ViperError:
            return
        except asyncio.CancelledError:
            raise
        finally:
            self._signal_end()

    async def _request_video(self) -> None:
        if self.conn is None or self.video_handle is None:
            return
        await self.conn.send(
            _VIDEO_OFFER + struct.pack("<H", self.video_handle) + _video_settings(self.resolution, self.bitrate, self.fps),
            FLAG_DATA,
        )

    def request_key_frame(self) -> None:
        """Ask the panel for video again, which has been seen to bring a key frame sooner. At most once a second.

        The protocol has no request for a key frame as such. Called when a
        viewer joins and when the stream has to wait for one after a loss.
        """
        try:
            now = asyncio.get_running_loop().time()
        except RuntimeError:
            return
        if self._closed or self.conn is None or self.video_handle is None or now - self._key_asked < 1.0:
            return
        self._key_asked = now
        task = asyncio.create_task(self._request_video(), name="comelit_vip.call_key")
        task.add_done_callback(lambda done: done.cancelled() or done.exception())

    def video_report(self) -> dict:
        """Return what this call's video was like."""
        report = self.gate.report(self._last_media or 0.0)
        width, height = report.get("width"), report.get("height")
        half_height = bool(width and height and (report.get("fields") or width / height > 2.2))
        return {
            **report,
            "queue_drops": self.queue_drops,
            # What was asked for, next to what came (width, height, fps and kbps above).
            "requested": {
                "width": self.resolution[0],
                "height": self.resolution[1],
                "fps": self.fps,
                "rate": self.bitrate,
            },
            "granted_as_requested": (width, height) == self.resolution if width else None,
            # One field of an interlaced picture per frame: half the lines. Show it at 4:3.
            "half_height_fields": half_height,
        }

    async def _refresh_video(self) -> None:
        """Repeat the video request before the panel's media lease runs out."""
        while True:
            await asyncio.sleep(MEDIA_REFRESH)
            try:
                await self._request_video()
            except ViperError:
                return

    async def _watch_media(self) -> None:
        """Finish when the panel stops sending video, which it does without a RELEASE."""
        loop = asyncio.get_running_loop()
        started = loop.time()
        while True:
            await asyncio.sleep(_MEDIA_POLL)
            now = loop.time()
            if self._last_media is None:
                if now - started > MEDIA_START_TIMEOUT:
                    break
            elif now - self._last_media > (VOICE_MEDIA_SILENCE if self.voice else MEDIA_SILENCE):
                break
        self.end_reason = self.end_reason or ("no media arrived" if self._last_media is None else "the media stopped")
        self.log.debug("%s from %s; treating the call as over", self.end_reason, self.target)
        self._signal_end()

    # ------------------------------------------------------------------ media
    async def packets(self) -> AsyncIterator[RtpPacket]:
        """Yield video packets until the call ends."""
        while True:
            packet = await self._video_q.get()
            if packet is None:
                return
            yield packet

    def _signal_end(self) -> None:
        """Queue the end-of-stream sentinel, making room for it if the queue is full."""
        if self._video_q.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._video_q.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            self._video_q.put_nowait(None)

    # ------------------------------------------------------------------ teardown
    async def close(self) -> None:
        """Release the call and close its channels.

        Local state goes first. The sends to the panel come after, and a close
        cut short by a cancellation finishes them on the next call.
        """
        if not self._closed:
            self._closed = True
            self.session.set_incoming_channel_handler(None)
            self.session.set_media_sink(None)
            conn, self.conn = self.conn, None
            handles = [
                handle
                for handle in (
                    self.audio_handle,
                    self.video_handle,
                    self.media_handle,
                    self.remote_media_handle,
                    self.udp_handle,
                )
                if handle is not None
            ]
            self._audio_offered = self.audio_handle or 0
            self.audio_handle = self.video_handle = self.media_handle = None
            self.remote_media_handle = self.udp_handle = None
            for handle in {*handles, *self.media_handles}:
                self.session.set_binary_handler(handle, None)
                self.session.mute_handle(handle, LATE_MEDIA)
            if self.inbound is not None:
                conn = None  # the ring belongs to the session
            if conn is not None:
                # Still routed: the panel's last frames are answered on this connection.
                self.session.linger(conn)
            self._release_conn = conn
            self._pending_handles = handles
            self._signal_end()
            self.done.set()
            if self.gate.packets:
                self.log.debug("video of the call to %s: %s", self.target, self.video_report())
            if self.on_close is not None:
                self.on_close()
        for task in (self._watcher, self._media_watcher, self._refresher, self._talker, self._nudger):
            if task is not None:
                await end_task(task)
        self._watcher = self._media_watcher = self._refresher = self._talker = self._nudger = None
        if self._voice_conn is not None:
            voice_conn, self._voice_conn = self._voice_conn, None
            if not voice_conn.ended.is_set() and not voice_conn.failed and not self.released:
                # Close the sound we opened, so the next request for it is the only one.
                address = (voice_conn.event.origin if voice_conn.event is not None else "") or self.target
                with contextlib.suppress(ViperError, OSError, ConnectionError):
                    await voice_conn.send(build_voice_status(address, False), FLAG_DATA)
                    await voice_conn.send(_AUDIO_STOP + struct.pack("<H", self._audio_offered) + b"\x00\x00", FLAG_DATA)
        if self._release_conn is not None:
            with contextlib.suppress(ViperError, OSError, ConnectionError):
                if self.released:
                    # The panel ended the call; a FIN answers that. A RELEASE of our own would be a second hang-up.
                    await self._release_conn.fin()
                else:
                    # With the FIN, as the hang-up of an answered ring: without it
                    # the panel was seen to keep the call for another minute.
                    await self._release_conn.send(struct.pack(">HB", OP_RELEASE, 0), FLAG_DATA_FIN)
            self._release_conn = None
        while self._pending_handles:
            with contextlib.suppress(ViperError, OSError, ConnectionError):
                await self.session.close_channel(self._pending_handles[0])
            self._pending_handles.pop(0)

    async def __aenter__(self) -> VideoCall:
        await self.open()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()


def _video_settings(resolution: tuple[int, int], bitrate: int, fps: int = VIDEO_FPS) -> bytes:
    """Pack the settings block of a video media offer.

    The largest payload, the rate, the largest accepted picture, the
    requested one, the frame rate. The app sends 800x480 twice, rate 1000 and
    16 for its "HD", and 320x240 twice with rate 0 otherwise.
    """
    width, height = resolution
    limit_width, limit_height = MAX_RESOLUTION
    return struct.pack("<HIHHHHH", MAX_PAYLOAD, bitrate & 0xFFFFFFFF, limit_width, limit_height, width, height, fps & 0xFFFF)
