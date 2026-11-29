"""The entrance panel as an Assist satellite: Home Assistant's own way to speak and to listen.

Speaking uses the satellite's pipeline for the voice. Listening feeds the
visitor's sound to that pipeline: speech-to-text, the conversation agent,
text-to-speech. All of it happens inside the call of a ring. The satellite
never places a call and never opens anything.

The contract follows the VoIP satellite in Home Assistant core: 16 kHz mono
16 bit PCM to the pipeline, the reply fetched from the TTS stream by its token.
"""

from __future__ import annotations

import asyncio
import logging
import struct
from collections.abc import AsyncIterator
from typing import Any

from homeassistant.components import tts
from homeassistant.components.assist_pipeline import PipelineEvent, PipelineEventType
from homeassistant.components.assist_satellite import (
    AssistSatelliteAnnouncement,
    AssistSatelliteConfiguration,
    AssistSatelliteEntity,
    AssistSatelliteEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ComelitVipEntry
from .const import SPEAKER_SAMPLE_SECONDS
from .entity import ComelitVipEntity
from .hub import ComelitVipHub
from .speech import WavToAlaw
from .viper.session import ViperError

_LOGGER = logging.getLogger(f"{__package__}.satellite")

# No sound from the entrance for this long ends a turn of listening.
AUDIO_TIMEOUT = 5.0


def _alaw_to_pcm16k() -> list[bytes]:
    """Build the table from one A-law byte to two 16 bit samples: decoded, and doubled from 8 to 16 kHz."""
    table = []
    for value in range(256):
        code = value ^ 0x55
        magnitude = (code & 0x0F) << 4
        segment = (code & 0x70) >> 4
        magnitude = magnitude + 8 if segment == 0 else (magnitude + 0x108) << (segment - 1)
        sample = magnitude if code & 0x80 else -magnitude
        table.append(struct.pack("<hh", sample, sample))
    return table


_PCM = _alaw_to_pcm16k()


def alaw_to_pcm16k(alaw: bytes) -> bytes:
    """Decode G.711 A-law at 8 kHz to 16 bit PCM at 16 kHz, which speech-to-text takes."""
    return b"".join(_PCM[byte] for byte in alaw)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ComelitVipEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the satellite, if there is an entrance to speak at."""
    hub = entry.runtime_data
    if hub.relay is not None:
        async_add_entities([ComelitVipSatellite(hub)])


class ComelitVipSatellite(ComelitVipEntity, AssistSatelliteEntity):
    """Speaks and listens at the entrance, inside the call of a ring."""

    _attr_translation_key = "satellite"
    _attr_supported_features = AssistSatelliteEntityFeature.ANNOUNCE | AssistSatelliteEntityFeature.START_CONVERSATION

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "satellite")
        self._audio: asyncio.Queue[bytes] = asyncio.Queue()
        self._turn: dict[str, Any] = {}
        self.turns: list[dict] = []  # of the conversation under way or just over
        self._sample: bytearray | None = None

    async def async_added_to_hass(self) -> None:
        """Tell the hub who speaks for it."""
        await super().async_added_to_hass()
        self.hub.satellite = self
        self.hub._spawn(self.hub.async_prepare_replies(), "comelit_vip.prepare_replies")

    async def async_will_remove_from_hass(self) -> None:
        """Leave the hub."""
        await super().async_will_remove_from_hass()
        if self.hub.satellite is self:
            self.hub.satellite = None

    def _select(self, suffix: str) -> str | None:
        return er.async_get(self.hass).async_get_entity_id(
            "select", self.platform.platform_name, f"{self.hub.unique_id}-{suffix}"
        )

    @property
    def pipeline_entity_id(self) -> str | None:
        """Return the select that names this satellite's pipeline."""
        return self._select("pipeline")

    @property
    def vad_sensitivity_entity_id(self) -> str | None:
        """Return the select for how long a pause ends a sentence."""
        return self._select("vad_sensitivity")

    @property
    def tts_options(self) -> dict[str, Any]:
        """Ask text-to-speech for plain WAV; ffmpeg makes A-law of whatever comes."""
        return {tts.ATTR_PREFERRED_FORMAT: "wav", tts.ATTR_PREFERRED_SAMPLE_RATE: 16000, tts.ATTR_PREFERRED_SAMPLE_CHANNELS: 1}

    def async_get_configuration(self) -> AssistSatelliteConfiguration:
        """Return the wake word configuration: there is none, a ring starts everything."""
        return AssistSatelliteConfiguration(available_wake_words=[], active_wake_words=[], max_active_wake_words=0)

    async def async_set_configuration(self, config: AssistSatelliteConfiguration) -> None:
        """Take a wake word configuration: nothing to set."""

    # ------------------------------------------------------------------ speaking
    async def _alaw(self, token: str | None, url: str | None) -> AsyncIterator[bytes]:
        """Fetch a sound, by its TTS token or its URL, as A-law, in pieces as it becomes ready.

        Speech that comes as 16 bit WAV is converted here while the engine
        is still making it, so the first words go out before the last are
        rendered. Anything else goes through ffmpeg as a whole.
        """
        stream = tts.async_get_stream(self.hass, token) if token else None
        if stream is None:
            if not url:
                raise ViperError("there is no sound to play")
            yield await self.hub.to_alaw(source=url)
            return
        gain = self.hub.talk_gain if self.hub._gain_once is None else self.hub._gain_once
        whole = bytearray()
        try:
            wav: WavToAlaw | None = WavToAlaw(gain / 100)
        except ValueError:
            wav = None
        async for chunk in stream.async_stream_result():
            if wav is None:
                whole += chunk
                continue
            try:
                alaw = wav.feed(chunk)
            except ValueError:
                whole += wav.buffer
                wav = None
                continue
            if alaw:
                yield alaw
        if wav is not None and not wav.started:
            whole += wav.buffer  # too short to tell: let ffmpeg say what it is
            wav = None
        if wav is None:
            yield await self.hub.to_alaw(data=bytes(whole))

    async def async_render(self, text: str) -> bytes:
        """Render a text with this satellite's voice, without saying it."""
        announcement = await self._resolve_announcement_media_id(text, None)
        return b"".join([chunk async for chunk in self._alaw(announcement.tts_token, announcement.media_id)])

    async def _say(self, token: str | None, url: str | None, text: str | None, by: str) -> None:
        self.hub.speakable_ring()  # fail before the sound is fetched
        await self.hub.async_say(self._alaw(token, url), by=by, text=text)

    async def async_announce(self, announcement: AssistSatelliteAnnouncement) -> None:
        """Say an announcement at the entrance. The chime before it is left out: the visitor rang, they are listening."""
        try:
            await self._say(announcement.tts_token, announcement.media_id, announcement.message or None, "an announcement")
        except ViperError as err:
            raise HomeAssistantError(str(err)) from err

    async def async_start_conversation(self, start_announcement: AssistSatelliteAnnouncement) -> None:
        """Say the opening line, then listen and let the pipeline answer, turn by turn."""
        hub = self.hub
        self.turns = []
        try:
            # A conversation answers a ring only with the Responder mode switch on.
            # And never on a live view: a conversation needs somebody who rang.
            ring = hub.speakable_ring(may_answer=hub.responder_mode, live_ok=False)
            hub.conversation_started()
            self._sample = bytearray() if hub.speaker_id is not None else None
            hub.relay.holds += 1
            try:
                if start_announcement.message or start_announcement.media_id:
                    await self._say(
                        start_announcement.tts_token, start_announcement.media_id, start_announcement.message, "a conversation"
                    )
                    if start_announcement.message:
                        self._note("agent", start_announcement.message)
                await self._converse(ring)
            finally:
                hub.relay.holds -= 1
                hub.audio_sink = None
                self._sample = None
                hub.conversation_ended(self.turns)
        except ViperError as err:
            raise HomeAssistantError(str(err)) from err

    async def _converse(self, ring: Any) -> None:
        """Listen, let the pipeline answer, say the answer; until nobody speaks, the call ends, or time is up."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.hub.conversation_max_seconds
        question = self._ask_question_future is not None
        while not ring.ended.is_set() and loop.time() < deadline:
            self._turn = {}
            while not self._audio.empty():
                self._audio.get_nowait()  # what was said while we spoke is not an answer
            self.hub.audio_sink = self._on_audio
            try:
                async with asyncio.timeout(deadline - loop.time()):
                    await self.async_accept_pipeline_from_satellite(self._stream(ring))
            except TimeoutError:
                self._note("system", "the time limit of the conversation was reached")
                return
            finally:
                self.hub.audio_sink = None
            heard, reply = self._turn.get("heard"), self._turn.get("reply")
            if heard and self._sample:
                # The first words, compared once and then dropped: nothing of an unknown voice is kept.
                sample, self._sample = bytes(self._sample), None
                await self.hub.async_identify_speaker(sample)
                speaker = self.hub.visitor.get("speaker")
                if speaker and speaker != "unknown":
                    self._extra_system_prompt = f"Voice recognition says the visitor is {speaker}."
            if heard:
                self._note("visitor", heard)
                self.hub.transcript.add("visitor", heard)  # the pipeline listened; no second recognition
            if reply:
                self._note("agent", reply)
            if self._turn.get("token") and not ring.ended.is_set():
                try:
                    await self._say(self._turn["token"], None, reply, "a conversation")
                finally:
                    self.tts_response_finished()
            if question or not heard or self._turn.get("error"):
                return  # one answer was wanted, or nobody spoke, or the pipeline failed

    def _note(self, who: str, text: str) -> None:
        self.turns.append({"at": self.hub.now().isoformat(), "who": who, "text": text})

    def _on_audio(self, alaw: bytes) -> None:
        pcm = alaw_to_pcm16k(alaw)
        self._audio.put_nowait(pcm)
        if self._sample is not None and len(self._sample) < SPEAKER_SAMPLE_SECONDS * 32000:
            self._sample += pcm

    async def _stream(self, ring: Any) -> AsyncIterator[bytes]:
        """Yield the visitor's sound until it stops coming or the call ends."""
        quiet = 0.0
        while not ring.ended.is_set() and quiet < AUDIO_TIMEOUT:
            try:
                yield await asyncio.wait_for(self._audio.get(), 0.2)  # short, to notice the call ending
                quiet = 0.0
            except TimeoutError:
                quiet += 0.2

    def on_pipeline_event(self, event: PipelineEvent) -> None:
        """Keep what the pipeline heard and what it wants said."""
        data = event.data or {}
        if event.type is PipelineEventType.STT_END:
            self._turn["heard"] = (data.get("stt_output") or {}).get("text")
        elif event.type is PipelineEventType.INTENT_END:
            speech = ((data.get("intent_output") or {}).get("response") or {}).get("speech") or {}
            self._turn["reply"] = (speech.get("plain") or {}).get("speech")
        elif event.type is PipelineEventType.TTS_END:
            self._turn["token"] = (data.get("tts_output") or {}).get("token")
        elif event.type is PipelineEventType.ERROR:
            self._turn["error"] = data.get("code") or "error"
            _LOGGER.info("the pipeline ended a turn with %s: %s", data.get("code"), data.get("message"))
