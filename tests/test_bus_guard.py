"""The shared bus: media that arrives wherever the panel sends it, and calls that never loop.

The call setup here is the one a 6741W in Kit mode (firmware 2.1.3) showed on
2026-11-28. Its video reached the client, was dropped as "frame on unknown
handle", the panel released each call, and the relay called again for as long
as a viewer was connected. The monitor showed "the device called is busy".
"""

from __future__ import annotations

import asyncio
import logging

import pytest
from fake_panel import ENTRANCE, FakePanel, until

from custom_components.comelit_vip.viper.call import VideoCall
from custom_components.comelit_vip.viper.ctp import (
    FLAG_ACK,
    FLAG_DATA,
    FLAG_FIN,
    OP_RELEASE,
    describe_body,
    parse_media_request,
    peer_connection_id,
)
from custom_components.comelit_vip.viper.rtp import RtpPacket
from custom_components.comelit_vip.viper.rtsp import (
    BUDGET_WINDOW,
    CALL_BUDGET,
    COOLDOWN,
    COOLDOWN_MAX,
    MAX_RESTARTS,
    BusGuard,
    RelayBusyError,
    RtspRelay,
)
from custom_components.comelit_vip.viper.session import ViperSession


@pytest.fixture
async def panel(socket_enabled):
    """A panel that sets a call up the way the 6741W in Kit mode did."""
    panel = FakePanel()
    panel.kit_sequence = True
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


async def _collect(call: VideoCall) -> list[RtpPacket]:
    seen: list[RtpPacket] = []

    async def _drain() -> None:
        async for packet in call.packets():
            seen.append(packet)

    call._drain = asyncio.create_task(_drain())
    return seen


# ------------------------------------------------------- the media of a call
async def test_kit_sequence_video_reaches_the_call(session, panel, caplog):
    """Capabilities 50033b, an audio request naming 0x8411, RTP payload type 99: every frame is delivered."""
    panel.early_video = 2  # sent before the client has asked for video at all
    call = VideoCall(session, ENTRANCE)

    with caplog.at_level(logging.DEBUG):
        await call.open()
        seen = await _collect(call)
        await panel.push_video(b"\x65later", payload_type=99)
        await until(lambda: len(seen) == 3)

    assert [packet.payload[:1] for packet in seen] == [b"\x67", b"\x65", b"\x65"]
    assert {packet.payload_type for packet in seen} == {99}
    assert call.tx_handle == 0x8411
    assert call.frames == 3
    assert "frame on unknown handle" not in caplog.text
    await call.close()
    await call._drain


async def test_video_on_a_handle_nobody_offered(session, panel, caplog):
    """The panel picks the handle. A frame on one that was neither offered nor reserved is still this call's."""
    call = VideoCall(session, ENTRANCE)
    await call.open()
    seen = await _collect(call)
    stray = (call.video_handle + 9) & 0xFFFF

    with caplog.at_level(logging.DEBUG):
        await panel.push_video(b"\x65elsewhere", payload_type=99, handle=stray)
        await until(lambda: bool(seen))

    assert seen[0].payload == b"\x65elsewhere"
    assert stray in call.media_handles
    assert "frame on unknown handle" not in caplog.text
    await call.close()
    await call._drain


async def test_audio_does_not_count_as_video(session, panel):
    call = VideoCall(session, ENTRANCE)
    await call.open()
    seen = await _collect(call)

    await panel.push_video(b"\xd5" * 160, payload_type=8, handle=call.audio_handle)
    await panel.push_video(b"\x65video", payload_type=99)
    await until(lambda: bool(seen))

    assert [packet.payload for packet in seen] == [b"\x65video"]
    assert (call.frames, call.audio_frames) == (1, 1)
    await call.close()
    await call._drain


