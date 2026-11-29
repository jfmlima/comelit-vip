"""What a call was: missed, answered here, answered elsewhere. And the entities that show it."""

from __future__ import annotations

import pytest
from fake_panel import ENTRANCE, FakePanel, until
from homeassistant.const import CONF_HOST, CONF_PORT, EntityCategory
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.comelit_vip.const import BUS_EVENT, CONF_RTSP_PORT, CONF_TOKEN, DOMAIN
from custom_components.comelit_vip.diagnostics import async_get_config_entry_diagnostics

UNIQUE_ID = "aa:bb:cc:dd:ee:ff"


@pytest.fixture
async def panel(socket_enabled, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.hub.async_discover", _no_discovery)
    monkeypatch.setattr("custom_components.comelit_vip.viper.session.ANSWER_CONFIRM_TIMEOUT", 0.3)
    panel = FakePanel()
    await panel.start()
    try:
        yield panel
    finally:
        await panel.stop()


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


def _entity(hass, domain: str, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"{UNIQUE_ID}_{key}")
    assert entity_id is not None, key
    return entity_id


def _events(hass) -> list[dict]:
    seen: list[dict] = []

    @callback
    def _keep(event) -> None:  # a callback, so that the events arrive in the order they were fired
        seen.append(dict(event.data))

    hass.bus.async_listen(BUS_EVENT, _keep)
    return seen


async def _types(hass, events: list[dict], count: int) -> list[str]:
    await until(lambda: len(events) >= count)
    await hass.async_block_till_done()
    return [event["type"] for event in events]


async def test_unanswered_ring_is_a_missed_call(hass, entry, panel):
    events = _events(hass)
    state = _entity(hass, "sensor", "call_state")
    connection = await panel.ring()
    await until(lambda: hass.states.get(state).state == "ringing")

    await panel.release(connection, 0)

    assert await _types(hass, events, 3) == ["ring", "missed_call", "call_ended"]
    assert events[2]["answered"] is False
    assert events[2]["duration"] is not None
    # The end of a ring names the ring, so that whoever announced it finds its notification again.
    assert events[2]["ring_id"] == events[0]["ring_id"] and events[2]["kind"] == "PP" and events[2]["call_type"] == "ring"
    assert events[1]["kind"] == "PP"
    assert hass.states.get(state).state == "idle"
    assert hass.states.get(_entity(hass, "sensor", "last_missed")).state not in ("unknown", "unavailable")
    assert hass.states.get(_entity(hass, "sensor", "last_ring")).state not in ("unknown", "unavailable")
    recent = hass.states.get(state).attributes["recent_calls"]
    assert recent[-1]["type"] == "ring" and recent[-1]["answered_here"] is False


async def test_ring_another_station_took(hass, entry, panel):
    events = _events(hass)
    connection = await panel.ring()
    await until(lambda: bool(events))

    await panel.release(connection, 10)

    assert await _types(hass, events, 3) == ["ring", "answered_elsewhere", "call_ended"]
    assert hass.states.get(_entity(hass, "sensor", "last_missed")).state == "unknown"


async def test_ring_answered_here(hass, entry, panel):
    events = _events(hass)
    state = _entity(hass, "sensor", "call_state")
    await panel.ring()
    await until(lambda: bool(events))

    await hass.services.async_call("button", "press", {"entity_id": _entity(hass, "button", "answer")}, blocking=True)
    await until(lambda: hass.states.get(state).state == "answered")
    await hass.services.async_call("button", "press", {"entity_id": _entity(hass, "button", "hang_up")}, blocking=True)

    assert await _types(hass, events, 3) == ["ring", "answered", "call_ended"]
    assert events[2]["answered"] is True
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["recent_calls"][-1]["answered_here"] is True
    assert report["call_state"] == "idle"


async def test_floor_call_has_its_own_event(hass, entry, panel):
    events = _events(hass)
    connection = await panel.ring(tag=b"FF")
    await until(lambda: bool(events))
    await panel.release(connection, 0)

    assert await _types(hass, events, 3) == ["floor_call", "missed_call", "call_ended"]
    assert events[0]["kind"] == "FF"
    assert "ring_id" not in events[2] and events[2]["kind"] == "FF" and events[2]["call_type"] == "floor_call"
    # Only a visitor at an entrance counts as the last ring.
    assert hass.states.get(_entity(hass, "sensor", "last_ring")).state == "unknown"
    doorbell = hass.states.get(_entity(hass, "event", "doorbell"))
    assert "floor_call" in doorbell.attributes["event_types"]


async def test_door_press_in_a_ring_counts_as_answered(hass, entry, panel, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.hub.IN_RING_HANGUP_DELAY", 0.05)
    monkeypatch.setattr("custom_components.comelit_vip.viper.session.IN_CALL_OPEN_WAIT", 0.05)
    events = _events(hass)
    await panel.ring()
    await until(lambda: bool(events))

    await hass.services.async_call(
        "button", "press", {"entity_id": _entity(hass, "button", f"door_0_{ENTRANCE}_1")}, blocking=True
    )

    assert await _types(hass, events, 4) == ["ring", "answered", "door_released", "call_ended"]
    released = events[2]
    assert released["ok"] is True and released["path"] == "ring"
    assert released["ms"] >= 0 and "released" in released["steps_ms"]


async def test_door_buttons_stay_away_from_voice_assistants(hass, entry):
    """An entity with a category is not exposed to Assist, Google or Alexa by default."""
    registry = er.async_get(hass)
    door = registry.async_get(_entity(hass, "button", f"door_0_{ENTRANCE}_1"))
    answer = registry.async_get(_entity(hass, "button", "answer"))

    assert door.entity_category is EntityCategory.CONFIG
    assert door.domain == "button"  # never a lock: "unlock all" must not reach it
    assert answer.entity_category is None


async def _no_discovery(host: str, **kwargs) -> None:
    return None
