"""The shipped blueprints: they load, they validate, and the notification one does what it says."""

from __future__ import annotations

from pathlib import Path

import pytest
from homeassistant.components import automation
from homeassistant.components.blueprint import models
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
from homeassistant.util import yaml as yaml_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

ROOT = Path(__file__).parent.parent
BLUEPRINTS = ROOT / "blueprints" / "automation" / "comelit_vip"


def _blueprint(name: str) -> models.Blueprint:
    data = yaml_util.load_yaml_dict(str(BLUEPRINTS / name))
    return models.Blueprint(
        data, expected_domain="automation", path=name, schema=automation.config.AUTOMATION_BLUEPRINT_SCHEMA
    )


async def _automation(hass, name: str, inputs: dict) -> None:
    """Set up one automation from a blueprint, as Home Assistant would from the UI."""
    config = models.BlueprintInputs(_blueprint(name), {"use_blueprint": {"path": name, "input": inputs}}).async_substitute()
    config = {key: value for key, value in config.items() if key != "use_blueprint"}
    assert await async_setup_component(hass, "automation", {"automation": [{"alias": name, **config}]})
    await hass.async_block_till_done()
    assert len(hass.states.async_entity_ids("automation")) == 1


@pytest.mark.parametrize("name", ["ring_notification.yaml", "responder.yaml"])
def test_blueprints_load(name):
    blueprint = _blueprint(name)

    assert blueprint.domain == "automation"
    assert blueprint.metadata["source_url"].endswith(name)


def test_intercom_view_is_yaml():
    view = yaml_util.parse_yaml((ROOT / "docs" / "intercom-view.yaml").read_text())

    assert view[0]["path"] == "intercom"
    assert view[0]["cards"][0]["cards"][0]["media"] == "video,audio,microphone"


async def test_ring_notification_updates_one_notification_and_routes_taps(hass):
    sent = async_mock_service(hass, "notify", "mobile_app_phone")
    done = async_mock_service(hass, "comelit_vip", "ring_action")
    phone_entry = MockConfigEntry(domain="mobile_app")
    phone_entry.add_to_hass(hass)
    phone = dr.async_get(hass).async_get_or_create(
        config_entry_id=phone_entry.entry_id, identifiers={("mobile_app", "phone")}, name="Phone"
    )
    await _automation(hass, "ring_notification.yaml", {"notify_devices": [phone.id], "quick_replies": ["Komme.", "Paket."]})

    if True:
        ring = {"type": "ring", "ring_id": "abc123", "seconds_since_last_ring": None}
        hass.bus.async_fire("comelit_vip_event", ring)
        await hass.async_block_till_done()
        hass.bus.async_fire(
            "comelit_vip_event",
            {
                "type": "ring_preview",
                "stage": "picture",
                "ring_id": "abc123",
                "seconds_since_last_ring": None,
                "snapshot_url": "/media/local/comelit_vip/ring-1.jpg",
            },
        )
        hass.bus.async_fire(
            "comelit_vip_event",
            {
                "type": "ring_preview",
                "stage": "clip",
                "ring_id": "abc123",
                "seconds_since_last_ring": None,
                "snapshot_url": "/media/local/comelit_vip/ring-1.jpg",
                "video_url": "/media/local/comelit_vip/ring-1.mp4",
            },
        )
        await hass.async_block_till_done()
        hass.bus.async_fire("comelit_vip_event", {"type": "ring", "ring_id": "def456", "seconds_since_last_ring": 3})
        hass.bus.async_fire("mobile_app_notification_action", {"action": "CVIP|abc123|open_door"})
        hass.bus.async_fire("mobile_app_notification_action", {"action": "CVIP|abc123|quick_reply|2"})
        hass.bus.async_fire("mobile_app_notification_action", {"action": "SOMETHING_ELSE"})
        hass.bus.async_fire("comelit_vip_event", {"type": "call_ended", "answered": False})
        await hass.async_block_till_done()

    text, picture, clip, ended = (call.data for call in sent)  # the ring 3 s later was not announced again
    assert {call.data["data"]["tag"] for call in sent} == {"comelit-ring"}  # one notification, updated
    assert text["title"] == "Türklingel" and "image" not in text["data"]
    assert picture["data"]["image"].endswith("ring-1.jpg")
    assert clip["data"]["video"].endswith("ring-1.mp4")
    actions = text["data"]["actions"]
    assert [item["action"] for item in actions] == [
        "CVIP|abc123|answer",
        "CVIP|abc123|open_door",
        "CVIP|abc123|quick_reply|1",
        "CVIP|abc123|quick_reply|2",
        "URI",
    ]
    assert actions[1]["authenticationRequired"] is True
    assert text["data"]["clickAction"] == "/lovelace/intercom"
    assert "actions" not in ended["data"] and "Niemand" in ended["message"]
    # Taps go to the integration, which does each once and only for its ring.
    assert [(call.data["ring_id"], call.data["action"], call.data["reply"]) for call in done] == [
        ("abc123", "open_door", 1),
        ("abc123", "quick_reply", 2),
    ]


async def test_responder_waits_and_then_starts_the_conversation_only_if_still_ringing(hass):
    started = async_mock_service(hass, "assist_satellite", "start_conversation")
    inputs = {
        "satellite": "assist_satellite.entrance",
        "responder_switch": "switch.responder",
        "call_sensor": "sensor.call",
        "answer_delay": 3,
        "instructions": "Be brief.",
    }
    await _automation(hass, "responder.yaml", inputs)
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    async def _ring_and_wait() -> None:
        hass.bus.async_fire("comelit_vip_event", {"type": "ring", "ring_id": "abc"})
        await hass.async_block_till_done()
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=4))
        await hass.async_block_till_done()

    hass.states.async_set("switch.responder", "off")
    hass.states.async_set("sensor.call", "ringing")
    await _ring_and_wait()
    assert started == []  # the switch is off

    hass.states.async_set("switch.responder", "on")
    hass.states.async_set("sensor.call", "idle")  # a resident answered meanwhile
    await _ring_and_wait()
    assert started == []

    hass.states.async_set("sensor.call", "ringing")
    await _ring_and_wait()
    assert len(started) == 1
    assert started[0].data["entity_id"] == ["assist_satellite.entrance"]
    assert started[0].data["extra_system_prompt"].startswith("Be brief.")
    assert "unknown" not in started[0].data["extra_system_prompt"]  # no classification asked for
