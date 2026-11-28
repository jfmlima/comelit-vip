"""Picture and sound of a ring: the preview, the answered call, talk-back, and the relay's tracks for them."""

from __future__ import annotations

import asyncio
import itertools
import struct

import pytest
from fake_panel import ENTRANCE, OUR_ADDRESS, FakePanel, until
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.comelit_vip.const import CONF_RTSP_PORT, CONF_TOKEN, DOMAIN
from custom_components.comelit_vip.viper.call import TALK_BUFFER, TALK_FRAME, TALK_SILENCE, VideoCall
from custom_components.comelit_vip.viper.ctp import FLAG_DATA, build_ctp_packet, build_voice_status
from custom_components.comelit_vip.viper.rtp import RtpPacket, build_rtp_packet, parse_rtp_packet
from custom_components.comelit_vip.viper.rtsp import BACKCHANNEL_REQUIRE, RelayClosedError, RtspRelay
from custom_components.comelit_vip.viper.session import ViperSession

UNIQUE_ID = "aa:bb:cc:dd:ee:ff"


@pytest.fixture
async def panel(socket_enabled, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.hub.async_discover", _no_discovery)
    monkeypatch.setattr("custom_components.comelit_vip.viper.session.ANSWER_CONFIRM_TIMEOUT", 0.3)
    monkeypatch.setattr("custom_components.comelit_vip.hub.RING_VIEW_GRACE", 0.05)
    monkeypatch.setattr("custom_components.comelit_vip.hub.RING_SNAPSHOT_DELAY", 0.05)
    panel = FakePanel()
    await panel.start()
    try:
        yield panel
    finally:
        await panel.stop()


@pytest.fixture
async def session(panel):
    session = ViperSession(panel.host, panel.port)
    await session.connect()
    await session.authenticate("t" * 32)
    await session.get_configuration()
    await session.start_ctp()
    try:
        yield session
    finally:
        await session.close()


async def _ringing(session: ViperSession, panel: FakePanel):
    await panel.ring()
    await until(lambda: session.inbound_call() is not None)
    return session.inbound_call()


def _collect(call: VideoCall) -> list[RtpPacket]:
    seen: list[RtpPacket] = []

    async def _drain() -> None:
        async for packet in call.packets():
            seen.append(packet)

    call._drain = asyncio.create_task(_drain())
    return seen


# ------------------------------------------------------------------ the frame
def test_voice_status_is_padded_to_sixteen_bytes():
    """Fourteen bytes of body. A 6741W drops the frame unless the builder pads it to a multiple of four."""
    body = build_voice_status("SB900001", True)
    packet = build_ctp_packet(
        flags=FLAG_DATA,
        connection=b"\x12\x34",
        sequence=1,
        acknowledgement=2,
        body=body,
        source=OUR_ADDRESS,
        destination=ENTRANCE,
    )

    assert body == bytes.fromhex("0070") + b"SB900001\x00\x00" + b"\x01\x00"
    assert len(packet) == 8 + 16 + 24
    assert packet[6:8] == b"\x00\x0e"  # the length field still says fourteen
    assert packet[22:24] == b"\x00\x00"
    assert build_voice_status("SB900001", False)[12] == 0


# -------------------------------------------------------------------- preview
async def test_preview_shows_the_ring_without_answering(session, panel):
    ring = await _ringing(session, panel)
    call = VideoCall(session, ENTRANCE, inbound=ring)

    await call.open()
    seen = _collect(call)
    await until(lambda: panel.media_handle is not None)
    await panel.push_video(b"\x65visitor", payload_type=99)
    await until(lambda: bool(seen))

    assert panel.echoed and panel.capabilities_received
    assert not panel.answered
    assert not call.voice
    assert panel.voice_statuses == []
    assert panel.audio_handle is None  # no sound is asked for before an answer
    assert seen[0].payload == b"\x65visitor"

    await call.close()
    await asyncio.sleep(0.1)
    assert panel.hangups == 0  # closing a preview never ends the ring
    assert session.inbound_call() is ring


# ------------------------------------------------------------- answered call
async def test_answered_call_opens_the_sound_the_way_a_6741w_wants_it(session, panel):
    ring = await _ringing(session, panel)
    await session.answer(ring)
    call = VideoCall(session, ENTRANCE, inbound=ring)

    await call.open()
    await until(lambda: panel.voice_on)

    assert call.voice
    assert panel.voice_statuses == [(ENTRANCE, 1)]
    assert panel.voice_refused == 0
    assert panel.empty_data_frames == 0  # after one, a 6741W refuses the voice status
    assert panel.out_of_order == 0
    assert call.tx_handle == panel.tx_handle
    await call.close()


async def test_sound_of_the_entrance_reaches_the_call(session, panel):
    ring = await _ringing(session, panel)
    await session.answer(ring)
    call = VideoCall(session, ENTRANCE, inbound=ring)
    await call.open()
    seen = _collect(call)
    await until(lambda: panel.voice_on)

    await panel.push_audio(b"\x55" * 160)
    await panel.push_video(b"\x65visitor", payload_type=99)
    await until(lambda: len(seen) == 2)

    assert [packet.payload_type for packet in seen] == [8, 99]
    assert seen[0].payload == b"\x55" * 160
    await call.close()


async def test_talk_back_goes_to_the_panels_channel_in_20_ms_frames(session, panel):
    ring = await _ringing(session, panel)
    await session.answer(ring)
    call = VideoCall(session, ENTRANCE, inbound=ring)
    await call.open()
    await until(lambda: panel.voice_on)
    voice = bytes(range(1, 161)) * 3

    call.talk(voice[:100])  # a browser sends what it has, not frames
    call.talk(voice[100:])
    await until(lambda: sum(1 for raw in panel.talk_frames if parse_rtp_packet(raw).payload != TALK_SILENCE) == 3)

    packets = [parse_rtp_packet(raw) for raw in panel.talk_frames]
    spoken = [packet for packet in packets if packet.payload != TALK_SILENCE]
    assert b"".join(packet.payload for packet in spoken) == voice
    assert {packet.payload_type for packet in packets} == {8}
    assert {len(packet.payload) for packet in packets} == {TALK_FRAME}
    assert packets[0].marker and not packets[1].marker
    assert [b.sequence - a.sequence for a, b in itertools.pairwise(packets)] == [1] * (len(packets) - 1)
    assert [b.timestamp - a.timestamp for a, b in itertools.pairwise(packets)] == [160] * (len(packets) - 1)
    await call.close()


async def test_silence_is_sent_while_nobody_talks(session, panel):
    ring = await _ringing(session, panel)
    await session.answer(ring)
    call = VideoCall(session, ENTRANCE, inbound=ring)
    await call.open()

    await until(lambda: len(panel.talk_frames) >= 5)

    assert all(parse_rtp_packet(raw).payload == TALK_SILENCE for raw in panel.talk_frames)
    await call.close()


async def test_talk_buffer_is_bounded_and_ignored_before_an_answer(session, panel):
    ring = await _ringing(session, panel)
    preview = VideoCall(session, ENTRANCE, inbound=ring)
    await preview.open()

    preview.talk(b"\x11" * 160)

    assert preview.talk_received == 0
    await preview.close()
    await session.answer(ring)
    call = VideoCall(session, ENTRANCE, inbound=ring)
    await call.open()
    call.talk(b"\x22" * (TALK_BUFFER * 3))
    assert len(call._talk_buffer) <= TALK_BUFFER
    await call.close()


async def test_closing_the_answered_view_closes_the_sound_but_not_the_call(session, panel):
    ring = await _ringing(session, panel)
    await session.answer(ring)
    call = VideoCall(session, ENTRANCE, inbound=ring)
    await call.open()
    await until(lambda: panel.voice_on)

    await call.close()
    await until(lambda: panel.audio_stops == 1)

    assert panel.voice_statuses == [(ENTRANCE, 1), (ENTRANCE, 0)]
    assert panel.hangups == 0
    assert not ring.ended.is_set()


async def test_call_ends_when_the_ring_does(session, panel):
    ring = await _ringing(session, panel)
    await session.answer(ring)
    call = VideoCall(session, ENTRANCE, inbound=ring)
    await call.open()
    seen = _collect(call)

    await panel.release(panel.ring_connection, 0)
    await asyncio.wait_for(call._drain, 3)

    assert seen == []
    assert call.released
    await call.close()


# ------------------------------------------------------------------ the relay
class _SoundCall:
    """A call for the relay: yields what it is given, and records what it is told to say."""

    end_reason = ""

    def __init__(self, voice: bool) -> None:
        self.voice = voice
        self.said: list[bytes] = []
        self.queue: asyncio.Queue = asyncio.Queue()

    def talk(self, alaw: bytes) -> None:
        self.said.append(alaw)

    async def packets(self):
        while (packet := await self.queue.get()) is not None:
            yield packet

    async def close(self) -> None:
        self.queue.put_nowait(None)


class _Rtsp:
    """A small RTSP client over a real socket."""

    def __init__(self, reader, writer, url: str) -> None:
        self.reader, self.writer, self.url, self.cseq = reader, writer, url, 0

    async def request(self, method: str, url: str | None = None, **headers: str):
        self.cseq += 1
        lines = [f"{method} {url or self.url} RTSP/1.0", f"CSeq: {self.cseq}"]
        lines += [f"{name}: {value}" for name, value in headers.items()]
        self.writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
        while True:
            first = await asyncio.wait_for(self.reader.readexactly(1), 5)
            if first == b"$":
                await self._frame()
                continue
            status = (first + await self.reader.readline()).decode()
            fields = {}
            while (raw := (await self.reader.readline()).decode().strip()) != "":
                name, _, value = raw.partition(":")
                fields[name.strip().lower()] = value.strip()
            body = await self.reader.readexactly(int(fields.get("content-length", 0)))
            return int(status.split()[1]), fields, body.decode()

    async def _frame(self) -> tuple[int, bytes]:
        header = await self.reader.readexactly(3)
        return header[0], await self.reader.readexactly(struct.unpack(">H", header[1:])[0])

    async def media(self) -> tuple[int, bytes]:
        assert await asyncio.wait_for(self.reader.readexactly(1), 5) == b"$"
        return await self._frame()

    def send(self, channel: int, data: bytes) -> None:
        self.writer.write(b"$" + bytes((channel,)) + struct.pack(">H", len(data)) + data)


@pytest.fixture
async def served(socket_enabled):
    """A relay on a free port with one call behind it, and a way to connect to it."""
    calls: list[_SoundCall] = [_SoundCall(voice=True)]

    async def _factory(target):
        return calls[0]

    relay = RtspRelay(_factory, port=0)
    await relay.start()
    port = relay._server.sockets[0].getsockname()[1]
    clients: list[_Rtsp] = []

    async def _connect() -> _Rtsp:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        clients.append(_Rtsp(reader, writer, f"rtsp://127.0.0.1:{port}/comelit"))
        return clients[-1]

    try:
        yield relay, calls, _connect
    finally:
        for client in clients:
            client.writer.close()
        await relay.stop()


async def test_a_plain_client_of_a_silent_call_is_offered_video_only(served):
    """ffmpeg waits five seconds for a track that stays silent, and those are seconds of a call."""
    _relay, calls, connect = served
    calls[0].voice = False
    client = await connect()

    _code, _headers, sdp = await client.request("DESCRIBE")

    assert "m=video" in sdp
    assert "m=audio" not in sdp


async def test_backchannel_is_offered_only_when_asked_for(served):
    _relay, _calls, connect = served
    plain, talker = await connect(), await connect()

    _c, _h, without = await plain.request("DESCRIBE")
    _c, _h, with_it = await talker.request("DESCRIBE", Require=BACKCHANNEL_REQUIRE)

    assert without.count("m=audio") == 1  # the call has its sound open
    assert "sendonly" not in without
    assert with_it.count("m=audio") == 2
    # The entrance's sound carries no direction; only the microphone is sendonly.
    sound, microphone = with_it.split("m=audio")[1:]
    assert "a=control:trackID=1" in sound and "sendonly" not in sound
    assert "a=control:trackID=2" in microphone and "a=sendonly" in microphone
    assert "PCMA/8000" in sound and "PCMA/8000" in microphone


async def test_two_way_sound_through_the_relay(served):
    """What go2rtc does: ask for the backchannel, set up three tracks, play, hear, speak."""
    relay, calls, connect = served
    client = await connect()
    await client.request("DESCRIBE", Require=BACKCHANNEL_REQUIRE)
    for track, pair in ((0, "0-1"), (1, "2-3"), (2, "4-5")):
        code, headers, _ = await client.request(
            "SETUP", f"{client.url}/trackID={track}", Transport=f"RTP/AVP/TCP;unicast;interleaved={pair}"
        )
        assert code == 200 and f"interleaved={pair}" in headers["transport"]
    assert (await client.request("PLAY"))[0] == 200

    calls[0].queue.put_nowait(RtpPacket(False, 8, 7, 1600, 9, b"\x55" * 160))
    calls[0].queue.put_nowait(RtpPacket(True, 99, 1, 3000, 9, b"\x65picture"))
    heard, seen = await client.media(), await client.media()

    assert heard[0] == 2 and parse_rtp_packet(heard[1]).payload == b"\x55" * 160
    assert parse_rtp_packet(heard[1]).payload_type == 8
    assert seen[0] == 0 and parse_rtp_packet(seen[1]).payload == b"\x65picture"

    voice = build_rtp_packet(payload_type=8, sequence=1, timestamp=160, ssrc=5, payload=b"\x33" * 160)
    client.send(5, b"\x80\xc9\x00\x01\x00\x00\x00\x05")  # RTCP on the odd channel
    client.send(4, build_rtp_packet(payload_type=0, sequence=1, timestamp=160, ssrc=5, payload=b"\x44" * 160))  # not A-law
    client.send(4, voice)
    await until(lambda: bool(calls[0].said))
    assert (await client.request("GET_PARAMETER"))[0] == 200  # requests still work between microphone packets

    assert calls[0].said == [b"\x33" * 160]
    assert relay.talk_packets == 1


async def test_a_video_only_client_gets_no_sound_frames(served):
    _relay, calls, connect = served
    client = await connect()
    await client.request("DESCRIBE")
    await client.request("SETUP", Transport="RTP/AVP/TCP;unicast;interleaved=0-1")
    await client.request("PLAY")

    calls[0].queue.put_nowait(RtpPacket(False, 8, 7, 1600, 9, b"\x55" * 160))
    calls[0].queue.put_nowait(RtpPacket(True, 99, 1, 3000, 9, b"\x65picture"))

    channel, data = await client.media()
    assert channel == 0 and parse_rtp_packet(data).payload == b"\x65picture"


# -------------------------------------------------------------------- the hub
@pytest.fixture
async def entry(hass, panel):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=UNIQUE_ID,
        data={CONF_HOST: panel.host, CONF_PORT: panel.port, CONF_TOKEN: "t" * 32},
        options={CONF_RTSP_PORT: 0},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    yield entry
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


class _Viewer:
    def __init__(self) -> None:
        self.playing = True
        self.gone = False
        self.backed_up = False
        self.audio_channel = None
        self.writer = self

    def rtp_frame(self, packet, generation):
        return b""

    def write(self, data: bytes) -> None:
        return None

    def close(self) -> None:
        return None


async def _press(hass, key: str) -> None:
    entity_id = er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{UNIQUE_ID}_{key}")
    await hass.services.async_call("button", "press", {"entity_id": entity_id}, blocking=True)


async def _no_ffmpeg(args, *, timeout, capture):
    return 1, b"", b"not in this test"


async def test_stream_during_a_ring_joins_it_for_free(hass, entry, panel):
    """No option, no button: the ring holds the bus anyway. And joining is not answering."""
    hub = entry.runtime_data
    hub._run_ffmpeg = _no_ffmpeg
    hub.relay._clients.add(_Viewer())
    await _ringing(hub.session, panel)

    await hub.relay._ensure_call(ENTRANCE)

    assert panel.calls == 0
    assert not panel.answered
    assert hub.last_call.inbound is not None and not hub.last_call.voice
    assert hub.relay.guard.calls == 0
    assert hub.live_sessions == 0


async def test_answer_while_watching_brings_the_sound(hass, entry, panel):
    hub = entry.runtime_data
    hub._run_ffmpeg = _no_ffmpeg
    viewer = _Viewer()
    hub.relay._clients.add(viewer)
    await _ringing(hub.session, panel)
    await hub.relay._ensure_call(ENTRANCE)

    await _press(hass, "answer")
    await until(lambda: panel.voice_on)

    assert panel.answered
    assert hub.last_call.voice
    assert not viewer.gone
    assert panel.voice_refused == 0 and panel.empty_data_frames == 0
    report = hub.guard_report()["last_call"]
    assert report["joined_a_ring"] and report["sound_open"]

    await _press(hass, "hang_up")
    await until(lambda: panel.hangups == 1 and viewer.gone)


async def test_last_viewer_leaving_an_answered_call_hangs_up(hass, entry, panel):
    hub = entry.runtime_data
    hub._run_ffmpeg = _no_ffmpeg
    hub.relay._clients.add(_Viewer())
    await _ringing(hub.session, panel)
    await _press(hass, "answer")
    await hub.relay._ensure_call(ENTRANCE)
    await until(lambda: panel.voice_on)

    await hub.relay.end_session()
    await until(lambda: panel.hangups == 1)

    assert panel.voice_statuses[-1] == (ENTRANCE, 0)


async def test_leaving_a_preview_ends_nothing(hass, entry, panel):
    hub = entry.runtime_data
    hub._run_ffmpeg = _no_ffmpeg
    hub.relay._clients.add(_Viewer())
    await _ringing(hub.session, panel)
    await hub.relay._ensure_call(ENTRANCE)

    await hub.relay.end_session()
    await asyncio.sleep(0.2)

    assert panel.hangups == 0
    assert hub.session.inbound_call() is not None


async def test_snapshot_on_ring_comes_from_the_ring_itself(hass, entry, panel):
    hub = entry.runtime_data
    ran: list[list[str]] = []

    async def _ffmpeg(args, *, timeout, capture):
        ran.append(list(args))
        return 0, b"jpeg of the visitor", b""

    hub._run_ffmpeg = _ffmpeg
    hub.snapshot_on_ring = True

    await panel.ring()
    await until(lambda: hub.snapshots.get(ENTRANCE) == b"jpeg of the visitor")

    assert panel.calls == 0  # no call of our own, and the option for those is off
    assert not panel.answered
    assert "-an" in ran[0]


async def test_after_the_ring_the_stream_is_closed_again(hass, entry, panel):
    hub = entry.runtime_data
    hub._run_ffmpeg = _no_ffmpeg
    connection = await panel.ring()
    await until(lambda: hub.session.inbound_call() is not None)
    await panel.release(connection)
    await until(lambda: hub.session.inbound_call() is None)

    with pytest.raises(RelayClosedError):
        await hub.relay._ensure_call(ENTRANCE)

    assert panel.calls == 0


async def _no_discovery(host: str, **kwargs) -> None:
    return None
