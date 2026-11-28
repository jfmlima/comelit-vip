"""Keeping the link: keep-awake, recovery, the monitor's mode, and a door press with the link down."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket

import pytest
from fake_panel import ENTRANCE, FakePanel, until
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.comelit_vip.const import (
    CONF_KEEPALIVE_INTERVAL,
    CONF_MONITOR_MODE,
    CONF_RECONNECT_MAX,
    CONF_RTSP_PORT,
    CONF_TOKEN,
    DEFAULT_RECONNECT_MAX,
    DOMAIN,
    KEEPALIVE_INTERVAL,
    KIT_KEEPALIVE_INTERVAL,
    MODE_BUILDING,
    MODE_KIT,
    MODE_UNKNOWN,
    STORM_COUNT,
    reconnect_delay,
)
from custom_components.comelit_vip.diagnostics import async_get_config_entry_diagnostics
from custom_components.comelit_vip.hub import ComelitVipHub, PanelAsleepError
from custom_components.comelit_vip.viper.models import Door, find_pm_always_on
from custom_components.comelit_vip.viper.session import ViperError

UNIQUE_ID = "aa:bb:cc:dd:ee:ff"
DOOR = Door(0, "Entrance lock", ENTRANCE, 1)


@pytest.fixture
async def panel(socket_enabled):
    """A panel listening on a free port."""
    panel = FakePanel()
    await panel.start()
    try:
        yield panel
    finally:
        await panel.stop()


@pytest.fixture
def no_discovery(monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.config_flow.async_discover", _no_discovery)
    monkeypatch.setattr("custom_components.comelit_vip.hub.async_discover", _no_discovery)


@pytest.fixture
async def hub(hass, panel, no_discovery):
    """A hub for that panel, not yet connected and with no supervisor."""
    hub = ComelitVipHub(hass, "entry", host=panel.host, token="t" * 32, port=panel.port, rtsp_port=0)
    try:
        yield hub
    finally:
        hub._stopping = True
        hub._changed.set()
        hub._urgent.set()
        if hub._supervisor is not None:
            hub._supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await hub._supervisor
        await hub.session.close()


async def _supervise(hub: ComelitVipHub) -> None:
    await hub._connect()
    hub._supervisor = asyncio.create_task(hub._supervise(), name="test.link")


# ------------------------------------------------------------------ backoff
def test_backoff_steps_then_cap():
    assert [reconnect_delay(attempt, 30) for attempt in range(6)] == [5, 10, 20, 30, 30, 30]


def test_backoff_cap_is_configurable():
    assert [reconnect_delay(attempt, 5) for attempt in range(4)] == [5, 5, 5, 5]
    assert [reconnect_delay(attempt, 600) for attempt in range(9)] == [5, 10, 20, 30, 60, 120, 240, 480, 600]


# --------------------------------------------------------------------- mode
@pytest.mark.parametrize(
    ("document", "expected"),
    [
        ({"sbc": {"pm-always-on": False}}, False),
        ({"vip": {"deep": [{"sbc": {"pm-always-on": True}}]}}, True),
        ({"sbc": {"pm-always-on": "yes"}}, None),
        ({"vip": {}}, None),
        ("not a document", None),
    ],
)
def test_pm_always_on_found_anywhere(document, expected):
    assert find_pm_always_on(document) is expected


async def test_mode_unknown_keeps_upstream_timing(hub):
    await hub._connect()

    assert hub.pm_always_on is None
    assert hub.mode == MODE_UNKNOWN
    assert hub.keepalive_interval == KEEPALIVE_INTERVAL
    assert hub.reconnect_max == DEFAULT_RECONNECT_MAX


async def test_always_on_off_is_building_mode(hub, panel):
    """A sleeping monitor: no keep-awake traffic, and quick reconnects so a call finds Home Assistant back."""
    panel.extra_configuration["sbc"] = {"pm-always-on": False}

    await hub._connect()

    assert hub.mode == MODE_BUILDING
    assert hub.keepalive_interval == KEEPALIVE_INTERVAL
    assert hub.probing


async def test_always_on_is_kit_mode(hub, panel):
    panel.extra_configuration["sbc"] = {"pm-always-on": True}

    await hub._connect()

    assert hub.mode == MODE_KIT
    assert hub.keepalive_interval == KIT_KEEPALIVE_INTERVAL
    assert hub.reconnect_max == DEFAULT_RECONNECT_MAX
    assert not hub.probing


async def test_options_override_the_mode(hub, panel):
    panel.extra_configuration["sbc"] = {"pm-always-on": False}
    hub.mode_option = MODE_KIT
    hub.keepalive_option = 45.0
    hub.reconnect_option = 120.0

    await hub._connect()

    assert hub.mode == MODE_KIT
    assert hub.mode_source == "option"
    assert hub.keepalive_interval == 45.0
    assert hub.reconnect_max == 120.0


# --------------------------------------------------------------- keep-awake
async def test_kit_mode_probes_a_quiet_panel(hub, panel, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.hub.KIT_KEEPALIVE_INTERVAL", 0.05)
    hub.mode_option = MODE_KIT
    await _supervise(hub)

    await until(lambda: panel.server_infos >= 4, passes=800)

    assert hub.probes >= 3
    assert panel.connections == 1


async def test_building_mode_does_not_probe_early(hub, panel):
    panel.extra_configuration["sbc"] = {"pm-always-on": False}
    await _supervise(hub)
    await asyncio.sleep(0.2)

    assert hub.probes == 0
    assert panel.server_infos == 1  # the one read at connect


# ------------------------------------------------------------------- storms
async def test_closes_by_the_panel_are_a_storm_not_an_auth_failure(hub, panel, monkeypatch, caplog):
    monkeypatch.setattr("custom_components.comelit_vip.hub.RECONNECT_BACKOFF", (0,))
    await _supervise(hub)

    with caplog.at_level(logging.WARNING, logger="custom_components.comelit_vip.hub"):
        for count in range(1, STORM_COUNT + 1):
            await panel.drop()
            await until(lambda count=count: hub.disconnects >= count)
            await until(hub._link_up.is_set)

    assert hub.storm
    assert hub.storms == 1
    assert hub.last_disconnect_reason == "closed_by_panel"
    assert hub._auth_failures == 0
    assert "not an authentication failure" in caplog.text
    assert hub.connects == STORM_COUNT + 1


async def test_one_close_is_not_a_storm(hub, panel, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.hub.RECONNECT_BACKOFF", (0,))
    await _supervise(hub)

    await panel.drop()
    await until(lambda: hub.connects == 2)

    assert not hub.storm
    assert hub.disconnects == 1


# ------------------------------------------------- a press with the link down
async def test_press_reconnects_at_once_and_opens(hub, panel, monkeypatch):
    """The backoff says a minute. The press does not wait for it."""
    monkeypatch.setattr("custom_components.comelit_vip.hub.RECONNECT_BACKOFF", (60,))
    hub.reconnect_option = 60.0
    hub.mode_option = MODE_KIT  # no wake probe, so only the press can bring the link back
    await _supervise(hub)
    await panel.sleep()
    await until(lambda: not hub.session.connected)
    await panel.start()
    started = asyncio.get_running_loop().time()

    await hub.async_open(DOOR)

    assert panel.opened == [(ENTRANCE, 1)]
    assert asyncio.get_running_loop().time() - started < 5
    assert hub.connects == 2


async def test_press_retries_until_the_panel_is_back(hub, panel, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.hub.RECONNECT_BACKOFF", (60,))
    monkeypatch.setattr("custom_components.comelit_vip.hub.ON_DEMAND_RETRY_GAP", 0.05)
    hub.mode_option = MODE_KIT
    await _supervise(hub)
    await panel.sleep()
    await until(lambda: not hub.session.connected)
    press = asyncio.create_task(hub.async_open(DOOR))
    await until(lambda: hub.connect_failures >= 3)

    await panel.start()
    await press

    assert panel.opened == [(ENTRANCE, 1)]


async def test_press_fails_loudly_and_queues_nothing(hub, panel, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.hub.RECONNECT_BACKOFF", (0.05,))
    monkeypatch.setattr("custom_components.comelit_vip.hub.ON_DEMAND_CONNECT", 0.3)
    monkeypatch.setattr("custom_components.comelit_vip.hub.ON_DEMAND_RETRY_GAP", 0.05)
    await _supervise(hub)
    await panel.sleep()
    await until(lambda: not hub.session.connected)

    with pytest.raises(ViperError, match="nothing was sent"):
        await hub.async_open(DOOR)

    await panel.start()
    await until(lambda: hub.session.connected and hub.session.registered, passes=800)
    await asyncio.sleep(0.1)
    assert panel.opened == []


async def test_building_mode_press_fails_fast_as_asleep(hub, panel, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.hub.ON_DEMAND_CONNECT_BUILDING", 0.2)
    monkeypatch.setattr("custom_components.comelit_vip.hub.ON_DEMAND_RETRY_GAP", 0.05)
    panel.extra_configuration["sbc"] = {"pm-always-on": False}
    await _supervise(hub)
    await panel.sleep()
    await until(lambda: not hub.session.connected)
    started = asyncio.get_running_loop().time()

    with pytest.raises(PanelAsleepError, match="asleep"):
        await hub.async_open(DOOR)

    assert asyncio.get_running_loop().time() - started < 2
    assert panel.opened == []


async def test_press_without_a_supervisor_is_refused(hub):
    with pytest.raises(ViperError, match="not connected"):
        await hub.async_open(DOOR)


# ----------------------------------------------------------------- entities
@pytest.fixture
async def entry(hass, panel, no_discovery, monkeypatch):
    """The integration, set up against that panel."""
    monkeypatch.setattr("custom_components.comelit_vip.hub.RECONNECT_BACKOFF", (0.05,))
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
    try:
        yield entry
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


def _entity(hass, domain: str, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"{UNIQUE_ID}_{key}")
    assert entity_id is not None, key
    return entity_id


async def test_link_entities(hass, entry, panel):
    connection = _entity(hass, "binary_sensor", "connection")
    last_connected = _entity(hass, "sensor", "last_connected")
    door = _entity(hass, "button", DOOR.key)

    assert hass.states.get(connection).state == "on"
    assert hass.states.get(last_connected).state not in ("unknown", "unavailable")

    await panel.sleep()
    await until(lambda: hass.states.get(connection).state == "off")

    state = hass.states.get(connection)
    assert state.attributes["disconnects"] == 1
    assert state.attributes["last_disconnect_reason"] == "closed_by_panel"
    # Home Assistant drops a press on an unavailable entity without a word.
    assert hass.states.get(door).state != "unavailable"
    assert hass.states.get(last_connected).state != "unavailable"


async def test_always_on_sensor_reports_the_flag(hass, panel, no_discovery):
    panel.extra_configuration["sbc"] = {"pm-always-on": False}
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
    try:
        state = hass.states.get(_entity(hass, "binary_sensor", "always_on"))
        assert state.state == "off"
        assert state.attributes["mode"] == MODE_BUILDING
        assert state.attributes["sleeps_between_calls"] is True
        assert state.attributes["probing_while_down"] is True
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_failed_press_raises_and_notifies(hass, entry, panel, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.hub.ON_DEMAND_CONNECT", 0.2)
    monkeypatch.setattr("custom_components.comelit_vip.hub.ON_DEMAND_RETRY_GAP", 0.05)
    door = _entity(hass, "button", DOOR.key)
    await panel.sleep()
    await until(lambda: not entry.runtime_data.session.connected)

    with pytest.raises(HomeAssistantError, match="nothing was sent"):
        await hass.services.async_call("button", "press", {"entity_id": door}, blocking=True)

    notifications = hass.data["persistent_notification"]
    assert any("not opened" in item["title"] for item in notifications.values())
    assert panel.opened == []

    await panel.start()
    await hass.services.async_call("button", "press", {"entity_id": door}, blocking=True)

    assert panel.opened == [(ENTRANCE, 1)]
    assert not hass.data["persistent_notification"]


async def test_building_mode_press_says_asleep(hass, entry, panel, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.hub.ON_DEMAND_CONNECT_BUILDING", 0.2)
    monkeypatch.setattr("custom_components.comelit_vip.hub.ON_DEMAND_RETRY_GAP", 0.05)
    entry.runtime_data.mode_option = MODE_BUILDING
    door = _entity(hass, "button", DOOR.key)
    await panel.sleep()
    await until(lambda: not entry.runtime_data.session.connected)

    with pytest.raises(HomeAssistantError) as raised:
        await hass.services.async_call("button", "press", {"entity_id": door}, blocking=True)

    assert raised.value.translation_key == "panel_asleep"


async def test_reconnect_button(hass, entry, panel, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.hub.RECONNECT_BACKOFF", (60,))
    hub = entry.runtime_data
    hub._attempt = 0
    hub.mode_option = MODE_KIT
    button = _entity(hass, "button", "reconnect")
    await panel.sleep()
    await until(lambda: not hub.session.connected)
    await panel.start()

    await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)

    assert hub.session.connected and hub.session.registered


async def test_diagnostics_report_the_link_and_hide_cloud_settings(hass, entry, panel):
    hub = entry.runtime_data
    hub.config.raw["viper-p2p"] = {"mqtt": {"password": "hunter2"}}

    report = await async_get_config_entry_diagnostics(hass, entry)

    assert report["link"]["connects"] == 1
    assert report["link"]["disconnects"] == 0
    assert report["link"]["seconds_since_last_rx"] is not None
    assert report["monitor_mode"]["mode"] == MODE_UNKNOWN
    assert report["server_info"]["model"] == "MSVF"
    assert "hunter2" not in str(report)


async def test_options_set_mode_and_leave_timing_to_it(hass, entry):
    result = await hass.config_entries.options.async_init(entry.entry_id)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        free_port = sock.getsockname()[1]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_MONITOR_MODE: MODE_BUILDING, CONF_RTSP_PORT: free_port}
    )
    await hass.async_block_till_done()

    assert result["data"][CONF_MONITOR_MODE] == MODE_BUILDING
    assert CONF_KEEPALIVE_INTERVAL not in result["data"]
    assert CONF_RECONNECT_MAX not in result["data"]
    hub = entry.runtime_data
    assert hub.mode == MODE_BUILDING
    assert hub.probing


async def _no_discovery(host: str, **kwargs) -> None:
    return None
