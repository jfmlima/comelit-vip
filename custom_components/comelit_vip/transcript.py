"""A live transcript of what the visitor says, through Home Assistant's speech-to-text. Opt-in.

Whenever a call has its sound open, the entrance's sound is cut into
utterances by a small voice detector and each utterance is streamed to the
speech-to-text engine while it is still being spoken. The text is there as
soon as the engine answers after the end of the utterance. What we say
ourselves is known text and is added without any recognition.

Home Assistant's speech-to-text interface returns one result per stream and
has no partial results. So, for an utterance that goes on, the sound so far is
transcribed again every second and a half and shown as ``partial`` until the
final text replaces it.

Nothing here is ever logged but lengths and times.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import deque
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components import stt
from homeassistant.helpers import entity_registry as er

from .assist_satellite import _PCM, alaw_to_pcm16k
from .const import EVENT_TRANSCRIPT_SEGMENT

if TYPE_CHECKING:
    from .hub import ComelitVipHub

_LOGGER = logging.getLogger(f"{__package__}.satellite")

FRAME_MS = 20
PRE_ROLL_FRAMES = 10  # 200 ms kept from before speech was noticed
MAX_SEGMENT_MS = 10_000  # an utterance is cut here, so long speech still shows
INTERIM_EVERY = 1.5  # seconds between the interim transcriptions of an utterance that goes on
MIN_SPEECH_MS = 200  # shorter than this is a click, not a word
PARTIAL_MIN_GAP = 0.25  # at most four updates a second for interim text
HISTORY_CALLS = 50
# Mean absolute sample value above which a frame counts as speech, and how far above the noise it must be.
ENERGY_FLOOR = 250
ENERGY_OVER_NOISE = 3.0
# Engines that run on the local network. Any other needs the owner's explicit yes.
LOCAL_PLATFORMS = frozenset({"wyoming", "whisper", "faster_whisper", "vosk", "speech_to_phrase", "sherpa_onnx", "stt_local"})

_MAGNITUDE = [abs(int.from_bytes(entry[:2], "little", signed=True)) for entry in _PCM]


def frame_energy(alaw: bytes) -> float:
    """Return the mean absolute sample value of an A-law frame."""
    return sum(_MAGNITUDE[byte] for byte in alaw) / len(alaw) if alaw else 0.0


def percentile(values: list[float], share: float) -> int | None:
    """Return the value below which ``share`` of the values lie, or None without values."""
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(int(len(ordered) * share), len(ordered) - 1)])


class LiveTranscript:
    """Cuts the entrance's sound into utterances and has them transcribed as they come."""

    def __init__(self, hub: ComelitVipHub) -> None:
        self.hub = hub
        self.enabled = False
        self.engine_id: str | None = None  # an stt entity; None takes the satellite's pipeline
        self.cloud_ok = False
        self.interim = True
        self.vad_ms = 500
        self.keep_days = 30
        # The call being transcribed.
        self.call_id = ""
        self.call_type = ""
        self.started: datetime | None = None
        self.turns: list[dict] = []
        self.partial = ""
        self.latest = ""
        # Calls that are over, newest last.
        self.history: deque[dict] = deque(maxlen=HISTORY_CALLS)
        # The voice detector.
        self._noise = 100.0
        self._pre: deque[bytes] = deque(maxlen=PRE_ROLL_FRAMES)
        self._speech_ms = 0
        self._silence_ms = 0
        self._queue: asyncio.Queue[bytes | None] | None = None
        self._buffer = bytearray()
        self._last_interim = 0.0
        self._last_partial = 0.0
        self._pending: set[asyncio.Task] = set()
        self._warned = False
        # Times, never words.
        self.segments = 0
        self.final_ms: list[float] = []  # end of speech to the final text
        self.overhead_ms: list[float] = []  # of that, what was not the engine
        self.interim_ms: list[float] = []  # sound in to interim text

    # ------------------------------------------------------------------ the engine
    def _engine(self) -> tuple[Any, str] | None:
        """Return the speech-to-text engine and the language to ask it for, or None if there is none to use."""
        hass = self.hub.hass
        engine_id, language = self.engine_id, None
        if not engine_id:
            with contextlib.suppress(Exception):
                from homeassistant.components.assist_pipeline import async_get_pipeline

                satellite = self.hub.satellite
                pipeline = async_get_pipeline(hass, satellite._resolve_pipeline() if satellite else None)
                engine_id, language = pipeline.stt_engine, pipeline.stt_language
        engine = stt.async_get_speech_to_text_engine(hass, engine_id) if engine_id else None
        if engine is None:
            return None
        if not self.cloud_ok and not is_local(hass, engine_id):
            if not self._warned:
                self._warned = True
                _LOGGER.warning(
                    "no live transcript: %s is not known to run locally. Pick a local engine, or allow this one in the options",
                    engine_id,
                )
            return None
        languages = list(getattr(engine, "supported_languages", []) or [])
        if language not in languages:
            language = next((item for item in languages if item.lower().startswith("de")), languages[0] if languages else "de")
        return engine, language

    @staticmethod
    def _metadata(language: str) -> stt.SpeechMetadata:
        return stt.SpeechMetadata(
            language=language,
            format=stt.AudioFormats.WAV,
            codec=stt.AudioCodecs.PCM,
            bit_rate=stt.AudioBitRates.BITRATE_16,
            sample_rate=stt.AudioSampleRates.SAMPLERATE_16000,
            channel=stt.AudioChannels.CHANNEL_MONO,
        )

    async def _recognise(self, engine: Any, language: str, stream: AsyncIterator[bytes]) -> str:
        try:
            result = await engine.async_process_audio_stream(self._metadata(language), stream)
        except Exception as err:
            _LOGGER.info("speech-to-text failed: %s", type(err).__name__)
            return ""
        return (result.text or "").strip() if result.result == stt.SpeechResultState.SUCCESS else ""

    # ------------------------------------------------------------------ a call
    def begin(self, call_id: str, call_type: str) -> None:
        """Start the transcript of a call, and wake the engine so that the first utterance does not wait for it."""
        self.call_id, self.call_type, self.started = call_id, call_type, datetime.now(UTC)
        self.turns, self.partial, self.latest = [], "", ""
        self._reset_detector()
        self.hub._notify("transcript", {})
        if self.enabled and (found := self._engine()) is not None:

            async def _silence() -> AsyncIterator[bytes]:
                yield bytes(16000 * 2 // 5)  # 200 ms: enough to load the model and open the connection

            self._task(self._recognise(found[0], found[1], _silence()))

    def _task(self, coro: Any) -> asyncio.Task:
        task = self.hub._spawn(coro, "comelit_vip.transcript")
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)
        return task

    def add(self, who: str, text: str | None) -> None:
        """Add a turn: what the visitor said, or what we said, which is known without listening."""
        if not text or not (self.enabled or who == "visitor"):
            return
        if not self.call_id:
            self.begin(self.hub.ring_id or f"call-{datetime.now(UTC):%H%M%S}", "call")
        turn = {"t": datetime.now(UTC).isoformat(timespec="seconds"), "who": who, "text": text}
        self.turns.append(turn)
        self.latest = text
        if who == "visitor":
            self.partial = ""
        _LOGGER.debug("transcript turn by %s, %d characters", who, len(text))
        self.hub._fire({"type": EVENT_TRANSCRIPT_SEGMENT, "call_id": self.call_id, **turn})
        self.hub._notify("transcript", {})

    async def finish(self) -> None:
        """End the call's transcript: take the utterance that is still open, then keep the turns."""
        if not self.call_id:
            return
        self._end_segment()
        if self._pending:
            with contextlib.suppress(Exception):
                await asyncio.wait(list(self._pending), timeout=5)
        if self.turns and self.enabled:
            self.history.append(
                {
                    "call_id": self.call_id,
                    "type": self.call_type,
                    "at": self.started.isoformat(timespec="seconds") if self.started else None,
                    "turns": list(self.turns),
                }
            )
            self.prune()
            self.hub._save_history()
        self.call_id, self.partial = "", ""
        self.hub._notify("transcript", {})

    def prune(self) -> None:
        """Drop transcripts older than the days the owner wants them kept."""
        oldest = (datetime.now(UTC) - timedelta(days=self.keep_days)).isoformat()
        kept = [item for item in self.history if (item.get("at") or "9") >= oldest]
        self.history.clear()
        self.history.extend(kept)

    # ------------------------------------------------------------------ the sound
    def _reset_detector(self) -> None:
        self._pre.clear()
        self._speech_ms = self._silence_ms = 0
        self._queue = None
        self._buffer = bytearray()

    def feed(self, alaw: bytes) -> None:
        """Take 20 ms of the entrance's sound. Cheap, on the event loop; only the engine's work is elsewhere."""
        if not self.enabled or self.hub.conversation_active:
            return  # off; or the satellite's pipeline is listening and hands us the text
        energy = frame_energy(alaw)
        speech = energy > max(ENERGY_FLOOR, self._noise * ENERGY_OVER_NOISE)
        if not speech:
            self._noise += (energy - self._noise) * 0.05  # follow the background slowly
        if self._queue is None:
            self._pre.append(alaw)
            if speech:
                self._start_segment()
            return
        pcm = alaw_to_pcm16k(alaw)
        self._queue.put_nowait(pcm)
        self._buffer += pcm
        self._speech_ms += FRAME_MS
        self._silence_ms = 0 if speech else self._silence_ms + FRAME_MS
        if self._silence_ms >= self.vad_ms or self._speech_ms >= MAX_SEGMENT_MS:
            self._end_segment()
        elif self.interim and self._speech_ms / 1000 - self._last_interim >= INTERIM_EVERY:
            self._last_interim = self._speech_ms / 1000
            self._task(self._interim(bytes(self._buffer), asyncio.get_running_loop().time()))

    def _start_segment(self) -> None:
        if not self.call_id:
            self.begin(self.hub.ring_id or f"call-{datetime.now(UTC):%H%M%S}", "call")
        found = self._engine()
        if found is None:
            self._pre.clear()
            return
        self._queue = asyncio.Queue()
        self._buffer = bytearray()
        for frame in self._pre:
            pcm = alaw_to_pcm16k(frame)
            self._queue.put_nowait(pcm)
            self._buffer += pcm
        self._pre.clear()
        self._speech_ms, self._silence_ms, self._last_interim = len(self._buffer) // 32 // FRAME_MS * FRAME_MS, 0, 0.0
        self._task(self._segment(found[0], found[1], self._queue))

    def _end_segment(self) -> None:
        if self._queue is not None:
            self._queue.put_nowait(None)
            self._queue = None
            self._speech_ms = self._silence_ms = 0

    async def _segment(self, engine: Any, language: str, queue: asyncio.Queue[bytes | None]) -> None:
        """Stream one utterance to the engine while it is spoken, and add its text when the engine answers."""
        loop = asyncio.get_running_loop()
        times = {"bytes": 0}

        async def _stream() -> AsyncIterator[bytes]:
            while (chunk := await queue.get()) is not None:
                times["bytes"] += len(chunk)
                yield chunk
            times["end"] = loop.time()

        engine_started = loop.time()
        text = await self._recognise(engine, language, _stream())
        done = loop.time()
        if times["bytes"] < MIN_SPEECH_MS * 32:
            return
        self.segments += 1
        if "end" in times:
            self.final_ms.append((done - times["end"]) * 1000)
            del self.final_ms[:-200]
        if text:
            before = loop.time()
            self.add("visitor", text)
            self.overhead_ms.append((loop.time() - before) * 1000)
            del self.overhead_ms[:-200]
        _LOGGER.debug(
            "utterance of %d ms transcribed %d ms after its end, %d characters, engine busy %d ms",
            times["bytes"] // 32,
            (done - times.get("end", done)) * 1000,
            len(text),
            (done - engine_started) * 1000,
        )

    async def _interim(self, pcm: bytes, taken: float) -> None:
        """Transcribe an utterance that is still going on, for the text shown meanwhile."""
        found = self._engine()
        if found is None:
            return

        async def _stream() -> AsyncIterator[bytes]:
            yield pcm

        text = await self._recognise(found[0], found[1], _stream())
        now = asyncio.get_running_loop().time()
        if not text or self._queue is None or now - self._last_partial < PARTIAL_MIN_GAP:
            return  # nothing heard, the utterance is over meanwhile, or too soon after the last update
        self._last_partial = now
        self.interim_ms.append((now - taken) * 1000)
        del self.interim_ms[:-200]
        self.partial = text
        self.hub._notify("transcript", {})

    # ------------------------------------------------------------------ reports
    def report(self) -> dict:
        """Return counts and times for the diagnostics. No text."""
        return {
            "enabled": self.enabled,
            "engine": self.engine_id or "the satellite's pipeline",
            "end_of_speech_ms": self.vad_ms,
            "interim": self.interim,
            "utterances": self.segments,
            "turns_now": len(self.turns),
            "calls_kept": len(self.history),
            "end_of_speech_to_text_ms": {"p50": percentile(self.final_ms, 0.5), "p95": percentile(self.final_ms, 0.95)},
            "sound_to_interim_text_ms": {"p50": percentile(self.interim_ms, 0.5), "p95": percentile(self.interim_ms, 0.95)},
            "our_overhead_ms": {"p50": percentile(self.overhead_ms, 0.5), "p95": percentile(self.overhead_ms, 0.95)},
        }


def is_local(hass: Any, engine_id: str | None) -> bool:
    """Return whether a speech-to-text engine is known to run on the local network."""
    if not engine_id:
        return False
    entry = er.async_get(hass).async_get(engine_id)
    platform = entry.platform if entry is not None else engine_id.split(".")[-1]
    return platform in LOCAL_PLATFORMS
