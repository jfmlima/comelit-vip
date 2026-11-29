"""Speaking and listening at the entrance through the Assist satellite. Only inside a ring's call."""

from __future__ import annotations

import asyncio

import pytest
from fake_panel import FakePanel, until
from homeassistant.components.assist_pipeline import PipelineEvent, PipelineEventType
from homeassistant.components.assist_satellite import AssistSatelliteAnnouncement
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.comelit_vip.assist_satellite import alaw_to_pcm16k
from custom_components.comelit_vip.const import (
    CONF_QUICK_REPLIES,
    CONF_RTSP_PORT,
    CONF_SPEAK_AUTO_ANSWER,
    CONF_TALK_GAIN,
    CONF_TOKEN,
    DEFAULT_QUICK_REPLIES,
    DOMAIN,
)
from custom_components.comelit_vip.viper.call import TALK_SILENCE
from custom_components.comelit_vip.viper.rtp import parse_rtp_packet
from custom_components.comelit_vip.viper.session import ViperError

UNIQUE_ID = "aa:bb:cc:dd:ee:ff"
SPEECH = bytes(range(1, 161)) * 10  # 200 ms
REPLY = bytes(range(60, 220)) * 5


@pytest.fixture
async def panel(socket_enabled, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.hub.async_discover", _no_discovery)
    monkeypatch.setattr("custom_components.comelit_vip.hub.RING_SNAPSHOT_DELAY", 0.02)
    monkeypatch.setattr("custom_components.comelit_vip.hub.RING_VIEW_GRACE", 0.05)
    monkeypatch.setattr("custom_components.comelit_vip.hub.ANSWER_VIEW_GRACE", 0.05)
    monkeypatch.setattr("custom_components.comelit_vip.viper.session.ANSWER_CONFIRM_TIMEOUT", 0.3)
    monkeypatch.setattr("custom_components.comelit_vip.assist_satellite.AUDIO_TIMEOUT", 0.3)
    panel = FakePanel()
    await panel.start()
    try:
        yield panel
    finally:
        await panel.stop()


async def _setup(hass, panel, **options):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=UNIQUE_ID,
        data={CONF_HOST: panel.host, CONF_PORT: panel.port, CONF_TOKEN: "t" * 32},
        options={CONF_RTSP_PORT: 0, **options},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hub = entry.runtime_data
    entry.rendered = rendered = []
    entry.converted = converted = []

    async def _to_alaw(source=None, data=None):
        converted.append((source, data))
        return REPLY if data == b"reply" else SPEECH

    async def _resolve(message, media_id, preannounce_media_id=None):
        rendered.append((message, media_id))
        return AssistSatelliteAnnouncement(
            message=message,
            media_id=media_id or "http://ha.local/tts/x.mp3",
            original_media_id=media_id or "media-source://tts/x",
            tts_token=None,
            media_id_source="tts",
        )

    hub.to_alaw = _to_alaw
    hub.satellite._resolve_announcement_media_id = _resolve
    hub.responder_mode = True  # the conversations here answer the ring themselves
    return entry


@pytest.fixture
async def entry(hass, panel):
    entry = await _setup(hass, panel)
    yield entry
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def _spoken(panel) -> bytes:
    return b"".join(packet.payload for packet in map(parse_rtp_packet, panel.talk_frames) if packet.payload != TALK_SILENCE)


async def _ringing(hub, panel, **ring):
    await panel.ring(**ring)
    await until(lambda: hub.session.inbound_call() is not None)


def _satellite(hass) -> str:
    return er.async_get(hass).async_get_entity_id("assist_satellite", DOMAIN, f"{UNIQUE_ID}_satellite")


# ------------------------------------------------------------------ speaking
def test_alaw_is_decoded_and_doubled_to_16_khz():
    pcm = alaw_to_pcm16k(bytes([0xD5, 0x55, 0xAA]))

    samples = [int.from_bytes(pcm[i : i + 2], "little", signed=True) for i in range(0, len(pcm), 2)]
    assert samples == [8, 8, -8, -8, 32256, 32256]


async def test_announce_action_of_home_assistant_speaks_at_the_entrance(hass, entry, panel):
    """The standard action. Nothing of ours in between but the conversion to what the panel takes."""
    hub = entry.runtime_data
    await _ringing(hub, panel)

    await hass.services.async_call(
        "assist_satellite", "announce", {"entity_id": _satellite(hass), "message": "Ich komme gleich."}, blocking=True
    )
    await until(lambda: _spoken(panel) == SPEECH)

    assert panel.answered  # the option lets speaking answer
    assert entry.rendered == [("Ich komme gleich.", None)]
    assert entry.converted == [("http://ha.local/tts/x.mp3", None)]
    assert panel.calls == 0  # never a call of our own
    assert panel.voice_refused == 0 and panel.empty_data_frames == 0


async def test_speak_action_is_a_wrapper(hass, entry, panel):
    hub = entry.runtime_data
    await _ringing(hub, panel)

    result = await hass.services.async_call(DOMAIN, "speak", {"text": "Moment."}, blocking=True, return_response=True)
    await hass.services.async_call(DOMAIN, "speak", {"media": "media-source://media_source/local/a.mp3"}, blocking=True)

    assert result["answered"] is True and result["complete"] is True and result["seconds"] == 0.2
    assert entry.rendered == [("Moment.", None), ("", "media-source://media_source/local/a.mp3")]
    assert _spoken(panel) == SPEECH * 2


async def test_speech_is_whole_sentences_not_cut_to_the_microphone_buffer(hass, entry, panel):
    hub = entry.runtime_data
    long = bytes(range(1, 161)) * 100  # two seconds; the microphone buffer holds 0.8

    async def _to_alaw(source=None, data=None):
        return long

    hub.to_alaw = _to_alaw
    await _ringing(hub, panel)

    await hub.async_speak("lang")

    assert _spoken(panel) == long


async def test_speak_after_a_door_press_opens_the_sound_of_the_preview(hass, entry, panel, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.hub.IN_RING_HANGUP_DELAY", 5.0)
    monkeypatch.setattr("custom_components.comelit_vip.viper.session.IN_CALL_OPEN_WAIT", 0.05)
    hub = entry.runtime_data
    await _ringing(hub, panel)
    await hub.async_open(hub.config.doors[0])

    result = await hub.async_speak("Bitte eintreten.")

    assert result["answered"] is False
    assert _spoken(panel) == SPEECH


async def test_without_a_ring_nothing_is_said_and_nothing_is_called(hass, entry, panel):
    with pytest.raises(HomeAssistantError, match="nobody is ringing"):
        await hass.services.async_call(DOMAIN, "speak", {"text": "Hallo"}, blocking=True)
    with pytest.raises(HomeAssistantError, match="nobody is ringing"):
        await hass.services.async_call(
            "assist_satellite", "announce", {"entity_id": _satellite(hass), "message": "Hallo"}, blocking=True
        )

    assert entry.converted == []
    assert panel.calls == 0


async def test_floor_call_is_not_spoken_to(hass, entry, panel):
    hub = entry.runtime_data
    await _ringing(hub, panel, tag=b"FF")

    with pytest.raises(ViperError, match="not a call from an entrance"):
        await hub.async_speak("Hallo")


async def test_speak_refuses_an_unanswered_ring_when_the_option_says_so(hass, panel):
    entry = await _setup(hass, panel, **{CONF_SPEAK_AUTO_ANSWER: False})
    try:
        hub = entry.runtime_data
        await _ringing(hub, panel)

        with pytest.raises(ViperError, match="has not been answered"):
            await hub.async_speak("Hallo")
        assert not panel.answered

        await hub.async_answer()
        await hub.async_speak("Hallo")
        assert _spoken(panel) == SPEECH
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_call_ending_cuts_the_speech_short(hass, entry, panel):
    hub = entry.runtime_data

    async def _to_alaw(source=None, data=None):
        return bytes(160) * 250  # five seconds

    hub.to_alaw = _to_alaw
    await _ringing(hub, panel)
    connection = panel.ring_connection

    speaking = asyncio.create_task(hub.async_speak("lang"))
    await until(lambda: len(panel.talk_frames) > 5)
    await panel.release(connection)
    result = await asyncio.wait_for(speaking, 3)

    assert result["complete"] is False


async def test_sound_goes_through_ffmpeg_to_alaw_with_the_volume(hass, panel):
    entry = await _setup(hass, panel, **{CONF_TALK_GAIN: 150})
    try:
        hub = entry.runtime_data
        del hub.to_alaw  # the real one
        ran = []

        async def _ffmpeg(args, *, timeout, capture, stdin=None):
            ran.append((list(args), stdin))
            return (0, b"alaw", b"") if len(ran) < 3 else (1, b"", b"Invalid data found")

        hub._run_ffmpeg = _ffmpeg

        assert await hub.to_alaw(data=b"wav bytes") == b"alaw"
        assert await hub.to_alaw(source="http://ha.local/a.mp3") == b"alaw"

        (args, stdin), (url_args, url_stdin) = ran
        assert stdin == b"wav bytes" and args[args.index("-i") + 1] == "pipe:0"
        assert args[args.index("-af") + 1].startswith("volume=1.50,alimiter=")
        assert args[-7:] == ["-ar", "8000", "-ac", "1", "-f", "alaw", "pipe:1"]
        assert url_args[url_args.index("-i") + 1] == "http://ha.local/a.mp3" and url_stdin is None
        with pytest.raises(ViperError, match="Invalid data"):
            await hub.to_alaw(data=b"x")
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


# ------------------------------------------------------------- quick replies
async def test_quick_reply_by_number_text_and_button(hass, entry, panel):
    hub = entry.runtime_data
    await _ringing(hub, panel)

    await hass.services.async_call(DOMAIN, "quick_reply", {"reply": 2}, blocking=True)
    await hass.services.async_call(DOMAIN, "quick_reply", {"reply": "einen moment bitte."}, blocking=True)
    button = er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{UNIQUE_ID}_quick_reply_1")
    await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)

    assert [item[0] for item in entry.rendered] == [
        DEFAULT_QUICK_REPLIES[1],
        DEFAULT_QUICK_REPLIES[2],
        DEFAULT_QUICK_REPLIES[0],
    ]
    assert hass.states.get(button).attributes["text"] == DEFAULT_QUICK_REPLIES[0]
    with pytest.raises(HomeAssistantError, match="no quick reply 9"):
        await hass.services.async_call(DOMAIN, "quick_reply", {"reply": 9}, blocking=True)
    with pytest.raises(HomeAssistantError, match="not one of the quick replies"):
        await hass.services.async_call(DOMAIN, "quick_reply", {"reply": "Geh weg"}, blocking=True)


async def test_quick_reply_button_outside_a_ring_says_why(hass, entry):
    button = er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{UNIQUE_ID}_quick_reply_1")

    with pytest.raises(HomeAssistantError, match="nobody is ringing"):
        await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)


