"""Starting while the monitor is off the network, from the address books of an earlier connection."""

from __future__ import annotations

import pytest
from fake_panel import CONFIGURATION, ENTRANCE, FakePanel, until
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.comelit_vip.const import CONF_PANEL_CACHE, CONF_RTSP_PORT, CONF_TOKEN, DOMAIN, MODE_BUILDING
from custom_components.comelit_vip.viper.models import PanelConfig

UNIQUE_ID = "aa:bb:cc:dd:ee:ff"


@pytest.fixture
async def panel(socket_enabled, monkeypatch):
    """A panel listening on a free port."""
    monkeypatch.setattr("custom_components.comelit_vip.hub.async_discover", _no_discovery)
    monkeypatch.setattr("custom_components.comelit_vip.hub.RECONNECT_BACKOFF", (0.05,))
    panel = FakePanel()
    await panel.start()
    try:
        yield panel
    finally:
        await panel.stop()


def _entry(hass, panel, **data) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=UNIQUE_ID,
        data={CONF_HOST: panel.host, CONF_PORT: panel.port, CONF_TOKEN: "t" * 32, **data},
        options={CONF_RTSP_PORT: 0},
    )
    entry.add_to_hass(hass)
    return entry


def test_cache_rebuilds_the_configuration_and_drops_the_rest():
    response = {
        **CONFIGURATION,
        "sbc": {"pm-always-on": False},
        "viper-p2p": {"mqtt": {"password": "hunter2"}},
    }
    response["vip"] = {
        **CONFIGURATION["vip"],
        "user-parameters": {
            **CONFIGURATION["vip"]["user-parameters"],
            "actuator-address-book": [{"id": 3, "name": "Gate", "apt-address": "SBIO0255", "module-index": 255}],
        },
    }
    config = PanelConfig.from_response(response)

    cache = config.cache()
    rebuilt = PanelConfig.from_response(cache)

    assert "hunter2" not in str(cache)
    assert "viper-p2p" not in cache
    assert cache["sbc"] == {"pm-always-on": False}
    assert (rebuilt.source, rebuilt.entrances, rebuilt.doors, rebuilt.actuators) == (
        config.source,
        config.entrances,
        config.doors,
        config.actuators,
    )
    assert rebuilt.actuators[0].module_index == 255


async def test_first_connection_stores_the_address_books(hass, panel):
    entry = _entry(hass, panel)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    try:
        assert PanelConfig.from_response(entry.data[CONF_PANEL_CACHE]).entrance == ENTRANCE
        assert entry.data[CONF_TOKEN] == "t" * 32
    finally:
        await hass.config_entries.async_unload(entry.entry_id)


async def test_without_stored_books_setup_waits_for_the_monitor(hass, panel):
    await panel.sleep()
    entry = _entry(hass, panel)

    assert not await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    await hass.config_entries.async_unload(entry.entry_id)


async def test_starts_asleep_and_connects_when_the_monitor_wakes(hass, panel):
    cache = {**PanelConfig.from_response(CONFIGURATION).cache(), "sbc": {"pm-always-on": False}}
    await panel.sleep()
    entry = _entry(hass, panel, **{CONF_PANEL_CACHE: cache})

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    try:
        hub = entry.runtime_data
        registry = er.async_get(hass)
        connection = registry.async_get_entity_id("binary_sensor", DOMAIN, f"{UNIQUE_ID}_connection")
        door = registry.async_get_entity_id("button", DOMAIN, f"{UNIQUE_ID}_door_0_{ENTRANCE}_1")
        assert hub.mode == MODE_BUILDING
        assert hass.states.get(connection).state == "off"
        assert hass.states.get(door).state != "unavailable"
        assert registry.async_get_entity_id("camera", DOMAIN, f"{UNIQUE_ID}_camera_{ENTRANCE}") is not None

        await panel.start()
        await until(lambda: hass.states.get(connection).state == "on", passes=800)

        await hass.services.async_call("button", "press", {"entity_id": door}, blocking=True)
        assert panel.opened == [(ENTRANCE, 1)]
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def _no_discovery(host: str, **kwargs) -> None:
    return None
