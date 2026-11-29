"""The live view switch: on calls the entrance, off hangs up, and it never stays on by itself."""

from __future__ import annotations

import asyncio

import pytest
from fake_panel import ENTRANCE, until
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from test_live_view import UNIQUE_ID, _Viewer, on, panel  # noqa: F401

from custom_components.comelit_vip.const import DOMAIN, MODE_BUILDING


def _entity(hass, domain: str, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"{UNIQUE_ID}_{key}")
    assert entity_id is not None, key
    return entity_id


async def _turn(hass, state: str) -> None:
    await hass.services.async_call(
        "switch", f"turn_{state}", {"entity_id": _entity(hass, "switch", "live_view")}, blocking=True
    )


async def test_on_calls_the_entrance_and_off_hangs_up(hass, on, panel):  # noqa: F811
    hub = on.runtime_data
    switch = _entity(hass, "switch", "live_view")
    assert hass.states.get(switch).state == "off"

    await _turn(hass, "on")
    await panel.push_video(b"\x65picture", payload_type=99)

    state = hass.states.get(switch)
    assert state.state == "on" and panel.calls == 1
    assert 25 <= state.attributes["remaining_seconds"] <= 30 and state.attributes["timeout"] == 30
    assert hass.states.get(_entity(hass, "sensor", "live_until")).state not in ("unknown", "unavailable")
    assert len(hub.live_log) == 0  # still up, nothing logged yet

    await _turn(hass, "off")
    await until(lambda: panel.call_releases == [0])

    assert hass.states.get(switch).state == "off"
    assert hass.states.get(switch).attributes["remaining_seconds"] == 0
    assert hub.live_log[-1]["ended_by"] == "switched off"
    assert hub.live_log[-1]["started_by"].startswith("the live view switch")
    assert hub.relay.holds == 0


async def test_it_switches_itself_off_at_the_timeout_set_on_the_slider(hass, on, panel):  # noqa: F811
    hub = on.runtime_data
    number = _entity(hass, "number", "live_view_timeout")
    assert float(hass.states.get(number).state) == 30
    await hass.services.async_call("number", "set_value", {"entity_id": number, "value": 10}, blocking=True)
    assert hub.live_view_seconds == 10
    hub.live_view_seconds = 0.3  # the slider's 10 s would be a long test

    await _turn(hass, "on")
    await panel.push_video(b"\x65picture", payload_type=99)
    await until(lambda: hass.states.get(_entity(hass, "switch", "live_view")).state == "off", passes=800)

    assert "limit" in hub.live_log[-1]["ended_by"]
    await until(lambda: panel.call_releases == [0])
    assert hub.relay.holds == 0


async def test_a_viewer_joins_the_call_and_cannot_keep_it_past_the_timeout(hass, on, panel):  # noqa: F811
    hub = on.runtime_data
    hub.live_view_seconds = 0.4
    await _turn(hass, "on")
    viewer = _Viewer()
    hub.relay._clients.add(viewer)

    await hub.relay._ensure_call(ENTRANCE)  # the card opens the stream: it joins, no second call
    await panel.push_video(b"\x65picture", payload_type=99)
    assert panel.calls == 1

    await until(lambda: viewer.gone, passes=800)  # the timeout ends it, viewer or not
    assert hass.states.get(_entity(hass, "switch", "live_view")).state == "off"
    assert panel.calls == 1


async def test_a_viewer_alone_starts_nothing(hass, on, panel):  # noqa: F811
    from custom_components.comelit_vip.viper.rtsp import RelayClosedError

    with pytest.raises(RelayClosedError):
        await on.runtime_data.relay._ensure_call(ENTRANCE)

    assert panel.calls == 0
    assert hass.states.get(_entity(hass, "switch", "live_view")).state == "off"


async def test_a_ring_switches_it_off_at_once(hass, on, panel):  # noqa: F811
    hub = on.runtime_data
    await _turn(hass, "on")

    await panel.ring()
    await until(lambda: hass.states.get(_entity(hass, "switch", "live_view")).state == "off")

    assert hub.live_log[-1]["ended_by"] == "a call came in"
    assert hub.relay.holds == 0


async def test_panel_release_switches_it_off(hass, on, panel):  # noqa: F811
    await _turn(hass, "on")
    await panel.push_video(b"\x65picture", payload_type=99)

    await panel.end_call(0)
    await until(lambda: hass.states.get(_entity(hass, "switch", "live_view")).state == "off")

    assert on.runtime_data.relay.holds == 0
    assert panel.calls == 1  # not called again


async def test_refusals_leave_it_off_and_say_why(hass, on, panel):  # noqa: F811
    hub = on.runtime_data
    switch = _entity(hass, "switch", "live_view")

    hub.live_view = False
    with pytest.raises(HomeAssistantError, match="switched off"):
        await _turn(hass, "on")
    hub.live_view = True

    hub.mode_option = MODE_BUILDING
    with pytest.raises(HomeAssistantError, match="Building mode"):
        await _turn(hass, "on")
    hub.mode_option = "kit"

    hub.relay.guard.trip(asyncio.get_running_loop().time(), "a test")
    with pytest.raises(HomeAssistantError, match="bus guard"):
        await _turn(hass, "on")
    hub.relay.guard.blocked_until = 0.0

    panel.refuse_call_cause = 8
    with pytest.raises(HomeAssistantError, match="busy"):
        await _turn(hass, "on")

    assert hass.states.get(switch).state == "off"
    assert hub.relay.holds == 0 and panel.calls == 1


async def test_timeout_is_capped_by_what_the_bus_guard_allows(hass, on, panel):  # noqa: F811
    hub = on.runtime_data
    hub.live_view_seconds = 120
    hub.relay.guard.budget = 20

    await _turn(hass, "on")

    assert 15 <= hass.states.get(_entity(hass, "switch", "live_view")).attributes["remaining_seconds"] <= 20
    await _turn(hass, "off")