async def test_quick_replies_come_from_the_options_and_removed_ones_lose_their_button(hass, panel):
    entry = await _setup(hass, panel)
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("button", DOMAIN, f"{UNIQUE_ID}_quick_reply_3") is not None

    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_QUICK_REPLIES: "Ja.\n\n  Nein.  \n"})
    await hass.async_block_till_done()

    try:
        assert entry.runtime_data.quick_replies == ["Ja.", "Nein."]
        assert registry.async_get_entity_id("button", DOMAIN, f"{UNIQUE_ID}_quick_reply_2") is not None
        assert registry.async_get_entity_id("button", DOMAIN, f"{UNIQUE_ID}_quick_reply_3") is None
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_answer_and_hangup_actions(hass, entry, panel):
    hub = entry.runtime_data
    with pytest.raises(HomeAssistantError, match="nobody is ringing"):
        await hass.services.async_call(DOMAIN, "answer", {}, blocking=True)
    await _ringing(hub, panel)

    await hass.services.async_call(DOMAIN, "answer", {"entry_id": entry.entry_id}, blocking=True)
    assert panel.answered

    await hass.services.async_call(DOMAIN, "hangup", {}, blocking=True)
    await until(lambda: panel.hangups == 1)


# ---------------------------------------------------------------- listening
class _Stream:
    async def async_stream_result(self):
        yield b"re"
        yield b"ply"


