"""Calls of our own to the entrance: off by default, started only on purpose, short, and never in the way."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fake_panel import ENTRANCE, FakePanel, until
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.comelit_vip.const import (
    BUS_EVENT,
    CONF_LIVE_VIEW,
    CONF_LIVE_VIEW_SECONDS,
    CONF_RTSP_PORT,
    CONF_TOKEN,
    DOMAIN,
    MODE_BUILDING,
    SERVICE_GRAB_VIDEO,
)
from custom_components.comelit_vip.diagnostics import async_get_config_entry_diagnostics
from custom_components.comelit_vip.placeholder import PLACEHOLDER_JPEG
from custom_components.comelit_vip.viper.rtsp import RelayClosedError
from custom_components.comelit_vip.viper.session import ViperError

UNIQUE_ID = "aa:bb:cc:dd:ee:ff"


@pytest.fixture
async def panel(socket_enabled, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.hub.async_discover", _no_discovery)
    panel = FakePanel()
    panel.kit_sequence = True
    panel.extra_configuration["sbc"] = {"pm-always-on": True}
    await panel.start()
    try:
        yield panel
    finally:
        await panel.stop()


async def _setup(hass, panel, **options) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=UNIQUE_ID,
        data={CONF_HOST: panel.host, CONF_PORT: panel.port, CONF_TOKEN: "t" * 32},
        options={CONF_RTSP_PORT: 0, **options},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.fixture
async def off(hass, panel):
    """The integration with its defaults: no calls of its own."""
    entry = await _setup(hass, panel)
    yield entry
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.fixture
async def on(hass, panel, tmp_path, monkeypatch):
    """The integration with live view switched on, writing clips to a temporary folder."""
    entry = await _setup(hass, panel, **{CONF_LIVE_VIEW: True})
    entry.runtime_data.record_path = str(tmp_path)
    monkeypatch.setattr(hass.config, "is_allowed_path", lambda path: True)
    yield entry
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def _entity(hass, domain: str, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"{UNIQUE_ID}_{key}")
    assert entity_id is not None, key
    return entity_id


class _Viewer:
    def __init__(self) -> None:
        self.playing = True
        self.gone = False
        self.backed_up = False
        self.needs_key = False
        self.generation = -1
        self.writer = self

    def rtp_frame(self, packet, generation):
        return b""

    def write(self, data: bytes) -> None:
        return None

    def close(self) -> None:
        return None


def _fake_ffmpeg(hub, panel, *, seconds: float = 0.05, frames: int = 3, write: bool = True):
    """Stand in for ffmpeg: note the arguments, let some video through, write the files it was asked for."""
    calls: list[list[str]] = []

    async def _run(args, *, timeout, capture):
        args = list(args)
        calls.append(args)
        for number in range(frames):
            await panel.push_video(b"\x65picture", sequence=number, payload_type=99)
        await asyncio.sleep(seconds)
        if write:
            for name in (arg for arg in args if arg.endswith((".mp4", ".jpg"))):
                Path(name).write_bytes(b"data")  # noqa: ASYNC240
        return (0 if write else 1), b"", b""

    hub._run_ffmpeg = _run
    return calls


# ------------------------------------------------------------ off by default
async def test_opening_the_stream_places_no_call(off, panel):
    """Dashboards, preloading and keep-alives open the stream. None of them is somebody asking."""
    hub = off.runtime_data

    with pytest.raises(RelayClosedError):
        await hub.relay._ensure_call(ENTRANCE)

    assert panel.calls == 0
    assert hub.relay.guard.trips == 0


async def test_buttons_refuse_while_switched_off(hass, off, panel):
    for key in (f"live_view_{ENTRANCE}", f"snapshot_{ENTRANCE}", "grab_video"):
        with pytest.raises(HomeAssistantError, match="switched off"):
            await hass.services.async_call("button", "press", {"entity_id": _entity(hass, "button", key)}, blocking=True)

    assert panel.calls == 0


async def test_still_picture_is_a_placeholder_and_places_no_call(hass, off, panel):
    from homeassistant.components.camera import async_get_image

    image = await async_get_image(hass, _entity(hass, "camera", f"camera_{ENTRANCE}"))

    assert image.content == PLACEHOLDER_JPEG
    assert panel.calls == 0


# ---------------------------------------------------------- when switched on
async def test_stream_alone_still_places_no_call(on, panel):
    with pytest.raises(RelayClosedError):
        await on.runtime_data.relay._ensure_call(ENTRANCE)

    assert panel.calls == 0


async def test_button_then_stream_places_one_logged_call(hass, on, panel):
    hub = on.runtime_data
    await hass.services.async_call(
        "button", "press", {"entity_id": _entity(hass, "button", f"live_view_{ENTRANCE}")}, blocking=True
    )
    hub.relay._clients.add(_Viewer())

    await hub.relay._ensure_call(ENTRANCE)
    await panel.push_video(b"\x65picture", payload_type=99)
    await hub.relay.end_session()

    assert panel.calls == 1
    entry = hub.live_log[-1]
    assert entry["started_by"].startswith("the live view button")
    assert entry["entrance"] == ENTRANCE
    report = (await async_get_config_entry_diagnostics(hass, on))["calls_of_our_own"]
    assert report["sessions"] == 1
    assert report["recent"][0]["started_by"] == entry["started_by"]
    # One press allows one call.
    with pytest.raises(RelayClosedError):
        await hub.relay._ensure_call(ENTRANCE)


async def test_call_is_hung_up_at_the_time_limit(on, panel):
    hub = on.runtime_data
    hub.live_view_seconds = 0.2
    viewer = _Viewer()
    hub.relay._clients.add(viewer)
    hub.arm_live_view(ENTRANCE, "a test")

    await hub.relay._ensure_call(ENTRANCE)
    await panel.push_video(b"\x65picture", payload_type=99)
    await until(lambda: hub.relay._episode is None and viewer.gone)

    assert panel.calls == 1
    assert "limit" in hub.live_log[-1]["ended_by"]
    await until(lambda: panel.call_releases == [0])


async def test_a_ring_ends_our_call_at_once(hass, on, panel):
    hub = on.runtime_data
    viewer = _Viewer()
    hub.relay._clients.add(viewer)
    hub.arm_live_view(ENTRANCE, "a test")
    await hub.relay._ensure_call(ENTRANCE)

    await panel.ring()
    await until(lambda: hub.relay._episode is None and viewer.gone)

    assert hub.live_log[-1]["ended_by"] == "a call came in"
    assert panel.calls == 1


async def test_no_call_while_a_ring_is_up(on, panel):
    hub = on.runtime_data
    await panel.ring()
    await until(lambda: hub.session.calls_active)

    with pytest.raises(ViperError, match="a call is in progress"):
        hub.arm_live_view(ENTRANCE, "a test")

    assert panel.calls == 0


async def test_busy_panel_is_not_called_again(on, panel):
    hub = on.runtime_data
    panel.refuse_call_cause = 8
    hub.arm_live_view(ENTRANCE, "a test")

    with pytest.raises(ViperError, match="busy"):
        await hub.relay._ensure_call(ENTRANCE)
    with pytest.raises(ViperError, match="bus guard"):
        hub.arm_live_view(ENTRANCE, "a test")

    assert panel.calls == 1


async def test_building_mode_refuses(on):
    hub = on.runtime_data
    hub.mode_option = MODE_BUILDING

    with pytest.raises(ViperError, match="Building mode"):
        hub.arm_live_view(ENTRANCE, "a test")
    with pytest.raises(ViperError, match="Building mode"):
        await hub.async_grab_video()


# -------------------------------------------------------------------- grab
async def test_grab_records_hangs_up_and_returns_the_paths(hass, on, panel, tmp_path):
    hub = on.runtime_data
    ffmpeg = _fake_ffmpeg(hub, panel)
    events = []
    hass.bus.async_listen(BUS_EVENT, lambda event: events.append(dict(event.data)))

    result = await hass.services.async_call(
        DOMAIN, SERVICE_GRAB_VIDEO, {"duration": 5, "snapshot": True}, blocking=True, return_response=True
    )
    await hass.async_block_till_done()

    assert Path(result["video"]).parent == tmp_path
    assert result["video"].endswith(".mp4")
    assert result["snapshot"] == result["video"][:-4] + ".jpg"
    assert result["frames"] == 3
    assert result["entrance"] == ENTRANCE
    assert "cut_short_by" not in result
    assert ffmpeg[0][ffmpeg[0].index("-t") + 1] == "5.0"
    # Hung up as soon as the clip was done, not after an idle time.
    await until(lambda: panel.call_releases == [0])
    assert hub.relay._episode is None
    assert panel.calls == 1
    grabbed = [event for event in events if event["type"] == "video_grabbed"]
    assert grabbed[0]["video"] == result["video"]
    assert hub.snapshots[ENTRANCE] == b"data"
    report = (await async_get_config_entry_diagnostics(hass, on))["calls_of_our_own"]
    assert report["grabs"] == 1
    assert report["recent"][0]["started_by"].startswith("the grab_video action")


async def test_grab_is_rate_limited(on, panel):
    hub = on.runtime_data
    _fake_ffmpeg(hub, panel)
    await hub.async_grab_video()

    with pytest.raises(ViperError, match="a moment ago"):
        await hub.async_grab_video()

    assert panel.calls == 1


async def test_grab_duration_never_exceeds_the_call_limit(hass, on, panel):
    hub = on.runtime_data
    hub.live_view_seconds = 12
    ffmpeg = _fake_ffmpeg(hub, panel)

    await hub.async_grab_video(duration=60)

    assert ffmpeg[0][ffmpeg[0].index("-t") + 1] == "12.0"


async def test_grab_refused_during_a_ring(on, panel):
    hub = on.runtime_data
    ffmpeg = _fake_ffmpeg(hub, panel)
    await panel.ring()
    await until(lambda: hub.session.calls_active)

    with pytest.raises(ViperError, match="a call is in progress"):
        await hub.async_grab_video()

    assert ffmpeg == []
    assert panel.calls == 0


async def test_grab_refused_on_a_busy_bus_and_not_queued(on, panel):
    hub = on.runtime_data
    ffmpeg = _fake_ffmpeg(hub, panel)
    panel.refuse_call_cause = 8

    with pytest.raises(ViperError, match="busy"):
        await hub.async_grab_video()
    panel.refuse_call_cause = None
    await asyncio.sleep(0.2)

    assert ffmpeg == []
    assert panel.calls == 1


async def test_ring_during_a_grab_cuts_it_short(on, panel):
    hub = on.runtime_data
    _fake_ffmpeg(hub, panel, seconds=0.4)

    grab = asyncio.create_task(hub.async_grab_video())
    await until(lambda: hub.relay._episode is not None and hub.relay._episode.call is not None)
    await panel.ring()
    result = await grab

    assert result["cut_short_by"] == "a call came in"
    assert hub.relay._episode is None


async def test_grab_without_video_fails_loudly(on, panel):
    hub = on.runtime_data
    _fake_ffmpeg(hub, panel, write=False, frames=0)

    with pytest.raises(ViperError, match="no video was recorded"):
        await hub.async_grab_video()


async def test_grab_button_uses_the_defaults(hass, on, panel):
    hub = on.runtime_data
    ffmpeg = _fake_ffmpeg(hub, panel)

    await hass.services.async_call("button", "press", {"entity_id": _entity(hass, "button", "grab_video")}, blocking=True)
    await hass.async_block_till_done()

    assert ffmpeg[0][ffmpeg[0].index("-t") + 1] == "10.0"
    assert hass.states.get(_entity(hass, "event", "video_grabbed")).attributes["video"].endswith(".mp4")
    assert hub.live_log[-1]["started_by"].startswith("the grab video button")


async def test_options_carry_the_limit(hass, panel):
    entry = await _setup(hass, panel, **{CONF_LIVE_VIEW: True, CONF_LIVE_VIEW_SECONDS: 45})
    try:
        assert entry.runtime_data.live_view is True
        assert entry.runtime_data.live_view_seconds == 45
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def _no_discovery(host: str, **kwargs) -> None:
    return None
