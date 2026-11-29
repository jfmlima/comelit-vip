"""A door press: one command per press however often it is pressed, timed, and quick during a ring."""

from __future__ import annotations

import asyncio

import pytest
from fake_panel import ENTRANCE, FakePanel, until

from custom_components.comelit_vip.const import BUS_EVENT, CONNECTION_MAX_AGE
from custom_components.comelit_vip.diagnostics import async_get_config_entry_diagnostics
from custom_components.comelit_vip.hub import ComelitVipHub
from custom_components.comelit_vip.viper.models import Door
from custom_components.comelit_vip.viper.session import ViperError

DOOR = Door(0, "Entrance lock", ENTRANCE, 1)


@pytest.fixture
async def panel(socket_enabled, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.hub.async_discover", _no_discovery)
    monkeypatch.setattr("custom_components.comelit_vip.hub.IN_RING_HANGUP_DELAY", 0.1)
    monkeypatch.setattr("custom_components.comelit_vip.viper.session.IN_CALL_OPEN_WAIT", 0.05)
    monkeypatch.setattr("custom_components.comelit_vip.viper.session.ANSWER_CONFIRM_TIMEOUT", 0.3)
    panel = FakePanel()
    await panel.start()
    try:
        yield panel
    finally:
        await panel.stop()


@pytest.fixture
async def hub(hass, panel):
    hub = ComelitVipHub(hass, "entry", host=panel.host, token="t" * 32, port=panel.port, rtsp_port=0)
    await hub._connect()
    hub._supervisor = asyncio.create_task(hub._supervise(), name="test.link")
    try:
        yield hub
    finally:
        hub._stopping = True
        hub._changed.set()
        hub._urgent.set()
        hub._supervisor.cancel()
        await asyncio.gather(hub._supervisor, return_exceptions=True)
        await hass.async_block_till_done()
        await hub.session.close()


async def test_ring_is_replied_to_at_once_but_not_answered(hub, panel):
    """The reply (INVITE echo, capabilities) is what a press would otherwise have to start with."""
    await panel.ring()

    await until(lambda: panel.capabilities_received)

    assert panel.echoed
    assert not panel.answered


async def test_many_presses_one_release_during_a_ring(hass, hub, panel):
    events = []
    hass.bus.async_listen(BUS_EVENT, lambda event: events.append(dict(event.data)))
    await panel.ring()
    await until(lambda: hub._ring() is not None)

    await asyncio.gather(*(hub.async_open(DOOR) for _ in range(4)))
    await hass.async_block_till_done()

    assert panel.opened_in_call == [(ENTRANCE, 1)]
    assert panel.opened == []
    assert len(hub.press_log) == 1
    assert hub.press_log[0]["joined"] == 3
    assert hub.press_log[0]["path"] == "ring"
    assert [event["type"] for event in events].count("door_released") == 1


async def test_many_presses_one_release_when_idle(hub, panel):
    await asyncio.gather(*(hub.async_open(DOOR) for _ in range(3)))

    assert panel.opened == [(ENTRANCE, 1)]
    assert hub.press_log[0]["path"] == "idle"
    assert hub.press_log[0]["joined"] == 2


async def test_a_later_press_is_a_new_release(hub, panel):
    await hub.async_open(DOOR)
    await hub.async_open(DOOR)

    assert panel.opened == [(ENTRANCE, 1)] * 2
    assert len(hub.press_log) == 2


async def test_press_returns_before_the_hang_up(hub, panel, monkeypatch):
    """The press is done when the release is out. The hang-up follows by itself."""
    monkeypatch.setattr("custom_components.comelit_vip.hub.IN_RING_HANGUP_DELAY", 0.5)
    await panel.ring()
    await until(lambda: panel.capabilities_received)
    started = asyncio.get_running_loop().time()

    await hub.async_open(DOOR)

    assert asyncio.get_running_loop().time() - started < 0.4
    assert panel.opened_in_call == [(ENTRANCE, 1)]
    assert panel.hangups == 0
    await until(lambda: panel.hangups == 1, passes=800)
    assert set(hub.press_log[0]["steps_ms"]) == {"answered", "released"}


async def test_press_while_our_hang_up_is_under_way_waits_for_the_call_to_end(hub, panel):
    """A release on a connection of its own while the panel is still in the call is what it closes the session on."""
    panel.hangup_delay = 0.3
    await panel.ring()
    await until(lambda: hub._ring() is not None)
    await hub.async_open(DOOR)
    await until(lambda: hub._ring() is not None and hub._ring().hung_up, passes=800)

    await hub.async_open(DOOR)

    assert panel.opened_in_call == [(ENTRANCE, 1)]
    assert panel.opened == [(ENTRANCE, 1)]
    assert panel.connections == 1
    assert "call_over" in hub.press_log[1]["steps_ms"]


async def test_explicit_answer_after_a_door_press_keeps_the_call(hub, panel):
    await panel.ring()
    await until(lambda: hub._ring() is not None)
    await hub.async_open(DOOR)

    await hub.async_answer()
    await asyncio.sleep(0.3)

    assert panel.hangups == 0


async def test_press_in_an_answered_call(hub, panel):
    await panel.ring()
    await until(lambda: hub._ring() is not None)
    await hub.async_answer()

    await hub.async_open(DOOR)
    await asyncio.sleep(0.3)

    assert hub.press_log[0]["path"] == "answered_call"
    assert set(hub.press_log[0]["steps_ms"]) == {"released"}
    assert panel.hangups == 0


async def test_failed_press_is_logged_and_reported(hass, hub, panel):
    events = []
    hass.bus.async_listen(BUS_EVENT, lambda event: events.append(dict(event.data)))
    panel.open_cause = 8

    with pytest.raises(ViperError, match="busy"):
        await hub.async_open(DOOR)
    await hass.async_block_till_done()

    assert hub.press_log[0]["ok"] is False and "busy" in hub.press_log[0]["error"]
    assert events[-1]["type"] == "door_released" and events[-1]["ok"] is False
    # And the next press is not stuck behind the failed one.
    panel.open_cause = 0
    await hub.async_open(DOOR)
    assert hub.press_log[1]["ok"] is True


async def test_press_during_the_planned_recycle_goes_through(hub, panel):
    """Every 50 minutes the connection is replaced for a fresh lease. That is a reconnect, not a disconnect."""
    hub._connected_at -= CONNECTION_MAX_AGE + 1
    hub._changed.set()
    await until(lambda: (hub.planned_recycles == 1 and not hub._link_up.is_set()) or hub.connects == 2)

    await hub.async_open(DOOR)

    assert panel.opened == [(ENTRANCE, 1)]
    assert hub.disconnects == 0
    # The press may go out as soon as the new connection is registered, before it has re-read the configuration.
    await until(lambda: hub.connects == 2)
    assert panel.connections == 2


async def test_presses_are_in_the_diagnostics(hass, hub, panel, monkeypatch):
    from types import SimpleNamespace

    await hub.async_open(DOOR)
    entry = SimpleNamespace(runtime_data=hub, options={})

    report = await async_get_config_entry_diagnostics(hass, entry)

    assert report["door_presses"][0]["target"] == "Entrance lock"
    assert report["door_presses"][0]["ms"] is not None
    assert report["link"]["planned_recycles"] == 0


async def _no_discovery(host: str, **kwargs) -> None:
    return None