def _fake_pipeline(monkeypatch, script: list[tuple[str | None, str | None]], runs: list[dict]):
    """Stand in for the Assist pipeline: hear ``script[n][0]`` on run n and answer ``script[n][1]``."""

    async def _run(hass, *, event_callback, stt_stream, end_stage, conversation_extra_system_prompt=None, **kwargs):
        heard, reply = script[len(runs)] if len(runs) < len(script) else (None, None)
        run = {"audio": b"", "prompt": conversation_extra_system_prompt, "end_stage": str(end_stage)}
        runs.append(run)
        event_callback(PipelineEvent(PipelineEventType.STT_START))
        if heard is None:
            async for chunk in stt_stream:  # nobody speaks: listen until the sound stops
                run["audio"] += chunk
            event_callback(PipelineEvent(PipelineEventType.ERROR, {"code": "stt-no-text-recognized", "message": ""}))
        else:
            async for chunk in stt_stream:
                run["audio"] += chunk
                if len(run["audio"]) >= 640 * 3:
                    break
            event_callback(PipelineEvent(PipelineEventType.STT_END, {"stt_output": {"text": heard}}))
            if reply is not None and str(end_stage) != "stt":
                event_callback(
                    PipelineEvent(
                        PipelineEventType.INTENT_END,
                        {"intent_output": {"response": {"speech": {"plain": {"speech": reply}}}}},
                    )
                )
                event_callback(PipelineEvent(PipelineEventType.TTS_END, {"tts_output": {"token": "tok"}}))
        event_callback(PipelineEvent(PipelineEventType.RUN_END))

    monkeypatch.setattr("homeassistant.components.assist_satellite.entity.async_pipeline_from_audio_stream", _run)
    monkeypatch.setattr("homeassistant.components.tts.async_get_stream", lambda hass, token: _Stream() if token else None)