async def test_late_frames_of_a_closed_call_are_dropped_quietly(session, panel, caplog):
    """The panel streams on for seconds after a hang-up. Those frames reach no later call and fill no log."""
    first = VideoCall(session, ENTRANCE)
    await first.open()
    old_handle = panel.media_handle
    await first.close()
    second = VideoCall(session, ENTRANCE)
    await second.open()
    seen = await _collect(second)

    with caplog.at_level(logging.DEBUG):
        await panel.push_video(b"\x65stale", payload_type=99, handle=old_handle)
        await panel.push_video(b"\x65fresh", payload_type=99)
        await until(lambda: bool(seen))

    assert [packet.payload for packet in seen] == [b"\x65fresh"]
    assert "frame on unknown handle" not in caplog.text
    await second.close()
    await second._drain


async def test_release_by_the_panel_is_answered_with_a_fin_not_a_second_release(session, panel):
    call = VideoCall(session, ENTRANCE)
    await call.open()
    connection = peer_connection_id(panel.call_connection)

    await panel.end_call(0)
    await until(lambda: call.released)
    await call.close()
    await until(lambda: any(flags == FLAG_FIN and conn == connection for flags, conn, _s, _a in panel.ack_log))

    assert call.release_cause == 0
    assert panel.call_releases == []


async def test_hang_up_of_our_own_still_releases(session, panel):
    call = VideoCall(session, ENTRANCE)
    await call.open()

    await call.close()
    await until(lambda: panel.call_releases == [0])


async def test_frames_of_a_gone_connection_are_acknowledged_in_the_panels_terms(session, panel):
    """After our close the panel still sends on the call's connection. Unanswered, it repeats itself."""
    call = VideoCall(session, ENTRANCE)
    await call.open()
    connection = panel.call_connection
    await call.close()
    await until(lambda: panel.call_releases == [0])
    panel.ack_log.clear()

    await panel._send_ctp(connection, bytes((0, OP_RELEASE, 0)), FLAG_DATA, sequence=0x6F, acknowledgement=0x0E)
    await until(lambda: len(panel.ack_log) == 2)

    # Acknowledged, and closed from our side too: the panel's end of the call gets its FIN.
    assert panel.ack_log == [
        (FLAG_ACK, peer_connection_id(connection), 0x0E, 0x70),
        (FLAG_FIN, peer_connection_id(connection), 0x0E, 0x70),
    ]
    assert session.late_frames == 1


