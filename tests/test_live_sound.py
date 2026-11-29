"""Sound on the live view: hear the entrance and talk, on a call nobody rang for. Bound to the switch."""

from __future__ import annotations

import pytest
from fake_panel import ENTRANCE, until
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from test_live_view import UNIQUE_ID, _fake_ffmpeg, on, panel  # noqa: F401

from custom_components.comelit_vip.const import DOMAIN
from custom_components.comelit_vip.diagnostics import async_get_config_entry_diagnostics
from custom_components.comelit_vip.viper.call import TALK_SILENCE
from custom_components.comelit_vip.viper.rtp import parse_rtp_packet

SPEECH = bytes(range(1, 161)) * 10


def _entity(hass, domain: str, key: str) -> str:
    return er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"{UNIQUE_ID}_{key}")


async def _switch(hass, state: str) -> None:
    await hass.services.async_call(
        "switch", f"turn_{state}", {"entity_id": _entity(hass, "switch", "live_view")}, blocking=True
    )


def _spoken(panel) -> bytes:  # noqa: F811
    return b"".join(p.payload for p in map(parse_rtp_packet, panel.talk_frames) if p.payload != TALK_SILENCE)


def _speech(hub) -> None:
    async def _to_alaw(source=None, data=None):
        return SPEECH

    async def _resolve(message, media_id, preannounce_media_id=None):
        from homeassistant.components.assist_satellite import AssistSatelliteAnnouncement

        return AssistSatelliteAnnouncement(
            message=message, media_id="http://ha.local/x.mp3", original_media_id="x", tts_token=None, media_id_source="tts"
        )

    hub.to_alaw = _to_alaw
    hub.satellite._resolve_announcement_media_id = _resolve


async def test_the_switch_opens_the_sound_with_the_call(hass, on, panel):  # noqa: F811
    hub = on.runtime_data

    await _switch(hass, "on")
    await until(lambda: panel.voice_on)
    await panel.push_audio(b"\x55" * 160)
    await until(lambda: hub.last_call.audio_frames == 1)

    call = hub.last_call
    assert call.voice and call.tx_handle == panel.tx_handle
    assert panel.voice_statuses == [(ENTRANCE, 1)]  # the talk key, padded, with the entrance's address
    assert panel.voice_refused == 0 and panel.empty_data_frames == 0
    assert hub.relay._sound_open()  # the relay offers the sound track to a viewer
    await until(lambda: len(panel.talk_frames) >= 3)  # silence goes out until somebody talks
    report = (await async_get_config_entry_diagnostics(hass, on))["bus_guard"]["last_call"]
    assert report["sound_open"] is True and report["audio_frames"] == 1

    await _switch(hass, "off")
    await until(lambda: panel.call_releases == [0])
    assert panel.voice_statuses[-1] == (ENTRANCE, 0) and panel.audio_stops == 1
    entry = hub.live_log[-1]
    assert entry["sound"] is True and entry["audio_frames"] == 1 and entry["first_audio_ms"] is not None
    assert entry["talk_back_frames_sent"] >= 3


async def test_the_microphone_of_a_viewer_reaches_the_entrance(hass, on, panel):  # noqa: F811
    hub = on.runtime_data
    await _switch(hass, "on")
    await until(lambda: panel.voice_on)

    hub.last_call.talk(SPEECH)  # what the relay does with a card's microphone
    await until(lambda: _spoken(panel) == SPEECH)

    await _switch(hass, "off")


async def test_quick_reply_and_announce_work_in_the_live_view(hass, on, panel):  # noqa: F811
    """The report from a real installation: Kamera live was on, and a quick reply said nobody was ringing."""
    hub = on.runtime_data
    _speech(hub)
    await _switch(hass, "on")
    await until(lambda: panel.voice_on)

    await hass.services.async_call("button", "press", {"entity_id": _entity(hass, "button", "quick_reply_1")}, blocking=True)
    await hass.services.async_call(
        "assist_satellite",
        "announce",
        {"entity_id": _entity(hass, "assist_satellite", "satellite"), "message": "Hallo"},
        blocking=True,
    )
    result = await hass.services.async_call(DOMAIN, "speak", {"text": "Moment."}, blocking=True, return_response=True)

    assert _spoken(panel) == SPEECH * 3
    assert result["during"] == "live_view" and result["answered"] is False and result["complete"] is True
    assert panel.calls == 1  # the call of the switch, no other
    await _switch(hass, "off")


async def test_without_any_call_the_refusal_says_what_is_needed(hass, on, panel):  # noqa: F811
    _speech(on.runtime_data)

    with pytest.raises(HomeAssistantError, match="nur während Klingeln, Gespräch oder Kamera live"):
        await hass.services.async_call(
            "button", "press", {"entity_id": _entity(hass, "button", "quick_reply_1")}, blocking=True
        )

    assert panel.calls == 0


async def test_sound_ends_with_the_live_view_at_the_timeout_and_on_a_ring(hass, on, panel):  # noqa: F811
    hub = on.runtime_data
    hub.live_view_seconds = 0.4
    await _switch(hass, "on")
    await until(lambda: panel.voice_on)

    await until(lambda: hass.states.get(_entity(hass, "switch", "live_view")).state == "off", passes=800)
    await until(lambda: panel.call_releases == [0])
    assert not panel.voice_on and panel.voice_statuses[-1] == (ENTRANCE, 0)

    hub.live_view_seconds = 30
    hub.relay.guard.blocked_until = 0.0
    await _switch(hass, "on")
    await until(lambda: panel.voice_on)
    await panel.ring()
    await until(lambda: hass.states.get(_entity(hass, "switch", "live_view")).state == "off")
    assert hub.live_log[-1]["ended_by"] == "a call came in" and hub.live_log[-1]["sound"] is True


async def test_a_conversation_is_never_held_on_a_live_view(hass, on, panel):  # noqa: F811
    """Talking to an entrance nobody rang at is for a person. The responder gets no such call."""
    from test_speak import _opening

    hub = on.runtime_data
    hub.responder_mode = True
    await _switch(hass, "on")
    await until(lambda: panel.voice_on)

    with pytest.raises(HomeAssistantError, match="nobody is ringing"):
        await hub.satellite.async_start_conversation(_opening())

    assert not hub.conversation_active
    await _switch(hass, "off")


async def test_snapshot_and_grab_stay_silent(hass, on, panel):  # noqa: F811
    hub = on.runtime_data
    _fake_ffmpeg(hub, panel)

    await hub.async_grab_video()

    assert panel.voice_statuses == [] and hub.live_log[-1]["sound"] is False


async def test_the_option_keeps_the_switch_silent(hass, on, panel):  # noqa: F811
    hub = on.runtime_data
    hub.live_view_sound = False
    _speech(hub)

    await _switch(hass, "on")
    await panel.push_video(b"\x65picture", payload_type=99)
    assert panel.voice_statuses == []

    # Speaking still works: the sound is opened on the call that is up.
    await hass.services.async_call(DOMAIN, "speak", {"text": "Moment."}, blocking=True)
    assert panel.voice_statuses == [(ENTRANCE, 1)] and _spoken(panel) == SPEECH
    await _switch(hass, "off")