async def _feed(panel, stop: asyncio.Event) -> None:
    """The visitor talks: a frame of sound every few ms."""
    number = 0
    while not stop.is_set():
        if panel.voice_on and panel.audio_handle is not None:
            number += 1
            await panel.push_audio(b"\xd5" * 160, sequence=number, timestamp=number * 160)
        await asyncio.sleep(0.01)


def _opening(message: str = "Guten Tag.") -> AssistSatelliteAnnouncement:
    return AssistSatelliteAnnouncement(
        message=message, media_id="http://ha.local/o.mp3", original_media_id="x", tts_token=None, media_id_source="tts"
    )


async def test_conversation_hears_the_visitor_and_says_the_pipelines_reply(hass, entry, panel, monkeypatch):
    hub = entry.runtime_data
    runs: list[dict] = []
    _fake_pipeline(monkeypatch, [("Ein Paket für Sie.", "Bitte vor die Tür legen."), (None, None)], runs)
    await _ringing(hub, panel)
    stop = asyncio.Event()
    feeder = asyncio.create_task(_feed(panel, stop))

    try:
        conversation = asyncio.create_task(hub.satellite.async_start_conversation(_opening()))
        await until(lambda: len(runs) == 2, passes=1200)
        assert hub.conversation_active
        stop.set()  # the visitor leaves; the second turn hears nothing
        await asyncio.wait_for(conversation, 5)
    finally:
        stop.set()
        await feeder

    # The opening line, then the reply the pipeline's text-to-speech made.
    assert _spoken(panel) == SPEECH + REPLY
    assert ("", b"reply") in [(source or "", data) for source, data in entry.converted]
    # What reached speech-to-text: 16 kHz, 16 bit, the decoded sound of the entrance.
    assert len(runs[0]["audio"]) >= 640 * 3 and len(runs[0]["audio"]) % 640 == 0
    assert set(runs[0]["audio"]) == {8, 0}
    assert [(turn["who"], turn["text"]) for turn in hub.satellite.turns] == [
        ("agent", "Guten Tag."),
        ("visitor", "Ein Paket für Sie."),
        ("agent", "Bitte vor die Tür legen."),
    ]
    assert not hub.conversation_active
    assert panel.calls == 0


