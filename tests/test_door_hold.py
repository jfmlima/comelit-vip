"""The record of door releases, and holding a door open with repeated releases."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fake_panel import until
from test_door_press import DOOR, hub, panel  # noqa: F401
from test_live_switch import _entity
from test_live_view import on  # noqa: F401

from custom_components.comelit_vip.const import BUS_EVENT
from custom_components.comelit_vip.viper.rtsp import BusGuard
from custom_components.comelit_vip.viper.session import ViperError


def _logbook(hass) -> list[dict]:
    entries: list[dict] = []
    hass.bus.async_listen("logbook_entry", lambda event: entries.append(dict(event.data)))
    return entries


async def _hold_over(hub) -> None:  # noqa: F811
    await until(lambda: not hub.holding, passes=2000)


async def test_a_release_is_recorded_with_who_how_and_how_long(hass, hub, panel):  # noqa: F811
    hass.config.language = "de"
    entries = _logbook(hass)

    await hub.async_open(DOOR, by_user=True, who="Max", entity_id="button.entrance_lock")
    await hass.async_block_till_done()

    release = hub.door_releases()[-1]
    assert (release["result"], release["door"], release["path"], release["by"]) == ("ok", "Entrance lock", "idle", "Max")
    assert release["latency_ms"] >= 0 and release["pulses"] is None
    assert entries[0]["name"] == "Entrance lock" and entries[0]["entity_id"] == "button.entrance_lock"
    assert entries[0]["message"].startswith("geöffnet von Max (idle, ")
    assert hub.latency_report()["door_release"]["idle"]["count"] == 1


async def test_a_refused_release_is_recorded_as_refused(hass, hub, panel):  # noqa: F811
    entries = _logbook(hass)
    panel.open_cause = 8

    with pytest.raises(ViperError):
        await hub.async_open(DOOR, by_user=False)
    await hass.async_block_till_done()

    release = hub.door_releases()[-1]
    assert (release["result"], release["by"]) == ("refused", "automation")
    assert "not opened, asked for by an automation (refused)" in entries[0]["message"]
    assert not hub.holding


async def test_hold_repeats_the_release_until_the_time_is_up(hass, hub, panel):  # noqa: F811
    """15 s at a release every 3 s is five releases; here a twentieth of that."""
    entries = _logbook(hass)
    ended = []
    hass.bus.async_listen(
        BUS_EVENT, lambda event: ended.append(event.data) if event.data["type"] == "door_hold_ended" else None
    )
    hub.door_hold_seconds, hub.door_hold_interval = 0.75, 0.15

    await hub.async_open(DOOR, who="Max")
    assert hub.holding and len(panel.opened) == 1  # the press is done after the first release
    await _hold_over(hub)
    await hass.async_block_till_done()

    assert 3 <= len(panel.opened) <= 5  # five on time; a slow machine may miss one or two
    record = hub.press_log[-1]
    assert record["pulses"] == len(panel.opened) and record["hold_ended"] == "time"
    assert 0.6 <= record["hold_s"] <= 1.5
    assert len(entries) == 1, "one entry a press, written when the hold is over"
    assert "held open" in entries[0]["message"] and f"with {record['pulses']} releases" in entries[0]["message"]
    assert ended[0]["pulses"] == record["pulses"]


async def test_a_second_press_makes_the_time_start_again_and_stacks_nothing(hass, hub, panel):  # noqa: F811
    hub.door_hold_seconds, hub.door_hold_interval = 0.4, 0.1

    await hub.async_open(DOOR)
    await asyncio.sleep(0.25)
    sent = len(panel.opened)
    await hub.async_open(DOOR)  # while it is held
    assert len(panel.opened) == sent, "no release of its own"
    assert len(hub._holds) == 1
    await _hold_over(hub)

    record = hub.press_log[-1]
    assert record["presses"] == 2 and len(hub.press_log) == 1
    assert 0.55 <= record["hold_s"] <= 1.5  # 0.25 s and then 0.4 s again
    assert record["pulses"] >= 4


async def test_stop_ends_the_hold_at_once(hass, hub, panel):  # noqa: F811
    hub.door_hold_seconds, hub.door_hold_interval = 5, 0.1
    await hub.async_open(DOOR)
    await asyncio.sleep(0.25)

    hub.stop_holds()
    await _hold_over(hub)
    sent = len(panel.opened)
    await asyncio.sleep(0.3)

    assert len(panel.opened) == sent
    assert hub.press_log[-1]["hold_ended"] == "stopped" and hub.press_log[-1]["hold_s"] < 1


async def test_never_longer_than_the_longest_hold(hass, hub, panel, monkeypatch):  # noqa: F811
    monkeypatch.setattr("custom_components.comelit_vip.hub.MAX_DOOR_HOLD", 0.2)
    hub.door_hold_seconds, hub.door_hold_interval = 5, 0.1

    await hub.async_open(DOOR)
    hub._holds[DOOR.key]["until"] += 100  # however the end was pushed out
    await asyncio.sleep(0.5)
    hub._holds[DOOR.key]["until"] = 0  # let it see the end
    await _hold_over(hub)

    assert hub.press_log[-1]["hold_ended"] == "time"


async def test_a_ring_during_the_hold_is_not_answered_for_a_release(hass, hub, panel):  # noqa: F811
    hub.door_hold_seconds, hub.door_hold_interval = 0.6, 0.1
    await hub.async_open(DOOR)

    await panel.ring()
    await until(lambda: hub.session.inbound_call() is not None)
    sent = len(panel.opened)
    await _hold_over(hub)

    record = hub.press_log[-1]
    assert not panel.answered, "a ring is answered by a person, never by a hold"
    assert len(panel.opened) <= sent + 1 and panel.opened_in_call == []
    assert record["pulses_skipped"] >= 1 and record["hold_ended"] == "time"
    assert panel.connections == 1, "no release went out beside the ring: the panel would have dropped us"


async def test_a_busy_bus_ends_the_hold(hass, hub, panel):  # noqa: F811
    hub.door_hold_seconds, hub.door_hold_interval = 2, 0.1
    await hub.async_open(DOOR)

    panel.open_cause = 8  # another flat's call holds the bus
    await _hold_over(hub)

    assert hub.press_log[-1]["hold_ended"] == "refused, cause 8"
    assert hub.press_log[-1]["hold_s"] < 1


async def test_a_tripped_bus_guard_means_one_release_and_no_hold(hass, hub, panel):  # noqa: F811
    entries = _logbook(hass)
    guard = BusGuard()
    hub.relay = SimpleNamespace(guard=guard, holds=0)
    guard.trip(hass.loop.time(), "test")
    hub.door_hold_seconds, hub.door_hold_interval = 2, 0.1
    try:
        await hub.async_open(DOOR)
        await asyncio.sleep(0.3)
        await hass.async_block_till_done()
    finally:
        hub.relay = None

    assert len(panel.opened) == 1 and not hub.holding
    assert hub.press_log[-1]["hold_ended"] == "bus guard tripped: one release only"
    assert len(entries) == 1


async def test_sensor_number_and_stop_button(hass, on, panel):  # noqa: F811
    hub = on.runtime_data  # noqa: F811
    sensor = _entity(hass, "sensor", "last_door_release")
    assert hass.states.get(sensor).state == "unknown"
    number = _entity(hass, "number", "door_hold")
    await hass.services.async_call("number", "set_value", {"entity_id": number, "value": 15}, blocking=True)
    assert hub.door_hold_seconds == 15
    hub.door_hold_interval = 0.1

    door = next(
        state.entity_id
        for state in hass.states.async_all("button")
        if state.attributes.get("friendly_name", "").endswith("lock")
    )
    await hass.services.async_call("button", "press", {"entity_id": door}, blocking=True)
    assert hub.holding
    stop = _entity(hass, "button", "door_hold_stop")
    assert hass.states.get(stop).attributes["holding"] is True
    await hass.services.async_call("button", "press", {"entity_id": stop}, blocking=True)
    await _hold_over(hub)
    await hass.async_block_till_done()

    state = hass.states.get(sensor)
    assert state.state not in ("unknown", "unavailable")
    assert state.attributes["result"] == "ok" and state.attributes["path"] == "idle"
    assert state.attributes["by"] == "automation" and state.attributes["door"] == "Entrance lock"
    assert state.attributes["releases"][0]["pulses"] >= 1 and len(state.attributes["releases"]) == 1
    assert hass.states.get(stop).attributes["holding"] is False

    # Kept across a restart.
    stored = hub._history()["door_presses"]
    hub.press_log.clear()
    hub.press_log.extend(stored)
    assert hub.door_releases()[-1]["result"] == "ok"