async def test_no_media_ends_the_call_within_seconds(session, panel, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.viper.call.MEDIA_START_TIMEOUT", 0.2)
    call = VideoCall(session, ENTRANCE)
    await call.open()

    seen = await _collect(call)
    await asyncio.wait_for(call._drain, 3)

    assert seen == []
    assert call.end_reason == "no media arrived"
    await call.close()
    await until(lambda: panel.call_releases == [0])


# ------------------------------------------------------------ what is logged
def test_release_and_media_request_are_put_in_words():
    assert describe_body(bytes.fromhex("000e00")) == "release, cause 0 (normal)"
    assert describe_body(bytes.fromhex("000e08")) == "release, cause 8 (busy)"
    assert describe_body(bytes.fromhex("00111802000000001184")) == "media request, audio, transport 0x02, handle 0x8411"
    assert describe_body(bytes.fromhex("0011983200000000a774")).startswith("media request, stop audio")
    assert describe_body(bytes.fromhex("000350033b000000")) == ""
    assert parse_media_request(bytes.fromhex("00111802000000001184")) == (0x18, 0x8411)


# --------------------------------------------------------------- the guard
class _Call:
    """A call that ends when told to, having brought ``frames`` packets."""

    def __init__(self, frames: int = 0, reason: str = "the panel released the call (cause 0)") -> None:
        self.frames = frames
        self.end_reason = reason
        self.closed = False
        self.over = asyncio.Event()

    async def packets(self):
        for number in range(self.frames):
            yield RtpPacket(True, 96, number, 0, 0, b"\x65\x88")
        await self.over.wait()

    async def close(self) -> None:
        self.closed = True
        self.over.set()


class _Viewer:
    """A client that counts as watching and records being dropped."""

    def __init__(self) -> None:
        self.playing = True
        self.gone = False
        self.backed_up = False
        self.needs_key = False
        self.generation = -1
        self.writer = _Writer()

    def rtp_frame(self, packet, generation):
        return b""


class _Writer:
    def write(self, data: bytes) -> None:
        return None

    def close(self) -> None:
        return None


def _relay(calls: list[_Call]) -> tuple[RtspRelay, list[_Call]]:
    placed: list[_Call] = []

    async def _factory(target=None):
        call = calls.pop(0)
        placed.append(call)
        return call

    return RtspRelay(_factory), placed


async def test_release_without_video_is_not_restarted(caplog):
    """The loop of 2026-11-28: release, call again, release, for as long as a viewer stays."""
    relay, placed = _relay([_Call(), _Call(), _Call()])
    viewer = _Viewer()
    relay._clients.add(viewer)
    await relay._ensure_call()

    with caplog.at_level(logging.WARNING):
        placed[0].over.set()
        await until(lambda: relay._episode is None)

    assert len(placed) == 1
    assert viewer.gone
    assert relay.guard.trips == 1
    assert "brought no video" in relay.guard.last_trip
    assert "bus guard tripped" in caplog.text


async def test_tripped_guard_refuses_the_next_viewer_without_a_call():
    relay, placed = _relay([_Call(), _Call()])
    relay._clients.add(_Viewer())
    await relay._ensure_call()
    placed[0].over.set()
    await until(lambda: relay._episode is None)

    relay._clients.add(_Viewer())
    with pytest.raises(RelayBusyError, match="bus guard"):
        await relay._ensure_call()

    assert len(placed) == 1


async def test_a_call_with_video_is_restarted_only_so_often():
    calls = [_Call(frames=1) for _ in range(MAX_RESTARTS + 3)]
    relay, placed = _relay(list(calls))
    viewer = _Viewer()
    relay._clients.add(viewer)
    await relay._ensure_call()

    for number in range(MAX_RESTARTS + 1):
        await until(lambda number=number: len(placed) == number + 1)
        placed[number].over.set()
    await until(lambda: relay._episode is None)

    assert len(placed) == MAX_RESTARTS + 1
    assert viewer.gone
    assert "ended 3 times" in relay.guard.last_trip


async def test_call_time_per_minute_is_bounded():
    relay, placed = _relay([_Call(frames=1), _Call(frames=1)])
    relay.guard.budget = 0.15
    viewer = _Viewer()
    relay._clients.add(viewer)
    started = asyncio.get_running_loop().time()

    await relay._ensure_call()
    await until(lambda: relay._episode is None)

    assert asyncio.get_running_loop().time() - started < 2
    assert placed[0].closed
    assert len(placed) == 1
    assert viewer.gone
    assert "per minute" in relay.guard.last_trip


async def test_a_call_that_cannot_be_placed_starts_the_cool_down():
    async def _busy(target=None):
        raise RuntimeError("the panel is busy with a call (cause 8)")

    relay = RtspRelay(_busy)
    with pytest.raises(RuntimeError, match="busy"):
        await relay._ensure_call()
    with pytest.raises(RelayBusyError, match="bus guard"):
        await relay._ensure_call()

    assert relay.guard.trips == 1


async def test_viewers_leaving_is_no_strike():
    relay, placed = _relay([_Call(frames=1)])
    await relay._ensure_call()  # nobody ever plays; the idle grace ends the call

    await relay.abandon_call()

    assert relay.guard.trips == 0
    assert placed[0].closed


def test_cool_down_doubles_and_is_capped():
    guard = BusGuard()
    waits = []
    for _ in range(8):
        guard.trip(100.0, "test")
        waits.append(guard.blocked_until - 100.0)

    assert waits[:4] == [COOLDOWN, COOLDOWN * 2, COOLDOWN * 4, COOLDOWN * 8]
    assert waits[-1] == COOLDOWN_MAX
    assert guard.tripped(100.0 + COOLDOWN_MAX - 1)
    assert not guard.tripped(100.0 + COOLDOWN_MAX)


def test_a_good_call_ends_the_row_of_failures():
    guard = BusGuard()
    guard.trip(0.0, "test")
    guard.trip(0.0, "test")

    guard.record(700.0, 710.0, good=True)
    guard.trip(710.0, "test")

    assert guard.blocked_until == 710.0 + COOLDOWN


def test_budget_counts_the_last_minute_only():
    guard = BusGuard()
    guard.record(0.0, 40.0, good=True)

    assert guard.remaining(40.0) == CALL_BUDGET - 40.0
    assert guard.refusal(40.0 + CALL_BUDGET) is None
    guard.record(50.0, 56.0, good=True)
    assert "used up" in guard.refusal(56.0)
    assert guard.remaining(40.0 + BUDGET_WINDOW + 20.0) == CALL_BUDGET
    assert (guard.calls, guard.call_seconds) == (2, 46.0)


# ------------------------------------------------------- end to end, one loop
async def test_the_loop_of_2026_11_28_does_not_happen(session, panel, monkeypatch):
    """A viewer stays connected while the panel releases the call. One call is placed, not one after another."""
    monkeypatch.setattr("custom_components.comelit_vip.viper.rtsp.IDLE_GRACE", 5.0)

    async def _factory(target):
        call = VideoCall(session, target or ENTRANCE)
        await call.open()
        return call

    relay = RtspRelay(_factory, targets=(ENTRANCE,))
    viewer = _Viewer()
    relay._clients.add(viewer)
    await relay._ensure_call()

    await panel.end_call(0)
    await until(lambda: relay._episode is None)
    await asyncio.sleep(0.2)

    assert panel.calls == 1
    assert viewer.gone
    assert relay.guard.trips == 1


# ------------------------------------------------------------- in the hub
async def test_guard_is_shown_and_reported(hass, panel, monkeypatch):
    from homeassistant.const import CONF_HOST, CONF_PORT
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.comelit_vip.const import CONF_CALL_BUDGET, CONF_RTSP_PORT, CONF_TOKEN, DOMAIN
    from custom_components.comelit_vip.diagnostics import async_get_config_entry_diagnostics

    async def _no_discovery(host: str, **kwargs) -> None:
        return None

    monkeypatch.setattr("custom_components.comelit_vip.hub.async_discover", _no_discovery)
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="aa:bb:cc:dd:ee:ff",
        data={CONF_HOST: panel.host, CONF_PORT: panel.port, CONF_TOKEN: "t" * 32},
        options={CONF_RTSP_PORT: 0, CONF_CALL_BUDGET: 20},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    try:
        hub = entry.runtime_data
        sensor = er.async_get(hass).async_get_entity_id("binary_sensor", DOMAIN, "aa:bb:cc:dd:ee:ff_bus_guard")
        assert hass.states.get(sensor).state == "off"
        assert hub.relay.guard.budget == 20
        hub.relay._clients.add(_Viewer())
        hub.live_view = True
        hub.arm_live_view(ENTRANCE, "a test")
        await hub.relay._ensure_call(ENTRANCE)

        await panel.end_call(0)
        await until(lambda: hass.states.get(sensor).state == "on")

        assert "brought no video" in hass.states.get(sensor).attributes["last_trip"]
        report = (await async_get_config_entry_diagnostics(hass, entry))["bus_guard"]
        assert report["tripped"] is True
        assert report["calls"] == 1
        assert report["last_call"]["released_by_panel"] is True
        assert report["last_call"]["release_cause"] == 0
        assert report["last_call"]["panel_audio_handle"] == 0x8411
        assert panel.calls == 1
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