async def test_conversation_stops_at_its_time_limit(hass, entry, panel, monkeypatch):
    hub = entry.runtime_data
    hub.conversation_max_seconds = 0.6
    runs: list[dict] = []
    _fake_pipeline(monkeypatch, [(None, None)], runs)
    monkeypatch.setattr("custom_components.comelit_vip.assist_satellite.AUDIO_TIMEOUT", 30)
    await _ringing(hub, panel)
    stop = asyncio.Event()
    feeder = asyncio.create_task(_feed(panel, stop))  # the visitor never stops talking

    try:
        await asyncio.wait_for(hub.satellite.async_start_conversation(_opening()), 5)
    finally:
        stop.set()
        await feeder

    assert hub.satellite.turns[-1]["who"] == "system"
    assert not hub.conversation_active


async def test_conversation_ends_with_the_call(hass, entry, panel, monkeypatch):
    """A resident takes the call at the wall monitor: the panel releases ours, and the conversation is over."""
    hub = entry.runtime_data
    runs: list[dict] = []
    _fake_pipeline(monkeypatch, [(None, None)], runs)
    monkeypatch.setattr("custom_components.comelit_vip.assist_satellite.AUDIO_TIMEOUT", 30)
    await _ringing(hub, panel)
    connection = panel.ring_connection
    stop = asyncio.Event()
    feeder = asyncio.create_task(_feed(panel, stop))

    try:
        conversation = asyncio.create_task(hub.satellite.async_start_conversation(_opening()))
        await until(lambda: len(runs) == 1, passes=1200)
        await panel.release(connection, 10)
        await asyncio.wait_for(conversation, 5)
    finally:
        stop.set()
        await feeder

    assert len(runs) == 1
    assert not hub.conversation_active


async def test_conversation_outside_a_ring_is_refused(hass, entry, panel):
    with pytest.raises(HomeAssistantError, match="nobody is ringing"):
        await entry.runtime_data.satellite.async_start_conversation(_opening())

    assert panel.calls == 0


async def test_satellite_has_a_pipeline_select(hass, entry):
    registry = er.async_get(hass)
    select = registry.async_get_entity_id("select", DOMAIN, f"{UNIQUE_ID}-pipeline")

    assert select is not None
    assert entry.runtime_data.satellite.pipeline_entity_id == select
    assert hass.states.get(select).state == "preferred"
    assert hass.states.get(_satellite(hass)).state == "idle"


async def _no_discovery(host: str, **kwargs) -> None:
    return None


async def test_a_quick_reply_said_once_is_not_rendered_again(hass, entry, panel):
    """A fixed text: the second time it goes out from memory, with nothing to wait for."""
    hub = entry.runtime_data
    await _ringing(hub, panel)

    first = await hub.async_quick_reply(1)
    second = await hub.async_quick_reply(1)

    assert [item[0] for item in entry.rendered] == [DEFAULT_QUICK_REPLIES[0]], "rendered once"
    assert (first["cached"], second["cached"]) == (False, True)
    assert second["complete"] and _spoken(panel) == SPEECH + SPEECH
    assert second["latency_ms"] is not None and second["latency_ms"] < 300
    latency = hub.latency_report()
    assert latency["speech_quick_reply_cached"]["count"] == 1 and latency["speech_rendered"]["count"] == 1
    # Another volume is another sound.
    hub.talk_gain = 50
    assert (await hub.async_quick_reply(1))["cached"] is False


async def test_quick_replies_are_rendered_ahead(hass, entry, panel):
    hub = entry.runtime_data

    await hub.async_prepare_replies(delay=0)

    assert len(hub._reply_cache) == len(DEFAULT_QUICK_REPLIES)
    await _ringing(hub, panel)
    assert (await hub.async_quick_reply(2))["cached"] is True
    assert len(entry.rendered) == len(DEFAULT_QUICK_REPLIES), "nothing rendered at the press"
