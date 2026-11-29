"""The shipped blueprints: they load, they validate, and the notification one does what it says."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from homeassistant.components import automation
from homeassistant.components.blueprint import models
from homeassistant.core import SupportsResponse
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homeassistant.util import yaml as yaml_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed, async_mock_service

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


async def _phone(hass) -> str:
    phone_entry = MockConfigEntry(domain="mobile_app")
    phone_entry.add_to_hass(hass)
    return (
        dr.async_get(hass)
        .async_get_or_create(config_entry_id=phone_entry.entry_id, identifiers={("mobile_app", "phone")}, name="Phone")
        .id
    )


PP = {"entry_id": "e1", "ring_id": "abc123", "seconds_since_last_ring": None, "kind": "PP"}


async def _fire(hass, *events: dict) -> None:
    for event in events:
        kind = "mobile_app_notification_action" if "action" in event else "comelit_vip_event"
        hass.bus.async_fire(kind, event)
        await hass.async_block_till_done()


async def test_ring_notification_updates_one_notification_and_routes_taps(hass):
    sent = async_mock_service(hass, "notify", "mobile_app_phone")
    done = async_mock_service(hass, "comelit_vip", "ring_action")
    await _automation(
        hass, "ring_notification.yaml", {"notify_devices": [await _phone(hass)], "quick_replies": ["Komme.", "Paket."]}
    )

    await _fire(
        hass,
        {"type": "ring", **PP},
        {"type": "ring_preview", "stage": "picture", **PP, "snapshot_url": "/media/local/comelit_vip/ring-1.jpg"},
        {
            "type": "ring_preview",
            "stage": "clip",
            **PP,
            "snapshot_url": "/media/local/comelit_vip/ring-1.jpg",
            "video_url": "/media/local/comelit_vip/ring-1.mp4",
        },
        {"action": "CVIP|e1|abc123|open_door"},
        {"action": "CVIP|e1|abc123|quick_reply|2"},
        {"action": "SOMETHING_ELSE"},
        {"action": "CVIP|abc123|answer"},  # the format of 0.3.0, too short now: ignored
        {"type": "call_ended", **PP, "answered": False, "cause": 0},
    )

    text, picture, clip, ended = (call.data for call in sent)
    assert {call.data["data"]["tag"] for call in sent} == {"comelit-ring-abc123"}  # one notification, updated
    assert text["title"] == "Türklingel" and "image" not in text["data"]
    assert text["data"]["push"] == {"interruption-level": "time-sensitive"} and "alert_once" not in text["data"]
    assert picture["data"]["image"].endswith("ring-1.jpg") and picture["data"]["alert_once"] is True
    assert clip["data"]["video"].endswith("ring-1.mp4") and clip["data"]["image"].endswith("ring-1.jpg")
    assert "attachment" not in clip["data"]
    actions = text["data"]["actions"]
    assert [item["action"] for item in actions] == [
        "CVIP|e1|abc123|answer",
        "CVIP|e1|abc123|open_door",
        "CVIP|e1|abc123|quick_reply|1",
        "CVIP|e1|abc123|quick_reply|2",
        "URI",
    ]
    assert actions[1]["authenticationRequired"] is True and "uri" not in actions[0]
    assert text["data"]["clickAction"] == "/lovelace/intercom" and text["data"]["url"] == "/lovelace/intercom"
    assert "actions" not in ended["data"] and ended["message"] == "Niemand hat geöffnet."
    # Taps go to the integration, which does each once and only for its ring.
    assert [dict(call.data) for call in done] == [
        {"entry_id": "e1", "ring_id": "abc123", "action": "open_door"},
        {"entry_id": "e1", "ring_id": "abc123", "action": "quick_reply", "reply": "2"},
    ]


@pytest.mark.parametrize(
    ("end", "message"),
    [
        ({"answered": False, "cause": 0}, "Niemand hat geöffnet."),
        ({"answered": False, "cause": 10}, "Am Monitor angenommen."),
        ({"answered": True, "cause": 0}, "Gespräch beendet."),
    ],
)
async def test_the_end_of_a_ring_says_how_it_ended(hass, end, message):
    sent = async_mock_service(hass, "notify", "mobile_app_phone")
    await _automation(hass, "ring_notification.yaml", {"notify_devices": [await _phone(hass)]})

    await _fire(hass, {"type": "ring", **PP}, {"type": "call_ended", **PP, **end})

    assert [call.data["message"] for call in sent] == ["Es klingelt an der Tür.", message]


async def test_calls_that_are_not_an_announced_ring_get_no_ending(hass):
    """The defect of 0.3.0: every call_ended said that nobody had opened, the flat door bell's too."""
    sent = async_mock_service(hass, "notify", "mobile_app_phone")
    await _automation(hass, "ring_notification.yaml", {"notify_devices": [await _phone(hass)], "floor_call": False})

    await _fire(
        hass,
        {"type": "floor_call", "kind": "FF"},
        {"type": "call_ended", "kind": "FF", "answered": False, "cause": 0},  # the bell at the flat door
        {"type": "internal_call", "kind": "II"},
        {"type": "call_ended", "answered": False, "cause": None},  # another flat called
        {"type": "ring", **PP, "ring_id": "late1", "seconds_since_last_ring": 3},  # too soon: not announced
        {
            "type": "ring_preview",
            "stage": "picture",
            **PP,
            "ring_id": "late1",
            "seconds_since_last_ring": 3,
            "snapshot_url": "/media/local/x.jpg",
        },
        {"type": "call_ended", **PP, "ring_id": "late1", "seconds_since_last_ring": 3, "answered": False, "cause": 0},
    )

    assert sent == []


