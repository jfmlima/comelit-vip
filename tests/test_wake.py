"""A monitor in Building mode: off the network until a ring or a touch wakes it."""

from __future__ import annotations

import asyncio
import contextlib

import pytest
from fake_panel import CONFIGURATION, ENTRANCE, FakePanel, until
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.comelit_vip.const import (
    BUS_EVENT,
    CONF_PANEL_CACHE,
    CONF_PROBE_INTERVAL,
    CONF_RTSP_PORT,
    CONF_TOKEN,
    DOMAIN,
    MODE_BUILDING,
    MODE_KIT,
)
from custom_components.comelit_vip.diagnostics import async_get_config_entry_diagnostics
from custom_components.comelit_vip.hub import ComelitVipHub
from custom_components.comelit_vip.viper.models import PanelConfig

UNIQUE_ID = "aa:bb:cc:dd:ee:ff"
ASLEEP = {"sbc": {"pm-always-on": False}}


@pytest.fixture
async def panel(socket_enabled, monkeypatch):
    """A panel in Building mode, awake for now."""
    monkeypatch.setattr("custom_components.comelit_vip.hub.async_discover", _no_discovery)
    panel = FakePanel()
    panel.extra_configuration.update(ASLEEP)
    await panel.start()
    try:
        yield panel
    finally:
        await panel.stop()


@pytest.fixture
async def hub(hass, panel):
    """A hub connected to that panel, supervised, probing every 50 ms."""
    hub = ComelitVipHub(hass, "entry", host=panel.host, token="t" * 32, port=panel.port, rtsp_port=0)
    hub.probe_interval = 0.05
    await hub._connect()
    hub._supervisor = asyncio.create_task(hub._supervise(), name="test.link")
    try:
        yield hub
    finally:
        hub._stopping = True
        hub._changed.set()
        hub._urgent.set()
        hub._supervisor.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await hub._supervisor
        await hub.session.close()


def _events(hass) -> list[dict]:
    seen: list[dict] = []
    hass.bus.async_listen(BUS_EVENT, lambda event: seen.append(dict(event.data)))
    return seen


async def test_probe_replaces_the_backoff(hub, panel):
    """The ladder says 5, 10, 20, 30 s. A sleeping monitor is tried every interval instead."""
    await panel.sleep()
    await until(lambda: not hub.session.connected)

    await until(lambda: hub.connect_failures >= 5, passes=400)

    assert hub.probing


async def test_a_probe_sends_nothing(hub, panel):
    """Nothing is listening, so nothing can be authenticated against. The token leaves only once the port answers."""
    await panel.sleep()
    await until(lambda: hub.connect_failures >= 3)

    assert panel.connections == 1
    assert panel.log.count("access") == 1


async def test_wake_with_a_ring_in_progress(hass, hub, panel):
    events = _events(hass)
    await panel.sleep()
    await until(lambda: not hub.session.connected)
    panel.ring_on_register = b"PP"
    panel.log.clear()

    await panel.start()
    await until(lambda: any(event["type"] == "ring" for event in events), passes=800)
    await hass.async_block_till_done()

    ring = next(event for event in events if event["type"] == "ring")
    assert ring["late"] is True
    assert ring["kind"] == "PP"
    assert ring["origin"] == ENTRANCE
    woke = next(event for event in events if event["type"] == "panel_woke")
    assert woke["mode"] == MODE_BUILDING
    assert woke["down_seconds"] >= 0
    assert hub.wakes == 1
    assert hub.last_connect_seconds is not None and hub.last_connect_seconds < 2
    # Registered before the configuration was read again: the call goes to whoever is registered.
    await until(lambda: "get-configuration" in panel.log)
    assert panel.log.index("register") < panel.log.index("get-configuration")


async def test_wake_with_a_floor_call_in_progress(hass, hub, panel):
    events = _events(hass)
    await panel.sleep()
    await until(lambda: not hub.session.connected)
    panel.ring_on_register = b"FF"

    await panel.start()
    await until(lambda: any(event["type"] == "internal_call" for event in events), passes=800)

    call = next(event for event in events if event["type"] == "internal_call")
    assert call["late"] is True
    assert call["kind"] == "FF"


async def test_wake_without_a_ring_still_reports_the_wake(hass, hub, panel):
    """A touch on the monitor's screen wakes it too."""
    events = _events(hass)
    await panel.sleep()
    await until(lambda: not hub.session.connected)

    await panel.start()
    await until(lambda: hub.wakes == 1, passes=800)
    await hass.async_block_till_done()

    assert [event["type"] for event in events] == ["panel_woke"]


async def test_a_ring_long_after_the_wake_is_not_late(hass, hub, panel, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.hub.LATE_RING_WINDOW", 0.05)
    events = _events(hass)
    await panel.sleep()
    await until(lambda: not hub.session.connected)
    await panel.start()
    await until(lambda: hub.wakes == 1, passes=800)
    await until(lambda: hub.session.connected and hub.session.registered)
    await asyncio.sleep(0.1)

    await panel.ring()
    await until(lambda: any(event["type"] == "ring" for event in events))

    assert next(event for event in events if event["type"] == "ring")["late"] is False


async def test_ring_on_a_standing_link_is_not_late(hass, hub, panel):
    events = _events(hass)

    await panel.ring()
    await until(lambda: any(event["type"] == "ring" for event in events))

    assert events[0]["late"] is False
    assert hub.wakes == 0


async def test_kit_mode_keeps_the_ladder_and_reports_no_wake(hass, hub, panel, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.hub.RECONNECT_BACKOFF", (0.05,))
    events = _events(hass)
    hub.mode_option = MODE_KIT

    await panel.drop()
    await until(lambda: hub.connects == 2, passes=800)
    await hass.async_block_till_done()

    assert not hub.probing
    assert hub.wakes == 0
    assert events == []


async def test_storm_stops_the_probe(hub):
    hub.storm = True

    assert not hub.probing


async def test_wake_event_entity_and_diagnostics(hass, panel, monkeypatch):
    """From a cold start with the monitor asleep to a late ring on the event entities."""
    cache = {**PanelConfig.from_response(CONFIGURATION).cache(), **ASLEEP}
    await panel.sleep()
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=UNIQUE_ID,
        data={CONF_HOST: panel.host, CONF_PORT: panel.port, CONF_TOKEN: "t" * 32, CONF_PANEL_CACHE: cache},
        options={CONF_RTSP_PORT: 0, CONF_PROBE_INTERVAL: 1},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    woke = registry.async_get_entity_id("event", DOMAIN, f"{UNIQUE_ID}_panel_woke")
    doorbell = registry.async_get_entity_id("event", DOMAIN, f"{UNIQUE_ID}_doorbell")
    try:
        assert hass.states.get(woke).state == "unknown"
        panel.ring_on_register = b"PP"

        await panel.start()
        await until(lambda: hass.states.get(doorbell).attributes.get("event_type") == "ring", passes=1200)

        assert hass.states.get(doorbell).attributes["late"] is True
        assert hass.states.get(woke).attributes["event_type"] == "panel_woke"
        report = await async_get_config_entry_diagnostics(hass, entry)
        assert report["link"]["wakes"] == 1
        assert report["link"]["last_connect_seconds"] < 2
        assert report["link"]["probing_while_down"] is True
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def _no_discovery(host: str, **kwargs) -> None:
    return None
