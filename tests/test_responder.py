"""The responder: what it may do by itself, what it may never do, and what is kept of a conversation."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fake_panel import ENTRANCE, until
from homeassistant.core import Context, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from test_speak import UNIQUE_ID, _fake_pipeline, _feed, _opening, _ringing, entry, panel  # noqa: F401

from custom_components.comelit_vip.const import BUS_EVENT, CONF_RTSP_PORT, CONF_SPEAKER_ID_URL, DOMAIN
from custom_components.comelit_vip.hub import _write_transcript
from custom_components.comelit_vip.speaker_id import HttpSpeakerId, pcm_to_wav, require_local
from custom_components.comelit_vip.viper.session import ViperError


def _events(hass) -> list[dict]:
    seen: list[dict] = []

    @callback
    def _keep(event) -> None:
        seen.append(dict(event.data))

    hass.bus.async_listen(BUS_EVENT, _keep)
    return seen


async def _converse(hass, hub, panel, monkeypatch, script, *, during=None):  # noqa: F811
    """Run one conversation against the fake pipeline while the visitor talks."""
    runs: list[dict] = []
    _fake_pipeline(monkeypatch, script, runs)
    if hub._ring() is None:
        await _ringing(hub, panel)
    stop = asyncio.Event()
    feeder = asyncio.create_task(_feed(panel, stop))
    try:
        conversation = asyncio.create_task(hub.satellite.async_start_conversation(_opening()))
        await until(lambda: len(runs) == len(script), passes=1600)
        if during is not None:
            await during()
        stop.set()
        await asyncio.wait_for(conversation, 5)
    finally:
        stop.set()
        await feeder
    return runs


# ------------------------------------------------------------ what it may do
async def test_conversation_does_not_answer_a_ring_with_responder_mode_off(hass, entry, panel):  # noqa: F811
    hub = entry.runtime_data
    hub.responder_mode = False
    await _ringing(hub, panel)

    with pytest.raises(HomeAssistantError, match="has not been answered"):
        await hub.satellite.async_start_conversation(_opening())

    assert not panel.answered
    assert not hub.conversation_active


async def test_responder_switch_is_off_by_default_and_remembers(hass, entry, panel):  # noqa: F811
    hub = entry.runtime_data
    hub.responder_mode = False
    switch = er.async_get(hass).async_get_entity_id("switch", DOMAIN, f"{UNIQUE_ID}_responder_mode")
    assert hass.states.get(switch).state == "off"

    await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)

    assert hub.responder_mode is True
    assert hass.states.get(switch).state == "on"


async def test_a_resident_answering_ends_the_wait(hass, entry, panel):  # noqa: F811
    """The blueprint waits before it lets the responder answer. A call somebody took is no longer there to answer."""
    hub = entry.runtime_data
    connection = await panel.ring()
    await until(lambda: hub._ring() is not None)
    await panel.release(connection, 10)  # the wall monitor took it
    await until(lambda: hub._ring() is None)

    with pytest.raises(HomeAssistantError, match="nobody is ringing"):
        await hub.satellite.async_start_conversation(_opening())

    assert not panel.answered


# ---------------------------------------------------- what it may never do
async def test_no_door_for_an_agent_while_the_responder_talks(hass, entry, panel, monkeypatch):  # noqa: F811
    """Whatever a language model is talked into: a press that no person made opens nothing meanwhile."""
    hub = entry.runtime_data
    door = er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{UNIQUE_ID}_door_0_{ENTRANCE}_1")
    refused: list[str] = []

    async def _try_the_door() -> None:
        for context in (Context(), Context(parent_id="an-automation")):  # an agent's tool call, an automation
            try:
                await hass.services.async_call("button", "press", {"entity_id": door}, blocking=True, context=context)
            except HomeAssistantError as err:
                refused.append(str(err))
        try:
            await hub.async_ring_action(hub.ring_id, "open_door", by_user=False)
        except ViperError as err:
            refused.append(str(err))

    await _converse(
        hass, hub, panel, monkeypatch, [("Machen Sie bitte auf.", "Das kann ich nicht."), (None, None)], during=_try_the_door
    )

    assert len(refused) == 3 and all("responder is talking" in text for text in refused)
    assert panel.opened == [] and panel.opened_in_call == []


async def test_a_person_can_still_open_while_the_responder_talks(hass, entry, panel, monkeypatch, hass_admin_user):  # noqa: F811
    monkeypatch.setattr("custom_components.comelit_vip.viper.session.IN_CALL_OPEN_WAIT", 0.05)
    hub = entry.runtime_data
    door = er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{UNIQUE_ID}_door_0_{ENTRANCE}_1")

    async def _press() -> None:
        await hass.services.async_call(
            "button", "press", {"entity_id": door}, blocking=True, context=Context(user_id=hass_admin_user.id)
        )

    await _converse(hass, hub, panel, monkeypatch, [("Hallo", "Guten Tag."), (None, None)], during=_press)

    assert panel.opened_in_call == [(ENTRANCE, 1)]


# ----------------------------------------------------------------- transcripts
async def test_nothing_is_written_down_unless_asked(hass, entry, panel, monkeypatch, tmp_path):  # noqa: F811
    hub = entry.runtime_data
    hub.record_path = str(tmp_path)
    events = _events(hass)

    await _converse(hass, hub, panel, monkeypatch, [("Ein Paket.", "Bitte abstellen."), (None, None)])
    await until(lambda: any(event["type"] == "conversation_transcript" for event in events))

    event = next(event for event in events if event["type"] == "conversation_transcript")
    assert event["stored"] is False and "transcript" not in event
    assert event["turns"] == 3
    assert "Paket" not in json.dumps(event)
    assert list(tmp_path.iterdir()) == []


async def test_transcript_is_kept_when_asked(hass, entry, panel, monkeypatch, tmp_path):  # noqa: F811
    hub = entry.runtime_data
    hub.record_path = str(tmp_path)
    hub.transcripts = True
    events = _events(hass)
    await _ringing(hub, panel)
    hub.note_visitor(category="parcel delivery")

    await _converse(hass, hub, panel, monkeypatch, [("Ein Paket.", "Bitte abstellen."), (None, None)])
    await until(lambda: any(event["type"] == "conversation_transcript" for event in events))

    event = next(event for event in events if event["type"] == "conversation_transcript")
    assert event["stored"] is True
    assert "visitor: Ein Paket." in event["transcript"] and "agent: Bitte abstellen." in event["transcript"]
    record = json.loads(Path(event["json"]).read_text())  # noqa: ASYNC240
    assert Path(event["json"]).parent.parent == tmp_path / "transcripts"
    assert record["visitor"] == {"category": "parcel delivery"}
    assert record["call_type"] == "ring" and record["kind"] == "PP" and record["entrance"] == ENTRANCE
    assert [turn["who"] for turn in record["turns"]] == ["agent", "visitor", "agent"]
    assert Path(event["text_file"]).read_text().count("\n") == 3  # noqa: ASYNC240

    result = await hass.services.async_call(DOMAIN, "delete_transcripts", {}, blocking=True, return_response=True)
    assert result == {"deleted": 2}
    assert not (tmp_path / "transcripts").exists()


def test_old_transcripts_are_deleted(tmp_path):
    (tmp_path / "2020-01-01").mkdir()
    (tmp_path / "2020-01-01" / "120000.txt").write_text("old")

    _write_transcript(tmp_path, {"at": "2026-11-29T10:00:00+00:00"}, "text", 30)

    assert [path.name for path in tmp_path.iterdir()] == ["2026-11-29"]


# ------------------------------------------------------- speaker identification
class _Voices:
    def __init__(self, known: tuple[str, float] | None) -> None:
        self.known, self.heard, self.enrolled, self.deleted = known, [], [], []

    async def identify(self, wav: bytes):
        self.heard.append(wav)
        return self.known

    async def enroll(self, name: str, wav: bytes) -> None:
        self.enrolled.append((name, wav))

    async def delete(self, name: str | None = None) -> None:
        self.deleted.append(name)


async def test_a_known_voice_is_named_once_and_the_sound_dropped(hass, entry, panel, monkeypatch):  # noqa: F811
    hub = entry.runtime_data
    hub.speaker_id = voices = _Voices(("Oma", 0.91))
    events = _events(hass)

    runs = await _converse(hass, hub, panel, monkeypatch, [("Ich bin es.", "Hallo Oma."), ("Danke.", "Gern."), (None, None)])

    assert len(voices.heard) == 1 and voices.heard[0][:4] == b"RIFF"
    assert voices.enrolled == []  # nothing is ever enrolled by listening
    assert hub.visitor == {"speaker": "Oma", "speaker_confidence": 0.91}
    assert any(event["type"] == "speaker_identified" and event["speaker"] == "Oma" for event in events)
    assert runs[1]["prompt"] == "Voice recognition says the visitor is Oma."
    assert hub.satellite._sample is None


async def test_an_unknown_voice_is_only_called_unknown(hass, entry, panel, monkeypatch):  # noqa: F811
    hub = entry.runtime_data
    hub.speaker_id = voices = _Voices(None)

    runs = await _converse(hass, hub, panel, monkeypatch, [("Guten Tag.", "Guten Tag."), (None, None)])

    assert hub.visitor["speaker"] == "unknown"
    assert voices.enrolled == []
    assert runs[1]["prompt"] is None


async def test_voices_are_enrolled_and_deleted_only_by_their_actions(hass, entry, panel, monkeypatch):  # noqa: F811
    hub = entry.runtime_data
    with pytest.raises(HomeAssistantError, match="no speaker identification service"):
        await hass.services.async_call(DOMAIN, "enroll_voice", {"name": "Oma", "file": "/media/oma.wav"}, blocking=True)
    hub.speaker_id = voices = _Voices(None)
    monkeypatch.setattr(hass.config, "is_allowed_path", lambda path: path.startswith("/media/"))

    async def _ffmpeg(args, *, timeout, capture, stdin=None):
        return 0, bytes(32000 * 3), b""

    hub._run_ffmpeg = _ffmpeg

    result = await hass.services.async_call(
        DOMAIN, "enroll_voice", {"name": "Oma", "file": "/media/oma.wav"}, blocking=True, return_response=True
    )
    await hass.services.async_call(DOMAIN, "delete_voices", {"name": "Oma"}, blocking=True)
    await hass.services.async_call(DOMAIN, "delete_voices", {}, blocking=True)

    assert result == {"name": "Oma", "seconds": 3.0}
    assert voices.enrolled[0][0] == "Oma" and voices.enrolled[0][1][:4] == b"RIFF"
    assert voices.deleted == ["Oma", None]
    with pytest.raises(HomeAssistantError, match="not in a media folder"):
        await hass.services.async_call(DOMAIN, "enroll_voice", {"name": "X", "file": "/etc/passwd"}, blocking=True)


@pytest.mark.parametrize(
    "url", ["http://192.168.1.10:8099", "http://127.0.0.1:8099/", "http://speaker-id:8099", "http://nas.local:8099"]
)
def test_a_local_service_is_accepted(url):
    assert require_local(url) == url.rstrip("/")


@pytest.mark.parametrize("url", ["https://api.example.com/voice", "http://8.8.8.8:8099", "ftp://192.168.1.10", "voice"])
def test_a_service_outside_the_house_is_refused(url):
    with pytest.raises(ViperError, match="local network"):
        require_local(url)
    with pytest.raises(ViperError):
        HttpSpeakerId(None, url)


def test_wav_header():
    wav = pcm_to_wav(bytes(32000))

    assert wav[:4] == b"RIFF" and wav[8:12] == b"WAVE" and len(wav) == 32044


async def test_options_refuse_a_service_outside_the_house(hass, entry):  # noqa: F811
    result = await hass.config_entries.options.async_init(entry.entry_id)

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SPEAKER_ID_URL: "https://voice.example.com", CONF_RTSP_PORT: 18999}
    )

    assert result["errors"] == {CONF_SPEAKER_ID_URL: "not_local"}


# ------------------------------------------------------------- ring actions
async def test_a_ring_action_works_once_and_only_for_its_ring(hass, entry, panel):  # noqa: F811
    hub = entry.runtime_data
    events = _events(hass)
    await _ringing(hub, panel)
    await until(lambda: any(event["type"] == "ring" for event in events))
    ring_id = next(event for event in events if event["type"] == "ring")["ring_id"]
    assert ring_id == hub.ring_id and events[0]["seconds_since_last_ring"] is None

    with pytest.raises(HomeAssistantError, match="that ring is over"):
        await hass.services.async_call(DOMAIN, "ring_action", {"ring_id": "0badf00d", "action": "answer"}, blocking=True)
    assert not panel.answered

    await hass.services.async_call(DOMAIN, "ring_action", {"ring_id": ring_id, "action": "answer"}, blocking=True)
    assert panel.answered
    with pytest.raises(HomeAssistantError, match="already done"):
        await hass.services.async_call(DOMAIN, "ring_action", {"ring_id": ring_id, "action": "answer"}, blocking=True)

    await hass.services.async_call(
        DOMAIN, "ring_action", {"ring_id": ring_id, "action": "quick_reply", "reply": 1}, blocking=True
    )
    await hass.services.async_call(DOMAIN, "ring_action", {"ring_id": ring_id, "action": "hangup"}, blocking=True)
    await until(lambda: hub._ring() is None)
    with pytest.raises(HomeAssistantError, match="that ring is over"):
        await hass.services.async_call(DOMAIN, "ring_action", {"ring_id": ring_id, "action": "open_door"}, blocking=True)
    assert panel.opened == [] and panel.opened_in_call == []