async def test_flat_door_bell_is_a_text_with_nothing_to_tap(hass):
    sent = async_mock_service(hass, "notify", "mobile_app_phone")
    await _automation(hass, "ring_notification.yaml", {"notify_devices": [await _phone(hass)]})

    await _fire(hass, {"type": "floor_call", "kind": "FF"}, {"type": "call_ended", "kind": "FF", "answered": False})

    assert len(sent) == 1
    assert sent[0].data["title"] == "Wohnungstür" and sent[0].data["message"] == "Es klingelt an der Wohnungstür."
    assert "actions" not in sent[0].data["data"] and "image" not in sent[0].data["data"]


async def test_notification_without_a_view_a_camera_or_a_preview(hass):
    """Nothing is set and nothing arrives but the ring: still a notification that works."""
    sent = async_mock_service(hass, "notify", "mobile_app_phone")
    inputs = {"notify_devices": [await _phone(hass)], "view_url": "", "camera": "camera.gone", "quick_replies": []}
    await _automation(hass, "ring_notification.yaml", {**inputs, "door_button": False, "answer_opens_view": True})

    await _fire(
        hass,
        {"type": "ring", **PP, "late": True},
        {"type": "ring_preview", "stage": "picture", **PP, "snapshot_url": None},  # the clip folder is not a media folder
        {"type": "ring_preview", "stage": "clip", **PP, "snapshot_url": None, "video_url": None},
    )

    assert len(sent) == 1
    data = sent[0].data["data"]
    assert sent[0].data["message"] == "Es hat an der Tür geklingelt."
    assert "clickAction" not in data and "url" not in data and "entity_id" not in data
    assert [item["action"] for item in data["actions"]] == ["CVIP|e1|abc123|answer"]
    assert "uri" not in data["actions"][0]


async def test_responder_gives_the_agent_the_category_the_integration_holds(hass):
    """A variable set inside the classification block ends with it. The category comes back from the integration."""
    started = async_mock_service(hass, "assist_satellite", "start_conversation")
    asked = async_mock_service(
        hass, "ai_task", "generate_data", supports_response=SupportsResponse.ONLY, response={"data": "A Parcel Delivery."}
    )
    noted = async_mock_service(hass, "comelit_vip", "note_visitor")
    inputs = {
        "satellite": "assist_satellite.entrance",
        "responder_switch": "switch.responder",
        "call_sensor": "sensor.call",
        "answer_delay": 3,
        "classify": True,
        "ai_task": "ai_task.vision",
        "camera": "camera.entrance",
    }
    await _automation(hass, "responder.yaml", inputs)
    hass.states.async_set("switch.responder", "on", {"visitor": {"category": "parcel delivery"}})
    hass.states.async_set("sensor.call", "ringing")

    async def _ring() -> None:
        hass.bus.async_fire("comelit_vip_event", {"type": "ring", "ring_id": "abc"})
        await hass.async_block_till_done()
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=4))
        await hass.async_block_till_done()

    hass.states.async_set("camera.entrance", "idle", {"snapshot_at": "2020-01-01T00:00:00+00:00"})
    await _ring()
    assert asked == [] and len(started) == 1  # no picture of this ring: the model is not asked about an old one

    hass.states.async_set("camera.entrance", "idle", {"snapshot_at": dt_util.utcnow().isoformat()})
    await _ring()
    assert len(asked) == 1 and asked[0].data["attachments"][0]["media_content_id"] == "media-source://camera/camera.entrance"
    assert len(noted) == 1 and noted[0].data["category"] == "parcel delivery"  # found in what the model said
    prompt = started[1].data["extra_system_prompt"]
    assert "The visitor looks like: parcel delivery. Ask them to leave the parcel" in prompt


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
    assert "looks like" not in started[0].data["extra_system_prompt"]  # no classification asked for
