"""The runtime object behind a config entry."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import secrets
from collections import deque
from collections.abc import AsyncIterator, Callable, Coroutine, Iterable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store

from . import debug
from .capture import DEFAULT_BUNDLE_HOURS, FLUSH_SECONDS, Capture, CaptureLogs, default_until
from .const import (
    AUTH_FAILURES_BEFORE_REAUTH,
    BUS_EVENT,
    CALL_ANSWERED,
    CALL_IDLE,
    CALL_LIVE_VIEW,
    CALL_RINGING,
    CONF_PANEL_CACHE,
    CONNECTION_MAX_AGE,
    DEFAULT_CALL_BUDGET,
    DEFAULT_CALL_COOLDOWN,
    DEFAULT_CONVERSATION_SECONDS,
    DEFAULT_DOOR_HOLD_INTERVAL,
    DEFAULT_LIVE_VIEW_SECONDS,
    DEFAULT_PREVIEW_CLIP_SECONDS,
    DEFAULT_QUICK_REPLIES,
    DEFAULT_RECONNECT_MAX,
    DEFAULT_RECORD_DIRNAME,
    DEFAULT_RECORD_SECONDS,
    DEFAULT_TALK_GAIN,
    DEFAULT_TRANSCRIPT_DAYS,
    DEFAULT_VIDEO_FPS,
    DEFAULT_WEB_PORT,
    DOMAIN,
    EVENT_ANSWERED,
    EVENT_ANSWERED_ELSEWHERE,
    EVENT_CALL_ENDED,
    EVENT_DOOR_HOLD_ENDED,
    EVENT_DOOR_RELEASED,
    EVENT_FLOOR_CALL,
    EVENT_INTERNAL_CALL,
    EVENT_MISSED_CALL,
    EVENT_PANEL_WOKE,
    EVENT_RING,
    EVENT_RING_PREVIEW,
    EVENT_SPEAKER,
    EVENT_SPOKEN,
    EVENT_TRANSCRIPT,
    EVENT_VIDEO_GRABBED,
    GRAB_INTERVAL,
    GRAB_MAX_SECONDS,
    KEEPALIVE_INTERVAL,
    KIT_KEEPALIVE_INTERVAL,
    LATE_RING_WINDOW,
    LIVE_VIEW_ARM_WINDOW,
    MANUFACTURER,
    MAX_DOOR_HOLD,
    MODE_AUTO,
    MODE_BUILDING,
    MODE_KIT,
    MODE_UNKNOWN,
    ON_DEMAND_CONNECT,
    ON_DEMAND_CONNECT_BUILDING,
    ON_DEMAND_RETRY_GAP,
    PROBE_INTERVAL,
    RECONNECT_BACKOFF,
    REGISTRATION_REFRESH,
    RING_FILES_KEPT,
    SPEAK_MAX_SECONDS,
    STABLE_CONNECTION,
    STORM_COUNT,
    STORM_WINDOW,
    TRANSCRIPT_DIRNAME,
    WATCHDOG_INTERVAL,
    reconnect_delay,
)
from .viper import DeviceInfo, PanelConfig, RingEvent, VideoCall, ViperSession, async_discover
from .viper.ctp import CAUSE_ANSWERED_ELSEWHERE, CAUSE_BUSY, TAG_ENTRANCE, TAG_FLOOR_CALL
from .viper.models import Actuator, Door, find_pm_always_on
from .viper.rtsp import DEFAULT_HOST, EXPOSED_HOST, RelayClosedError, RtspRelay
from .viper.session import CtpConnection, ViperAuthError, ViperError, ViperPeerClosedError, ViperRefusedError
from .viper.tasks import end_task

_LOGGER = logging.getLogger(__name__)
_LINK, _CALL, _DOOR, _MEDIA = (debug.logger(name) for name in ("link", "call", "door", "media"))
_SATELLITE, _SPEAKER = debug.logger("satellite"), debug.logger("speaker_id")

# The first key frame arrives two to three seconds after the stream opens.
SNAPSHOT_TIMEOUT = 45.0
RECORD_GRACE = 30.0
TERMINATE_GRACE = 5.0
# After a door release inside a ring we answered for it: how long the call is
# held before the hang-up, as the app does.
IN_RING_HANGUP_DELAY = 1.5
# After the last viewer of an answered ring left: how long the relay gets to
# join again before the call is hung up.
RING_VIEW_GRACE = 1.0
HISTORY_CALLS = 50
HISTORY_SAVE_DELAY = 5.0
# How long a press waits for our own hang-up to take effect before it goes the idle way.
HANGUP_WAIT = 5.0
# After an explicit answer, how long the call is kept without a viewer.
ANSWER_VIEW_GRACE = 30.0
# After an answer during a preview, how long the sound may take on the
# preview's channels before the call is joined again on fresh ones.
VOICE_FALLBACK = 4.0
# How long saying something waits for the sound of the call to open.
VOICE_CALL_WAIT = 6.0
# The panel offers its media a moment after the ring starts.
RING_SNAPSHOT_DELAY = 0.4  # the panel offers media 0.2 s after the INVITE
# A 6741W was seen to send on a call for a minute after we released it. A call refused
# as busy within this time is that, and a frame on the old call puts off the next one.
PREPARE_REPLIES_DELAY = 20.0  # after the start, when the text-to-speech engines are loaded
TEARDOWN_WINDOW = 90.0
LATE_FRAME_COOLDOWN = 5.0
# How a door release went out, in the words of the sensor and the logbook.
RELEASE_PATHS = {"ring": "in-ring", "answered_call": "in-call", "idle": "idle", "idle_after_reconnect": "idle"}


def default_record_path(hass: HomeAssistant) -> str:
    """Return the default clip folder, inside Home Assistant's media folder."""
    media = hass.config.media_dirs.get("local") or hass.config.path("media")
    return str(Path(media) / DEFAULT_RECORD_DIRNAME)


class PanelAsleepError(ViperError):
    """A monitor in Building mode did not answer: its Wi-Fi is off between calls."""


class ComelitVipHub:
    """Owns the session, the RTSP relay and the reconnect logic."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        *,
        unique_id: str | None = None,
        host: str,
        token: str,
        port: int,
        rtsp_port: int,
        rtsp_host: str | None = None,
        expose_stream: bool = False,
        web_port: int = DEFAULT_WEB_PORT,
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.unique_id = unique_id or entry_id
        self.host = host
        self.token = token
        self.port = port
        self.web_port = web_port
        self.rtsp_port = rtsp_port
        self.rtsp_host = rtsp_host
        self.expose_stream = expose_stream
        self.session = ViperSession(host, port, logger=_LINK)
        self.session.call_log = _CALL
        self.session.wire = debug.logger("viper.wire")
        self.relay: RtspRelay | None = None
        self.config: PanelConfig | None = None
        self.device: DeviceInfo | None = None
        self.last_ring: datetime | None = None
        self.snapshots: dict[str, bytes] = {}
        self.snapshots_at: dict[str, datetime] = {}
        self.snapshot_on_ring = False
        self.record_on_ring = False
        self.record_seconds = DEFAULT_RECORD_SECONDS
        self.record_path = default_record_path(hass)
        self.local_ip: str | None = None
        self._processes: set[asyncio.subprocess.Process] = set()
        self._clip_number = 0
        self._attempt = 0
        self._auth_failures = 0
        self._captures_owed: dict[bytes, str] = {}
        self._connected_at: float | None = None
        self._listeners: list[Callable[[str, dict], None]] = []
        self._supervisor: asyncio.Task | None = None
        self._changed = asyncio.Event()
        self._immediate = False
        self._replacing = False
        self._stopping = False
        # Building or Kit: an option, or read from the panel if it says.
        self.mode_option: str = MODE_AUTO
        self.pm_always_on: bool | None = None
        self.server_info: dict | None = None
        # Keep-awake and recovery. None takes the default of the mode.
        self.keepalive_option: float | None = None
        self.probe_interval: float = PROBE_INTERVAL
        # Waking: when the link went down, when the last try began, how the last wake went.
        self._down_since: float | None = None
        self._last_try = 0.0
        self._woke = False
        self._woke_at = 0.0
        self.wakes = 0
        self.last_wake: datetime | None = None
        self.last_connect_seconds: float | None = None
        self.last_down_seconds: float | None = None
        self.call_budget: float = DEFAULT_CALL_BUDGET
        self.last_call: VideoCall | None = None
        # Self activation: off unless switched on, and then only armed by an explicit action.
        self.live_view = False
        self.live_view_seconds: float = DEFAULT_LIVE_VIEW_SECONDS
        self.live_view_default: float | None = None
        self._armed_until = 0.0
        self._armed_target: str | None = None
        self._armed_by = ""
        self._live: dict | None = None
        self._live_timer: asyncio.TimerHandle | None = None
        self._live_hold = False
        self._armed_sound = False
        self.live_view_sound = True
        self.video_hd = False
        self.video_size: tuple[int, int] | None = None  # None: 320x240, or the larger picture with video_hd
        self.video_fps = DEFAULT_VIDEO_FPS
        self.video_bitrate: int | None = None  # None: the app's value for the size
        # Holding a door open: releases repeated for this long after a press. 0 is one release.
        self.door_hold_default: float | None = None
        self.door_hold_seconds: float = 0.0
        self.door_hold_interval: float = DEFAULT_DOOR_HOLD_INTERVAL
        self._holds: dict[str, dict] = {}
        self.live_sessions = 0
        self.live_seconds = 0.0
        self.live_log: deque[dict] = deque(maxlen=20)
        self._last_grab: float | None = None
        # Held while a ring is being answered, so that the relay does not join it half answered.
        self._ring_lock = asyncio.Lock()
        # Calls in progress by connection id, and the last ones that ended.
        self._calls: dict[bytes, dict] = {}
        self.call_log: deque[dict] = deque(maxlen=HISTORY_CALLS)
        # What survives a restart: calls, presses, times, the last picture. Never sound, never words.
        self._store: Store = Store(hass, 1, f"{DOMAIN}.{entry_id}.history")
        self.last_pictures: dict[str, dict] = {}
        self._gain_once: float | None = None
        from .transcript import LiveTranscript

        self.transcript = LiveTranscript(self)
        self.last_missed: datetime | None = None
        # Door presses: the ones in flight by target, and how the last ones went.
        self._opening: dict[str, asyncio.Task] = {}
        self._tasks: set[asyncio.Task] = set()
        self.link_log: deque[dict] = deque(maxlen=50)
        self._connect_cause = "the integration was set up"
        self.trace = debug.Trace()
        self.trace_until: datetime | None = None
        self.trace_minutes = 30
        self.trace_to_file = False
        self._trace_timer: Callable[[], None] | None = None
        self.press_log: deque[dict] = deque(maxlen=20)
        # After a call of our own the panel needs a while before it takes the next one.
        self.call_cooldown: float = DEFAULT_CALL_COOLDOWN
        self.cooldown_ends: datetime | None = None
        self._cooldown_until = 0.0
        self._cooldown_timer: Callable[[], None] | None = None
        self._teardown_until = 0.0  # until then the panel may still be ending our last call
        # The long debug capture. What is stored of it: the days it was started with, and when it stops.
        self.capture = Capture(Path(hass.config.path(DOMAIN)) / "capture", [token])
        self.capture.meta = lambda: {"our": self.session.source, "mode": self.mode}
        self.capture_days = 0
        self.capture_bundle_hours = DEFAULT_BUNDLE_HOURS
        self._capture_run: dict = {"days": 0, "until": None}
        self._capture_task: asyncio.Task | None = None
        self._capture_shown: tuple = ()
        # On a ring from an entrance, reply to it at once (without answering),
        # so that a later press only has to answer and release.
        self.prearm_ring = True
        self.preview_on_ring = True
        self.preview_clip_seconds: float = DEFAULT_PREVIEW_CLIP_SECONDS
        # The timeline of the last ring, in ms from the ring.
        self.ring_timing: dict = {}
        # Saying something at the entrance.
        self.quick_replies: list[str] = list(DEFAULT_QUICK_REPLIES)
        self.satellite: Any = None  # the Assist satellite entity, once it is added
        self.last_said: dict = {}
        # Responder: the switch that lets the satellite answer a ring for a conversation.
        self.responder_mode = False
        self.transcripts = False
        self.transcript_days = DEFAULT_TRANSCRIPT_DAYS
        self.speaker_id: Any = None  # a SpeakerId backend, if one is configured
        # What is known about who rings now: from an automation (category, note) and from the voice.
        self.visitor: dict = {}
        self.ring_id = ""
        self._conversation_started = self.now()
        self._ring_actions_used: set[tuple] = set()
        self._previous_ring_at: float | None = None
        self._ring_gap: int | None = None
        self.conversation_active = False
        self.conversation_max_seconds: float = DEFAULT_CONVERSATION_SECONDS
        # Takes the entrance's sound of an answered call, A-law, while somebody listens.
        self.audio_sink: Callable[[bytes], None] | None = None
        self.speak_auto_answer = True
        self.talk_gain: float = DEFAULT_TALK_GAIN
        self.talk_gain_default: float | None = None
        self._speak_lock = asyncio.Lock()
        # Speech latency: when it was asked for, and the last figures. Rendered quick replies, by text and volume.
        self._speak_asked = 0.0
        self._speak_ms: int | None = None
        self._speak_cached = False
        self._spoken = b""
        self.speak_latency: dict[str, deque[int]] = {"rendered": deque(maxlen=50), "cached": deque(maxlen=50)}
        self._reply_cache: dict[tuple, bytes] = {}
        self._ring_started = 0.0
        self.planned_recycles = 0
        self.grabs = 0
        self.grab_seconds = 0.0
        self._guard_timer: Callable[[], None] | None = None
        self.reconnect_option: float | None = None
        # What the link has been through, for the sensors and the diagnostics.
        self.connects = 0
        self.disconnects = 0
        self.connect_failures = 0
        self.probes = 0
        self.storms = 0
        self.storm = False
        self.last_connected: datetime | None = None
        self.last_disconnected: datetime | None = None
        self.last_disconnect_reason: str | None = None
        self.last_error: str | None = None
        self.last_command_before_drop: str | None = None
        self._peer_closes: deque[float] = deque(maxlen=STORM_COUNT)
        # A command that cannot wait for the backoff.
        self._urgent = asyncio.Event()
        self._urgent_until = 0.0
        self._urgent_tried = False
        self._link_up = asyncio.Event()

    @property
    def available(self) -> bool:
        """Return whether connected and registered.

        The panel keeps answering probes on a connection it has stopped
        delivering calls over, so connected alone is not enough. A connection
        being replaced on purpose counts as up until the replacement fails.
        """
        return (self.session.connected and self.session.registered) or self._replacing

    # ------------------------------------------------------------------ history
    def _history(self) -> dict:
        """Return what is kept across restarts. Bounded by count; no sound and no words of anybody."""
        return {
            "calls": list(self.call_log),
            "door_presses": list(self.press_log),
            "last_ring": self.last_ring.isoformat() if self.last_ring else None,
            "last_missed": self.last_missed.isoformat() if self.last_missed else None,
            "ring_timing": dict(self.ring_timing),
            "pictures": dict(self.last_pictures),
            # Only there if the owner turned the live transcript on.
            "transcripts": list(self.transcript.history),
            "capture": dict(self._capture_run),
        }

    @callback
    def _save_history(self) -> None:
        self._store.async_delay_save(self._history, HISTORY_SAVE_DELAY)

    async def _load_history(self) -> None:
        """Take the history of before the restart, so that sensors and the camera have it before the panel answers."""
        data = await self._store.async_load() or {}
        self.call_log.extend(data.get("calls", []))
        self.press_log.extend(data.get("door_presses", []))
        self.ring_timing = dict(data.get("ring_timing") or {})
        with contextlib.suppress(TypeError, ValueError):
            self.last_ring = datetime.fromisoformat(data["last_ring"]) if data.get("last_ring") else None
            self.last_missed = datetime.fromisoformat(data["last_missed"]) if data.get("last_missed") else None
        self.last_pictures = {k: v for k, v in (data.get("pictures") or {}).items() if isinstance(v, dict)}
        self.transcript.history.extend(item for item in data.get("transcripts") or [] if isinstance(item, dict))
        self.transcript.prune()
        if isinstance(data.get("capture"), dict):
            self._capture_run = {"days": data["capture"].get("days", 0), "until": data["capture"].get("until")}
        for target, picture in self.last_pictures.items():
            still = await self.hass.async_add_executor_job(_read_jpeg, Path(picture.get("snapshot") or "/nonexistent"))
            if still:
                self.snapshots[target] = still
                with contextlib.suppress(TypeError, ValueError):
                    self.snapshots_at[target] = datetime.fromisoformat(picture["at"])

    async def async_clear_history(self) -> None:
        """Forget the calls, the presses, the times and the last pictures. Files in the clip folder stay."""
        self.call_log.clear()
        self.press_log.clear()
        self.last_ring = self.last_missed = None
        self.ring_timing = {}
        self.last_pictures = {}
        self.transcript.history.clear()
        self.snapshots.clear()
        self.snapshots_at.clear()
        await self._store.async_remove()
        self._notify("event", {})
        self._notify("snapshot", {})

    def _link_event(self, what: str, cause: str, level: int = logging.INFO) -> None:
        """Log one change of the link with its cause, and keep it for the diagnostics."""
        self.link_log.append({"at": datetime.now(UTC).isoformat(), "event": what, "cause": cause})
        _LINK.log(level, "%s: %s", what, cause)

    def _spawn(self, coro: Coroutine, name: str) -> asyncio.Task:
        """Start a task this hub owns. It is cancelled when the hub shuts down, and nothing waits for it."""
        task = self.hass.async_create_background_task(coro, name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    @property
    def mode(self) -> str:
        """Return the monitor's installation mode.

        The option if set. Else inferred from the panel's ``pm-always-on``
        flag: off is taken as Building mode, on as Kit mode. Else unknown.
        """
        if self.mode_option != MODE_AUTO:
            return self.mode_option
        if self.pm_always_on is None:
            return MODE_UNKNOWN
        return MODE_KIT if self.pm_always_on else MODE_BUILDING

    @property
    def mode_source(self) -> str:
        """Return where the mode comes from."""
        if self.mode_option != MODE_AUTO:
            return "option"
        return "none" if self.pm_always_on is None else "inferred from pm-always-on"

    @property
    def keepalive_interval(self) -> float:
        """Return the silence after which the panel is probed.

        Only in Kit mode is that short. In Building mode the Wi-Fi is powered
        down between calls and no traffic keeps it up.
        """
        if self.keepalive_option is not None:
            return self.keepalive_option
        return KIT_KEEPALIVE_INTERVAL if self.mode == MODE_KIT else KEEPALIVE_INTERVAL

    @property
    def reconnect_max(self) -> float:
        """Return the longest wait between reconnect attempts."""
        return DEFAULT_RECONNECT_MAX if self.reconnect_option is None else self.reconnect_option

    @property
    def probing(self) -> bool:
        """Return whether a down link is tried at a steady pace instead of being backed off from.

        Yes unless the monitor is known to stay on the network (Kit mode).
        Not during a storm of closes by the panel either: that panel is awake
        and turning us away, and trying faster only makes it worse.
        """
        return self.mode != MODE_KIT and not self.storm

    # ------------------------------------------------------------------ lifecycle
    async def async_setup(self, cached: dict | None = None) -> None:
        """Connect, register for calls, and start the relay.

        If the monitor does not answer and ``cached`` holds the address books
        of an earlier connection, start from those: the entities exist, and
        the supervisor connects when the monitor is back. A monitor in
        Building mode is off the network except around a call.
        """
        await self._load_history()
        await self.async_sync_capture()
        try:
            await self._connect()
        except ViperAuthError:
            raise
        except (ViperError, OSError) as err:
            if cached is None:
                raise
            self.config = PanelConfig.from_response(cached)
            self.pm_always_on = find_pm_always_on(cached)
            self._down_since = asyncio.get_running_loop().time()
            self.connect_failures += 1
            self.last_error = str(err)
            _LINK.info("%s does not answer (%s); starting from the stored address books", self.host, err)
        entrances = [address for _name, address in self.config.entrances] if self.config is not None else []
        if not entrances:
            _LINK.info("no entrance panel in the configuration, so there is no video to relay")
        else:
            relay = RtspRelay(
                self._start_call,
                targets=entrances,
                host=EXPOSED_HOST if self.expose_stream else DEFAULT_HOST,
                port=self.rtsp_port,
                logger=debug.logger("rtsp"),
            )
            try:
                await relay.start()
            except OSError as err:
                _LINK.error("no video: the RTSP relay could not listen on port %s (%s)", self.rtsp_port, err)
            else:
                relay.guard.log = debug.logger("bus_guard")
                relay.guard.budget = self.call_budget
                relay.guard.on_trip = self._on_guard_trip
                relay.guard_exempt = lambda target: self._ring_for(target) is not None
                relay.busy_forgiven = self._forgive_busy
                self.relay = relay
        self._supervisor = asyncio.create_task(self._supervise(), name="comelit_vip.link")

    async def async_shutdown(self) -> None:
        """Stop everything this entry owns."""
        self._stopping = True
        if self._guard_timer is not None:
            self._guard_timer()
            self._guard_timer = None
        if self._trace_timer is not None:
            self._trace_timer()
            self._trace_timer = None
        self.trace.stop()
        if self._cooldown_timer is not None:
            self._cooldown_timer()
            self._cooldown_timer = None
        if self.capture.active:
            # Stopped, not ended: it goes on after the restart, until its time is up.
            await self._capture_flush()
            self._capture_stop()
        if self._live_timer is not None:
            self._live_timer.cancel()
            self._live_timer = None
        supervisor, self._supervisor = self._supervisor, None
        if supervisor is not None:
            await end_task(supervisor)
        await self._store.async_save(self._history())
        for task in list(self._tasks):
            await end_task(task)
        await self._stop_processes()
        if self.relay is not None:
            await self.relay.stop()
            self.relay = None
        await self.session.close()

    async def _connect(self, timeout: float | None = None) -> None:
        """Authenticate, register for calls, read the configuration.

        With a configuration from an earlier connection the registration
        comes first, and the configuration is read again after it: a monitor
        that just woke is ringing, and the call is delivered to whoever is
        registered.
        """
        loop = asyncio.get_running_loop()
        self.session.on_ring = self._on_ring
        self.session.on_call_end = self._on_call_end
        self.session.on_disconnect = self._on_disconnect
        self.session.on_late_frame = self._on_late_frame
        self._last_try = loop.time()
        await self.session.connect(timeout)
        answered = loop.time()
        # Set before registering: a ring can arrive before this method returns.
        self._woke = self._down_since is not None and self.mode != MODE_KIT
        self._woke_at = answered
        discovery = asyncio.create_task(async_discover(self.host)) if self.device is None else None
        try:
            await self.session.authenticate(self.token)
            known = self.config
            if known is None:
                self.config = await self.session.get_configuration("all")
            else:
                self.session.adopt_configuration(known)
            await self.session.start_ctp()
            self.last_connect_seconds = round(loop.time() - answered, 3)
            self._report_wake(loop.time())
            if known is not None:
                # A failed read keeps the old books; a lost link shows below.
                with contextlib.suppress(ViperError):
                    self.config = await self.session.get_configuration("all")
            if not (self.session.connected and self.session.registered):
                raise ViperError("the connection was lost while it was being set up")
        except BaseException:
            if discovery is not None:
                await end_task(discovery)
            await self.session.close()
            raise
        if discovery is not None:
            self.device = await discovery
        if self.server_info is None:
            # Once is enough: model, firmware and the capability list do not change.
            with contextlib.suppress(ViperError, OSError):
                self.server_info = await self.session.server_info()
        self.pm_always_on = find_pm_always_on(self.config.raw) if self.config else None
        self._remember()
        self.local_ip = self.session.local_address
        self._connected_at = loop.time()
        self._down_since = None
        self._auth_failures = 0
        self._replacing = False
        self.connects += 1
        self.last_connected = datetime.now(UTC)
        self.last_error = None
        self._link_up.set()
        self._notify("connection", {"available": self.available})
        self._link_event(
            "connected",
            f"{self._connect_cause}; registered {self.last_connect_seconds} s after the port answered; mode {self.mode}",
        )
        self._connect_cause = "the connection was lost"
        _LINK.debug(
            "connected to %s (%s) as %s",
            self.host,
            self.device.model if self.device else "unknown model",
            self.config.source if self.config else "?",
        )

    @callback
    def _report_wake(self, now: float) -> None:
        """Say that the monitor is back on the network, if it was off it."""
        if not self._woke or self._down_since is None:
            return
        self.wakes += 1
        self.last_wake = datetime.now(UTC)
        self.last_down_seconds = round(now - self._down_since, 1)
        data = {
            "type": EVENT_PANEL_WOKE,
            "down_seconds": self.last_down_seconds,
            "connect_seconds": self.last_connect_seconds,
            "mode": self.mode,
            "timestamp": self.last_wake.isoformat(),
        }
        _LINK.info(
            "%s is back on the network after %.0f s; registered %.2f s after its port answered",
            self.host,
            self.last_down_seconds,
            self.last_connect_seconds or 0.0,
        )
        self._notify("event", data)
        self.hass.bus.async_fire(BUS_EVENT, {"entry_id": self.entry_id, **data})

    @callback
    def _remember(self) -> None:
        """Keep the address books in the entry, and tell the device registry what the monitor is."""
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if entry is None or self.config is None:
            return
        cache = self.config.cache()
        if entry.data.get(CONF_PANEL_CACHE) != cache:
            self.hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_PANEL_CACHE: cache})
        if self.device is None:
            return
        # Entities made from the stored address books did not know the model.
        registry = dr.async_get(self.hass)
        # Newer Home Assistant has a lookup by one identifier, and deprecates the old call for it.
        by_identifier = getattr(registry, "async_get_device_by_identifier", None)
        if by_identifier is not None:
            device = by_identifier((DOMAIN, self.unique_id), self.entry_id)
        else:
            device = registry.async_get_device(identifiers={(DOMAIN, self.unique_id)})
        if device is not None and device.model != self.device.model:
            registry.async_update_device(
                device.id,
                model=self.device.model,
                sw_version=self.device.firmware,
                serial_number=self.device.vip_address,
            )

    @callback
    def _on_disconnect(self, error: Exception | None) -> None:
        """Handle the session reporting a connection that died on its own."""
        if self._stopping:
            return
        closed_by_panel = isinstance(error, ViperPeerClosedError)
        self.disconnects += 1
        self.last_disconnected = datetime.now(UTC)
        self.last_disconnect_reason = "closed_by_panel" if closed_by_panel else "network"
        self.last_error = str(error) if error else None
        self.last_command_before_drop = self.session.last_command_report()
        # In Building mode the monitor leaves the network after every call.
        level = logging.INFO if self.mode == MODE_BUILDING else logging.WARNING
        self._connect_cause = f"the connection was lost ({self.last_disconnect_reason}: {error})"
        self.link_log.append(
            {
                "at": datetime.now(UTC).isoformat(),
                "event": "disconnected",
                "cause": f"{self.last_disconnect_reason}: {error}; last command: {self.last_command_before_drop}",
            }
        )
        _LINK.log(
            level,
            "connection to %s lost (%s): %s. Last command sent: %s. Call in progress: %s",
            self.host,
            self.last_disconnect_reason,
            error,
            self.last_command_before_drop,
            "yes" if self.session.calls_active else "no",
        )
        if closed_by_panel:
            self._note_peer_close()
        self._lower_link()

    def _note_peer_close(self) -> None:
        """Tell a storm of closes by the panel from a single one, and say what it means."""
        now = asyncio.get_running_loop().time()
        self._peer_closes.append(now)
        if len(self._peer_closes) < STORM_COUNT or now - self._peer_closes[0] > STORM_WINDOW or self.storm:
            return
        self.storm = True
        self.storms += 1
        _LINK.warning(
            "%s closed the connection %d times within %.0f s. The token was accepted each time, so this is not "
            "an authentication failure. The usual cause is a second client on the same app user: the panel keeps "
            "one connection per user. Give Home Assistant a user slot of its own. A monitor with a weak Wi-Fi "
            "link can look the same",
            self.host,
            STORM_COUNT,
            now - self._peer_closes[0],
        )

    @callback
    def _lower_link(self, *, immediate: bool = False, quiet: bool = False) -> None:
        """Take the one transition to a down link and wake the supervisor.

        A quiet transition is a planned replacement: the entities hear of it
        only if the new connection fails.
        """
        self._replacing = quiet
        self._link_up.clear()
        if not quiet and self._down_since is None:
            self._down_since = asyncio.get_running_loop().time()
        if not quiet:
            self._notify("connection", {"available": False})
        # A connection that dies at once usually means another client holds
        # this user; keep the backoff climbing.
        if self._connected_at is not None:
            lifetime = asyncio.get_running_loop().time() - self._connected_at
            if lifetime >= STABLE_CONNECTION:
                self._attempt = 0
                self._peer_closes.clear()
                self.storm = False
            else:
                _LINK.debug("connection lasted only %.1fs; keeping the longer backoff", lifetime)
        self._connected_at = None
        self._immediate = immediate
        self._changed.set()

    @callback
    def _report_down(self) -> None:
        """Tell the entities about a replacement that did not come up."""
        if self._replacing:
            self._replacing = False
            self._notify("connection", {"available": False})

    async def _supervise(self) -> None:
        """Keep the link up. This is the only task that builds a connection."""
        while not self._stopping:
            try:
                if self.session.connected:
                    await self._wait_for_change(min(WATCHDOG_INTERVAL, self.keepalive_interval))
                    if self._stopping:
                        return
                    await self._watchdog_pass()
                elif not await self._raise_link():
                    return
            except Exception:
                _LINK.exception("the link supervisor failed a pass")

    async def _wait_for_change(self, timeout: float) -> None:
        """Sleep until the link changes or the timeout runs out."""
        self._changed.clear()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._changed.wait(), timeout)

    async def _raise_link(self) -> bool:
        """Bring the link up once, after the backoff owed.

        Returns False when reauthentication was started and the supervisor
        should stop.
        """
        # Advance the backoff before the first await, so an exception below
        # cannot leave it where it was.
        urgent = self._urgent_until > asyncio.get_running_loop().time()
        if urgent:
            # A button press is waiting: no backoff, only a breath between tries.
            delay = ON_DEMAND_RETRY_GAP if self._urgent_tried else 0.0
            self._urgent_tried = True
        elif self._immediate:
            delay = 0.0
            self._immediate = False
            self._attempt = 0
        else:
            delay = reconnect_delay(self._attempt, self.reconnect_max, RECONNECT_BACKOFF)
            self._attempt += 1
            if self.probing:
                # Measured from the start of the last try, so that tries against
                # a host that swallows packets follow each other without a gap.
                elapsed = asyncio.get_running_loop().time() - self._last_try
                delay = max(0.0, min(delay, self.probe_interval - elapsed))
            _LINK.debug("reconnecting to %s in %.1fs (attempt %d)", self.host, delay, self._attempt)
        # The session does not own the video call; the relay does.
        if self.relay is not None:
            with contextlib.suppress(Exception):
                await self.relay.abandon_call()
        if urgent:
            await asyncio.sleep(delay)
        elif delay:
            # A button press ends the wait.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._urgent.wait(), delay)
        self._urgent.clear()
        if self._stopping:
            return True
        try:
            # A try on a sleeping monitor ends when the next one is due.
            await self._connect(self.probe_interval if self.probing and not urgent else None)
        except ViperAuthError as err:
            self.connect_failures += 1
            self.last_error = f"token refused (response code {err.code})"
            self._report_down()
            # The panel's response code for a slot another client holds, as
            # against a bad token, is not known. Setup still reauths at once.
            self._auth_failures += 1
            if self._auth_failures < AUTH_FAILURES_BEFORE_REAUTH:
                _LINK.warning(
                    "%s refused the token (response code %s), %d of %d before a new one is asked for",
                    self.host,
                    err.code,
                    self._auth_failures,
                    AUTH_FAILURES_BEFORE_REAUTH,
                )
                return True
            _LINK.error(
                "token rejected by %s %d times (response code %s); asking for a new one",
                self.host,
                self._auth_failures,
                err.code,
            )
            entry = self.hass.config_entries.async_get_entry(self.entry_id)
            if entry is not None:
                entry.async_start_reauth(self.hass)
            return False
        except (ViperError, OSError) as err:
            self.connect_failures += 1
            self.last_error = str(err)
            self._report_down()
            _LINK.debug("reconnect attempt %d failed: %s", self._attempt, err)
            return True
        if not self.available:
            # The socket died during the handshake.
            _LINK.warning("the connection to %s did not survive being set up", self.host)
            await self.session.close()
            self._connected_at = None
            self._link_up.clear()
            self._notify("connection", {"available": False})
        return True

    async def _watchdog_pass(self) -> None:
        """Renew, probe, recycle: one pass."""
        if not self.session.connected:
            return
        now = asyncio.get_running_loop().time()
        if not await self._keep_registered():
            return
        if not await self._probe_if_quiet(now):
            return
        await self._recycle_if_stale(now)

    async def _keep_registered(self) -> bool:
        """Renew the lease when it is old. Returns whether the link survived."""
        age = self.session.registration_age
        if age is None:
            _LINK.warning("connected to %s but not registered; reconnecting", self.host)
            await self._drop_connection()
            return False
        if age < REGISTRATION_REFRESH:
            return True
        try:
            await self.session.refresh_registration()
        except (ViperError, OSError) as err:
            _LINK.warning("could not renew the registration with %s (%s); reconnecting", self.host, err)
            await self._drop_connection()
            return False
        _LINK.debug("renewed the registration with %s after %.0fs", self.host, age)
        return True

    async def _probe_if_quiet(self, now: float) -> bool:
        """Probe the panel if it has been silent for too long.

        This is also what keeps a Wi-Fi monitor awake: with nothing to hear,
        its radio sleeps, and it then closes or loses the connection.
        """
        if now - self.session.last_rx < self.keepalive_interval * 0.9:
            return True
        self.probes += 1
        try:
            await self.session.server_info()
        except (ViperError, OSError) as err:
            _LINK.warning("%s stopped answering (%s); reconnecting", self.host, err)
            await self._drop_connection()
            return False
        return True

    async def _recycle_if_stale(self, now: float) -> None:
        """Replace a connection old enough for its lease to be in doubt.

        It is not confirmed that a renewal moves the panel's lease; a fresh
        connection does.
        """
        if self._connected_at is None or now - self._connected_at < CONNECTION_MAX_AGE:
            return
        if self._calls_in_progress():
            _LINK.debug("connection to %s is due for recycling but a call is up", self.host)
            return
        self.planned_recycles += 1
        self._connect_cause = "planned: a fresh registration lease, taken every 50 minutes"
        self._link_event(
            "recycling", f"the connection is {now - self._connected_at:.0f} s old; taking a fresh registration lease"
        )
        await self.session.close()
        self._lower_link(immediate=True, quiet=True)

    def _calls_in_progress(self) -> bool:
        """Return whether anything would notice the connection going away."""
        if any(not task.done() for task in self._opening.values()):
            return True  # a door press is on its way
        return self.session.calls_active or (self.relay is not None and self.relay.viewers > 0)

    async def _drop_connection(self) -> None:
        """Close the connection and report it down. The caller logs why."""
        await self.session.close()
        if not self._stopping:
            self._lower_link()

    # ------------------------------------------------------------------ events
    def add_listener(self, listener: Callable[[str, dict], None]) -> Callable[[], None]:
        """Subscribe an entity callback. Returns the unsubscribe function."""
        self._listeners.append(listener)

        def _remove() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(listener)

        return _remove

    def _notify(self, kind: str, data: dict) -> None:
        if kind == "event" and data:
            self.capture.note("event", **data)
        for listener in list(self._listeners):
            try:
                listener(kind, data)
            except Exception:
                _LINK.exception("listener failed for %s", kind)

    @callback
    def _on_ring(self, event: RingEvent) -> None:
        """Report an incoming call."""
        entrance = self._is_entrance_call(event)
        if entrance:
            self.last_ring = event.received_at
        # A call right after the monitor came back was ringing before Home
        # Assistant was there to hear it.
        late = self._woke and self.hass.loop.time() - self._woke_at < LATE_RING_WINDOW
        data = {
            "type": EVENT_RING if entrance else EVENT_FLOOR_CALL if event.tag == TAG_FLOOR_CALL else EVENT_INTERNAL_CALL,
            "caller": event.caller,
            "callee": event.callee,
            "origin": event.origin,
            "timestamp": event.received_at.isoformat(),
            "late": late,
        }
        if entrance:
            now = self.hass.loop.time()
            data["seconds_since_last_ring"] = None if self._previous_ring_at is None else round(now - self._previous_ring_at)
            self._ring_gap = data["seconds_since_last_ring"]
            self._previous_ring_at = now
            self.ring_id = secrets.token_hex(4)
            self.transcript.begin(self.ring_id, "ring")
            self._ring_actions_used.clear()
            self.visitor = {}
            data["ring_id"] = self.ring_id
        if event.tag:
            data["kind"] = event.tag.decode("ascii", "replace")
        if entrance and self.config is not None:
            data["entrance"] = self.config.entrance_name(event.origin)
        if event.body:
            data["detail"] = event.body.hex()
        _CALL.info(
            "%s from %s, kind %s, ring id %s%s",
            data["type"],
            event.origin or "?",
            data.get("kind"),
            self.ring_id if entrance else "-",
            ", late: the monitor had just come back" if late else "",
        )
        self._calls[event.connection] = {
            "type": data["type"],
            "origin": event.origin,
            "kind": data.get("kind"),
            "at": event.received_at,
            "started": self.hass.loop.time(),
            "answered": False,
            "late": late,
            "ring_id": data.get("ring_id"),
            "seconds_since_last_ring": data.get("seconds_since_last_ring"),
        }
        self._notify("event", data)
        self.hass.bus.async_fire(BUS_EVENT, {"entry_id": self.entry_id, **data})
        if entrance and self.prearm_ring:
            self._spawn(self._prearm(event), "comelit_vip.prearm")
        if self._live is not None and self.relay is not None:
            # A call came in while we look at the entrance: give way at once.
            self._live["reason"] = "a call came in"
            self._spawn(self.relay.end_session(), "comelit_vip.yield")
        if entrance:
            self._ring_started = self.hass.loop.time()
            self.ring_timing = {"at": event.received_at.isoformat()}
        if entrance and (self.preview_on_ring or self.snapshot_on_ring):
            # From the ring's own call: no call of ours, and the visitor is still there.
            self._spawn(self._ring_preview(event), "comelit_vip.ring_preview")
        # The panel refuses an outbound call during a ring (RELEASE cause 8).
        if entrance and self.live_view and (self.snapshot_on_ring or self.record_on_ring):
            self._captures_owed[event.connection] = event.origin

    def _is_entrance_call(self, event: RingEvent) -> bool:
        """Return whether this call is from an entrance panel.

        A floor call names the entrance panel as its origin too, so only the
        tag tells them apart; the address book is the fallback for an unknown
        tag.
        """
        if event.tag == TAG_FLOOR_CALL:
            return False
        if event.tag == TAG_ENTRANCE:
            return True
        _CALL.debug("call with an unknown kind tag %r; falling back to the address book", event.tag)
        return self.config is not None and self.config.is_entrance(event.origin)

    @callback
    def _on_call_end(self, event: RingEvent, cause: int | None) -> None:
        """Report the end of a call, and whether anybody here answered it."""
        call = self._calls.pop(event.connection, None) or {}
        answered = bool(call.get("answered"))
        duration = round(self.hass.loop.time() - call["started"], 1) if call else None
        now = datetime.now(UTC)
        base = {"caller": event.caller, "origin": event.origin, "cause": cause, "timestamp": now.isoformat()}
        if call.get("kind"):
            base["kind"] = call["kind"]
        if call.get("ring_id"):
            # So that whoever announced the ring can find its notification again.
            base["ring_id"] = call["ring_id"]
            base["seconds_since_last_ring"] = call["seconds_since_last_ring"]
        base["call_type"] = call.get("type")
        if not answered:
            # Cause 10 is what a wired monitor showed when the wall monitor took
            # the call. Without it, a call somebody answered at the wall monitor
            # cannot be told from one nobody answered.
            elsewhere = cause == CAUSE_ANSWERED_ELSEWHERE
            if not elsewhere:
                self.last_missed = now
            outcome = {"type": EVENT_ANSWERED_ELSEWHERE if elsewhere else EVENT_MISSED_CALL, **base}
            self._notify("event", outcome)
            self.hass.bus.async_fire(BUS_EVENT, {"entry_id": self.entry_id, **outcome})
        if call:
            self.call_log.append(
                {
                    "at": call["at"].isoformat(),
                    "type": call["type"],
                    "kind": call["kind"],
                    "origin": call["origin"],
                    "late": call["late"],
                    "answered_here": answered,
                    "seconds": duration,
                    "cause": cause,
                }
            )
        _CALL.info(
            "call from %s ended: cause %s, answered here %s, after %s s", event.origin or "?", cause, answered, duration
        )
        self._save_history()
        if self.transcript.call_id and self.transcript.call_id == call.get("ring_id"):
            self._spawn(self.transcript.finish(), "comelit_vip.transcript_end")
        data = {"type": EVENT_CALL_ENDED, **base, "answered": answered, "duration": duration}
        self._notify("event", data)
        self.hass.bus.async_fire(BUS_EVENT, {"entry_id": self.entry_id, **data})
        target = self._captures_owed.pop(event.connection, None)
        if target is None:
            return
        if self.snapshot_on_ring:
            self._spawn(self._snapshot_after_ring(target), "comelit_vip.snapshot")
        if self.record_on_ring:
            self._spawn(self.async_record_clip(target=target), "comelit_vip.record")

    def _since_ring(self) -> int:
        """Return the ms since the last ring from an entrance started."""
        return round((asyncio.get_running_loop().time() - self._ring_started) * 1000)

    def media_url(self, path: str | Path | None) -> str | None:
        """Return the URL under which Home Assistant serves a file of its local media folder, for a notification."""
        local = self.hass.config.media_dirs.get("local")
        if path is None or local is None:
            return None
        try:
            return "/media/local/" + Path(path).relative_to(local).as_posix()
        except ValueError:
            return None

    def media_source_id(self, path: str | Path | None) -> str | None:
        """Return the media source id of a file in the local media folder, as an AI task takes an attachment."""
        url = self.media_url(path)
        return None if url is None else "media-source://media_source/local/" + url.removeprefix("/media/local/")

    async def _ring_preview(self, event: RingEvent) -> None:
        """Join the ring without answering; keep its first picture and, if wanted, a short clip.

        Nobody is waiting for this, so it logs rather than raises. It costs
        the bus nothing: the ring holds it. It ends with the ring.
        """
        await asyncio.sleep(RING_SNAPSHOT_DELAY)
        target = event.origin if self.config is None or self.config.is_entrance(event.origin) else self.config.entrance
        if target is None or self._ring_for(target) is None or self.relay is None:
            return
        url = self.stream_url("127.0.0.1", target)
        directory = Path(self.record_path)
        if url is None or not await self.hass.async_add_executor_job(self.hass.config.is_allowed_path, str(directory)):
            _MEDIA.info("no preview of the ring: %s is not a media folder or an allowed path", directory)
            return
        stamp = event.received_at.strftime("%Y%m%d-%H%M%S")
        picture = directory / f"ring-{stamp}.jpg"
        clip = directory / f"ring-{stamp}.mp4" if self.preview_on_ring and self.preview_clip_seconds > 0 else None
        try:
            await self.hass.async_add_executor_job(_prepare_folder, directory)
            await self.relay.prepare(target)
        except Exception as err:
            _MEDIA.info("no preview of the ring at %s: %s", target, err)
            return
        # The steps of a ring, in ms from the ring, for the diagnostics.
        self.ring_timing["ring_at"] = event.received_at.isoformat()
        self.ring_timing["preview_call_ms"] = self._since_ring()
        args = ["-rtsp_transport", "tcp", "-i", url, "-an"]
        args += ["-map", "0:v", "-frames:v", "1", "-q:v", "3", "-update", "1", "-y", str(picture)]
        if clip is not None:
            # Re-encoded to what every phone plays, with the index in front so
            # that a notification can start it at once.
            args += ["-map", "0:v", "-t", str(self.preview_clip_seconds), "-an"]
            args += ["-c:v", "libx264", "-profile:v", "baseline", "-pix_fmt", "yuv420p", "-preset", "veryfast"]
            args += ["-movflags", "+faststart", "-y", str(clip)]
        timeout = (self.preview_clip_seconds if clip is not None else 0) + SNAPSHOT_TIMEOUT
        ffmpeg = self._spawn(self._run_ffmpeg(args, timeout=timeout, capture=False), "comelit_vip.preview")
        base = {
            "type": EVENT_RING_PREVIEW,
            "entrance": target,
            "origin": event.origin,
            "ring_id": self.ring_id,
            "seconds_since_last_ring": self._ring_gap,
            # For an automation to time itself: now() minus this is the delay up to its action.
            "ring_at": event.received_at.isoformat(),
        }
        try:
            still = b""
            while not still:
                still = await self.hass.async_add_executor_job(_read_jpeg, picture)
                if ffmpeg.done():
                    break
                if not still:
                    await asyncio.sleep(0.1)
            if still:
                self.snapshots[target] = still
                self.snapshots_at[target] = datetime.now(UTC)
                self.ring_timing["snapshot_ms"] = self._since_ring()
                call = self.last_call
                if call is not None and call.first_video_at is not None:
                    self.ring_timing["first_frame_ms"] = round((call.first_video_at - self._ring_started) * 1000)
                self.last_pictures[target] = {
                    "snapshot": str(picture),
                    "video": None,
                    "at": self.snapshots_at[target].isoformat(),
                }
                self._save_history()
                self._notify("snapshot", {"entrance": target, "bytes": len(still)})
                self._fire(
                    {
                        **base,
                        "stage": "picture",
                        "snapshot": str(picture),
                        "snapshot_url": self.media_url(picture),
                        "snapshot_media_id": self.media_source_id(picture),
                        "first_frame_ms": self.ring_timing.get("first_frame_ms"),
                        "snapshot_ms": self.ring_timing["snapshot_ms"],
                        "since_ring_ms": self._since_ring(),
                    }
                )
                self.ring_timing["picture_event_ms"] = self._since_ring()
                if not self.record_on_ring:
                    self._captures_owed.pop(event.connection, None)  # the picture owed after the ring is not needed
            _code, _out, stderr = await ffmpeg
            size = await self.hass.async_add_executor_job(_size, clip) if clip is not None else 0
            if size:
                self.ring_timing["clip_ms"] = self._since_ring()
                if target in self.last_pictures:
                    self.last_pictures[target]["video"] = str(clip)
                self._save_history()
                self._fire(
                    {
                        **base,
                        "stage": "clip",
                        "snapshot": str(picture) if still else None,
                        "snapshot_url": self.media_url(picture) if still else None,
                        "video": str(clip),
                        "video_url": self.media_url(clip),
                        "clip_ms": self.ring_timing["clip_ms"],
                        "since_ring_ms": self._since_ring(),
                    }
                )
                self.ring_timing["clip_event_ms"] = self._since_ring()
            elif not still:
                _MEDIA.info("no picture from the ring at %s: %s", target, stderr.decode(errors="replace").strip()[:300])
        finally:
            if not ffmpeg.done():
                await end_task(ffmpeg)

    def _fire(self, data: dict) -> None:
        """Send an event to the entities and to the bus."""
        data = {**data, "timestamp": datetime.now(UTC).isoformat()}
        self._notify("event", data)
        self.hass.bus.async_fire(BUS_EVENT, {"entry_id": self.entry_id, **data})

    async def _snapshot_after_ring(self, target: str) -> None:
        """Take the picture owed after a ring; nobody is waiting, so log rather than raise."""
        try:
            await self.async_capture_snapshot(target)
        except ViperError as err:
            _MEDIA.error("could not take a picture of %s after the ring: %s", target, err)

    # ------------------------------------------------------------------ actions
    async def _ensure_link(self) -> None:
        """Bring the link up now, for a command that cannot wait for the backoff.

        Raises ViperError if the panel cannot be reached in time. The caller
        then fails; nothing is kept to be sent later. A monitor in Building
        mode that does not answer is asleep, and that is reported after a
        few seconds rather than retried for long.
        """
        if self.session.connected and self.session.registered:
            return
        if self._supervisor is None or self._supervisor.done():
            if self._auth_failures >= AUTH_FAILURES_BEFORE_REAUTH:
                raise ViperError("not connected to the intercom: it rejected the token; authenticate again")
            raise ViperError("not connected to the intercom")
        building = self.mode == MODE_BUILDING
        window = ON_DEMAND_CONNECT_BUILDING if building else ON_DEMAND_CONNECT
        self._connect_cause = "a button press needed the link"
        self._link_event("reconnecting now", "a command needs the link, which is down")
        self._urgent_until = asyncio.get_running_loop().time() + window
        self._urgent_tried = False
        self._urgent.set()
        self._changed.set()
        try:
            await asyncio.wait_for(self._link_up.wait(), window)
        except TimeoutError as err:
            if building:
                raise PanelAsleepError(
                    "the panel is asleep (Building mode). Opening works only during a call. Nothing was sent"
                ) from err
            raise ViperError(
                f"not connected to the intercom, and it could not be reached within {window:.0f} s "
                f"({self.last_error or 'no answer'}); nothing was sent"
            ) from err
        finally:
            self._urgent_until = 0.0

    @callback
    def _on_guard_trip(self) -> None:
        """Show the bus guard as tripped, and as clear again when its cool-down is over."""
        self._notify("guard", {})
        if self.relay is None:
            return
        remaining = self.relay.guard.blocked_until - asyncio.get_running_loop().time()
        if self._guard_timer is not None:
            self._guard_timer()
        self._guard_timer = async_call_later(self.hass, max(remaining, 0) + 0.5, self._on_guard_clear)

    @callback
    def _on_guard_clear(self, _now: datetime) -> None:
        self._guard_timer = None
        self._notify("guard", {})

    async def async_set_trace(self, on: bool) -> None:
        """Switch the protocol trace on or off. On, it switches itself off after ``trace_minutes``."""
        if self._trace_timer is not None:
            self._trace_timer()
            self._trace_timer = None
        if not on:
            self.trace.stop()
            self.trace_until = None
            self._notify("trace", {})
            return
        path = None
        if self.trace_to_file:
            path = Path(self.hass.config.path(DOMAIN)) / f"trace-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}.log"
        await self.hass.async_add_executor_job(self.trace.start, path)
        self.trace_until = datetime.now(UTC) + timedelta(minutes=self.trace_minutes)
        self._trace_timer = async_call_later(self.hass, self.trace_minutes * 60, self._trace_expired)
        _LINK.info("protocol trace on for %d minutes%s", self.trace_minutes, f", also to {path}" if path else "")
        self._notify("trace", {})

    @callback
    def _trace_expired(self, _now: datetime | None) -> None:
        if self._trace_timer is not None:
            self._trace_timer()
            self._trace_timer = None
        self.trace.stop()
        self.trace_until = None
        _LINK.info("protocol trace off: its time is up")
        self._notify("trace", {})

    def history(self) -> dict:
        """Return what happened lately, for the diagnostics and the debug bundle. No words of any conversation."""
        return {
            "link_events": list(self.link_log),
            "door_presses": list(self.press_log),
            "calls": list(self.call_log),
            "calls_of_our_own": self.live_report(),
            "bus_guard": self.guard_report(),
            "last_ring_timing": dict(self.ring_timing),
            "live_transcript": self.transcript.report(),
            "latency": self.latency_report(),
            "debug_capture": self.capture.report(),
            # Traffic nothing here asked for, by kind, without addresses. Frames on calls we had released, too.
            "unsolicited": {
                "counts": dict(self.session.unsolicited_counts),
                "recent": list(self.session.unsolicited),
                "frames_on_released_calls": self.session.late_frames,
            },
            "satellite": {
                "responder_mode": self.responder_mode,
                "conversation_active": self.conversation_active,
                "last_conversation_turns": [
                    {"at": turn["at"], "who": turn["who"], "characters": len(turn["text"])}
                    for turn in (self.satellite.turns if self.satellite is not None else [])
                ],
                "last_said": {key: value for key, value in self.last_said.items() if key != "text"},
                "visitor": dict(self.visitor),
            },
        }

    def latency_report(self) -> dict:
        """Return how long things took, as the median and the 95th percentile of what is remembered. All in ms."""
        from .transcript import percentile

        def spread(values: Iterable[float | None]) -> dict:
            known = [value for value in values if value is not None]
            return {"p50": percentile(known, 0.5), "p95": percentile(known, 0.95), "count": len(known)}

        presses = [item for item in self.press_log if item.get("ok")]
        own = [item for item in self.live_log if item.get("video_frames")]
        return {
            "door_release": {
                label: spread(item.get("ms") for item in presses if RELEASE_PATHS.get(item.get("path")) == label)
                for label in ("idle", "in-ring", "in-call")
            },
            "live_view_first_video": spread(item.get("first_video_ms") for item in own),
            "live_view_first_audio": spread(item.get("first_audio_ms") for item in own if item.get("sound")),
            # From the request to the first frame of speech on its way to the entrance.
            "speech_rendered": spread(self.speak_latency["rendered"]),
            "speech_quick_reply_cached": spread(self.speak_latency["cached"]),
            "quick_replies_rendered_ahead": len(self._reply_cache),
            # One ring only: the last. In ms from the ring.
            "last_ring": dict(self.ring_timing),
            "transcript_end_of_speech_to_text": self.transcript.report().get("end_of_speech_to_text_ms"),
        }

    async def async_debug_bundle(self, diagnostics: dict) -> str:
        """Write the diagnostics, the trace and the recent history into one zip, scrubbed. Returns its path."""
        parts = {
            "diagnostics.json": diagnostics,
            "history.json": self.history(),
            "trace.log": "\n".join(self.trace.lines) or "the protocol trace was not on",
        }
        folder = Path(self.record_path) / "debug"
        if not await self.hass.async_add_executor_job(self.hass.config.is_allowed_path, str(folder)):
            raise ViperError(f"{folder} is not in a media folder or in allowlist_external_dirs")
        files: list[Path] = []
        if self.capture_bundle_hours > 0:
            if self.capture.active:
                await self._capture_flush()
            since = self.now() - timedelta(hours=self.capture_bundle_hours)
            files = await self.hass.async_add_executor_job(self.capture.list_files, since)
        path = await self.hass.async_add_executor_job(debug.write_bundle, folder, parts, [self.token], files)
        _LINK.info("debug bundle written to %s", path)
        return path

    # ------------------------------------------------------------------ the long debug capture
    async def async_sync_capture(self) -> None:
        """Bring the capture in line with the option and with what was running before a restart.

        A changed number of days is a command: more than none starts a
        capture for that long, none stops it. An unchanged number carries on
        with what was running, until its time is up.
        """
        if self._capture_run.get("days") != self.capture_days:
            await self.async_set_capture(self.capture_days > 0)
            return
        until = None
        with contextlib.suppress(TypeError, ValueError):
            until = datetime.fromisoformat(self._capture_run["until"]) if self._capture_run.get("until") else None
        self.capture.until = until
        await self._capture_apply()

    async def async_set_capture(self, on: bool) -> None:
        """Switch the capture on, for the days of the option or one day if that is none, or off."""
        self.capture.until = default_until(self.capture_days or 1) if on else None
        self._capture_run = {
            "days": self.capture_days,
            "until": self.capture.until.isoformat() if self.capture.until else None,
        }
        self._save_history()
        await self._capture_apply()

    async def _capture_apply(self) -> None:
        """Start or stop recording, to match ``capture.until``."""
        capture = self.capture
        wanted = capture.until is not None and capture.until > self.now()
        if wanted and not capture.active:
            await self.hass.async_add_executor_job(capture.measure)
            capture.active = True
            self.session.tap = capture.frame
            # ponytail: the log handler is one for the process; a second intercom would share the first one's capture.
            debug.capture_logs(CaptureLogs(capture, debug.ROOT, debug.wanted_level))
            self._capture_task = self._spawn(self._capture_loop(), "comelit_vip.capture")
            _LINK.info("debug capture on until %s, in %s", capture.until.isoformat(timespec="minutes"), capture.folder)
        elif not wanted:
            capture.until = None
            if capture.active:
                _LINK.info("debug capture off")
                await self._capture_flush()
                task, self._capture_task = self._capture_task, None
                self._capture_stop()
                if task is not None and task is not asyncio.current_task():
                    await end_task(task)
        self._notify("capture", {})

    def _capture_stop(self) -> None:
        self.capture.active = False
        self.session.tap = None
        debug.capture_logs(None)

    async def _capture_flush(self) -> None:
        """Write what was collected. Tell the sensor when the size or the state moved."""
        try:
            await self.hass.async_add_executor_job(self.capture.write, self.capture.take())
        except OSError as err:
            self.capture.paused = f"could not write ({err})"
        shown = (round(self.capture.size / 1024**2, 1), self.capture.paused)
        if shown != self._capture_shown:
            self._capture_shown = shown
            self._notify("capture", {})

    async def _capture_loop(self) -> None:
        """Write every few seconds, and stop when the time is up."""
        while self.capture.until is not None and self.now() < self.capture.until:
            await asyncio.sleep(FLUSH_SECONDS)
            await self._capture_flush()
        if self.capture.active:
            _LINK.info("debug capture: its time is up")
            self._capture_run["until"] = None
            self._save_history()
            await self._capture_apply()

    # ------------------------------------------------------------------ the pause after a call of our own
    def _words(self, german: str, english: str) -> str:
        """Pick the wording for a message a person reads in the frontend."""
        return german if str(self.hass.config.language).startswith("de") else english

    @callback
    def _start_cooldown(self, seconds: float | None = None) -> None:
        """Refuse calls of our own for a while; never shortens a pause that is running."""
        seconds = self.call_cooldown if seconds is None else seconds
        loop = asyncio.get_running_loop()
        if seconds <= 0 or loop.time() + seconds <= self._cooldown_until:
            return
        self._cooldown_until = loop.time() + seconds
        self.cooldown_ends = self.now() + timedelta(seconds=seconds)
        if self._cooldown_timer is not None:
            self._cooldown_timer()
        self._cooldown_timer = async_call_later(self.hass, seconds + 0.2, self._cooldown_over)
        self._notify("live", {})

    @callback
    def _cooldown_over(self, _now: datetime) -> None:
        self._cooldown_timer = None
        self.cooldown_ends = None
        self._notify("live", {})

    @callback
    def _on_late_frame(self) -> None:
        """Wait a little longer: the panel is still ending our last call."""
        if asyncio.get_running_loop().time() < self._teardown_until:
            self._start_cooldown(LATE_FRAME_COOLDOWN)

    def _forgive_busy(self, err: Exception) -> bool:
        """Return whether a refused call is the panel still ending our last one, which is no fault of the bus."""
        if getattr(err, "cause", None) != CAUSE_BUSY or asyncio.get_running_loop().time() >= self._teardown_until:
            return False
        debug.logger("bus_guard").info("the panel is still busy with our last call; not counted, waiting again")
        self._start_cooldown()
        return True

    def guard_report(self) -> dict:
        """Return what the bus guard has seen, for the diagnostics and its sensor."""
        if self.relay is None:
            return {}
        guard = self.relay.guard
        now = asyncio.get_running_loop().time()
        call = self.last_call
        return {
            "tripped": guard.tripped(now),
            "trips": guard.trips,
            "last_trip": guard.last_trip or None,
            "blocked_seconds": round(max(guard.blocked_until - now, 0.0), 1),
            "calls": guard.calls,
            "call_seconds": round(guard.call_seconds, 1),
            "call_seconds_last_minute": round(guard.used(now), 1),
            "budget_per_minute": guard.budget,
            "restarts_per_viewer": guard.restarts,
            "last_call": None
            if call is None
            else {
                "target": call.target,
                "video_frames": call.frames,
                "audio_frames": call.audio_frames,
                "offered_audio_handle": call.audio_handle,
                "offered_video_handle": call.video_handle,
                "media_arrived_on": sorted(call.media_handles),
                "panel_audio_handle": call.tx_handle,
                "joined_a_ring": call.inbound is not None,
                "video": call.video_report(),
                "sound_open": call.voice,
                "talk_back_frames_sent": call.talk_sent,
                "talk_back_bytes_received": call.talk_received,
                "released_by_panel": call.released,
                "release_cause": call.release_cause,
                "end_reason": call.end_reason or None,
            },
        }

    @callback
    def async_options_changed(self) -> None:
        """Let the supervisor and the entities see changed options."""
        if self.relay is not None:
            self.relay.guard.budget = self.call_budget
        self._changed.set()
        self._notify("connection", {"available": self.available})

    async def async_reconnect(self) -> None:
        """Reconnect now if the link is down; raise ViperError if the panel does not answer."""
        await self._ensure_link()

    def _ring(self) -> CtpConnection | None:
        """Return the call the panel raised that is still up, if any."""
        return self.session.inbound_call()

    @property
    def call_state(self) -> str:
        """Return what the intercom is doing, as far as this session can see."""
        ring = self._ring()
        if ring is not None:
            return CALL_ANSWERED if ring.answered else CALL_RINGING
        return CALL_LIVE_VIEW if self._live is not None else CALL_IDLE

    @callback
    def _mark_answered(self, ring: CtpConnection) -> None:
        """Note that this ring was answered here, and say so once."""
        call = self._calls.get(ring.peer_id)
        if call is None or call["answered"]:
            return
        call["answered"] = True
        _CALL.info("ring from %s answered by Home Assistant", call["origin"])
        data = {
            "type": EVENT_ANSWERED,
            "origin": call["origin"],
            "kind": call["kind"],
            "timestamp": datetime.now(UTC).isoformat(),
        }
        self._notify("event", data)
        self.hass.bus.async_fire(BUS_EVENT, {"entry_id": self.entry_id, **data})

    def _ring_for(self, target: str) -> CtpConnection | None:
        """Return the ring from the entrance ``target`` that can be joined for its picture and sound, if any."""
        ring = self._ring()
        if ring is None or ring.event is None or ring.hung_up or not self._is_entrance_call(ring.event):
            return None
        if ring.event.origin == target:
            return ring
        # A panel may name the entrance without its mode prefix. With one entrance there is no doubt.
        if self.config is not None and len(self.config.entrances) == 1 and self.config.entrance == target:
            return ring
        return None

    async def _prearm(self, event: RingEvent) -> None:
        """Reply to a ring without answering it, so that a press does not have to start there."""
        ring = self._ring()
        if ring is None or ring.event is not event:
            return
        with contextlib.suppress(ViperError, OSError):
            await self.session.handshake(ring)

    async def async_open(
        self,
        target: Door | Actuator,
        *,
        by_user: bool = True,
        who: str | None = None,
        entity_id: str | None = None,
        context: Context | None = None,
    ) -> None:
        """Fire a door release or an actuator, reconnecting first if the link is down.

        The command is sent now or not at all: a failure raises, and nothing
        is queued for when the panel comes back.

        One at a time per target: a second press while one is on its way
        joins it and gets its result. No second command goes out.

        During a ring from an entrance the door is released the way the
        Comelit app does it: answer the ring, release inside that call, hang
        up. A release on a connection of its own during a ring is refused by
        some panels and makes others close the whole session, so it is never
        sent then.
        """
        if self.conversation_active and not by_user:
            # The responder talks with the visitor. No automation, no agent and
            # no tool call of a language model opens anything meanwhile.
            raise ViperError(
                "refused: the responder is talking with the visitor. Only a person pressing the button in "
                "Home Assistant can open a door during that"
            )
        hold = self._holds.get(target.key)
        if hold is not None:
            # Held open already: a press makes the time start again. No second row of releases.
            hold["until"] = asyncio.get_running_loop().time() + self.door_hold_seconds
            hold["presses"] += 1
            return
        running = self._opening.get(target.key)
        if running is not None and not running.done():
            if self.press_log:
                self.press_log[-1]["joined"] += 1
            await asyncio.shield(running)
            return
        task = self._spawn(self._open_timed(target, by_user, who, entity_id, context), "comelit_vip.open")
        self._opening[target.key] = task
        try:
            # Shielded: the command of a press that is given up on still finishes cleanly.
            await asyncio.shield(task)
        finally:
            if task.done() and self._opening.get(target.key) is task:
                del self._opening[target.key]

    async def _open_timed(
        self, target: Door | Actuator, by_user: bool, who: str | None, entity_id: str | None, context: Context | None
    ) -> None:
        """Run one press, time it, keep it, and report it: on the bus, in the log and in the logbook.

        The panel does not say whether the door opened. What is kept is that
        the release was sent and accepted, by whom, how, and how long it took.
        """
        loop = asyncio.get_running_loop()
        started = loop.time()
        record = {
            "at": datetime.now(UTC).isoformat(),
            "target": target.name,
            "path": "",
            "ok": False,
            "result": "failed",
            "by": "user" if by_user else "automation",
            "by_name": who,
            "ms": None,
            "error": None,
            "joined": 0,
        }
        self.press_log.append(record)
        steps: dict[str, int] = {}
        try:
            record["path"] = await self._open_once(target, steps, started)
            record["ok"] = True
            record["result"] = "ok"
        except ViperError as err:
            record["error"] = str(err)
            if isinstance(err, ViperRefusedError):
                record["result"] = "refused"
            raise
        finally:
            record["ms"] = round((loop.time() - started) * 1000)
            record["steps_ms"] = steps
            self._save_history()
            data = {"type": EVENT_DOOR_RELEASED, **{k: v for k, v in record.items() if k != "at"}, "timestamp": record["at"]}
            self._notify("event", data)
            self.hass.bus.async_fire(BUS_EVENT, {"entry_id": self.entry_id, **data})
            refusal = self._hold_refusal(target) if record["ok"] else "the release failed"
            if refusal is None:
                # The logbook entry comes when the hold is over, with its figures.
                hold = {
                    "until": loop.time() + self.door_hold_seconds,
                    "presses": 1,
                    "stop": asyncio.Event(),
                    "started": started,
                }
                self._holds[target.key] = hold
                self._spawn(self._hold_door(target, hold, record, entity_id, context), "comelit_vip.door_hold")
                self._notify("hold", {})
            else:
                if record["ok"] and self.door_hold_seconds > 0 and isinstance(target, Door):
                    record["hold_ended"] = refusal
                self._log_release(target, record, entity_id, context)
            _DOOR.info(
                "%s: %s after %d ms, path %s, steps %s",
                target.name,
                "sent" if record["ok"] else f"failed ({record['error']})",
                record["ms"],
                record["path"] or "none",
                steps,
            )

    def _log_release(self, target: Door | Actuator, record: dict, entity_id: str | None, context: Context | None) -> None:
        """Write one press into the logbook."""
        entry = {"name": target.name, "message": self._release_words(record), "domain": DOMAIN}
        if entity_id:
            entry["entity_id"] = entity_id
        self.hass.bus.async_fire("logbook_entry", entry, context=context)

    def _hold_refusal(self, target: Door | Actuator) -> str | None:
        """Return why this press is one release and no more, or None if the door is to be held open."""
        if self.door_hold_seconds <= 0 or not isinstance(target, Door):
            return "no hold asked for"
        if self.relay is not None and self.relay.guard.tripped(asyncio.get_running_loop().time()):
            return "bus guard tripped: one release only"
        return None

    @property
    def holding(self) -> bool:
        """Return whether a door is being held open now."""
        return bool(self._holds)

    def stop_holds(self) -> None:
        """Stop holding any door open. What the lock does with the last release cannot be taken back."""
        for hold in self._holds.values():
            hold["stop"].set()

    async def _hold_door(self, door: Door, hold: dict, record: dict, entity_id: str | None, context: Context | None) -> None:
        """Repeat the release until the hold is over.

        Pulses, never a held relay: each release drives the strike for the
        time set at the entrance panel, and the next one follows after
        ``door_hold_interval``. Each pulse takes the cheapest path that is
        valid then. A ring is never answered for a pulse, a link that is
        down is not raised for one, and a refusal ends the hold: the bus is
        somebody else's then.
        """
        loop = asyncio.get_running_loop()
        pulses, skipped, reason = 1, 0, "time"
        try:
            while True:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(hold["stop"].wait(), self.door_hold_interval)
                    reason = "stopped"
                    break
                # Never past the longest hold, however often it was pressed.
                until = min(hold["until"], loop.time() + MAX_DOOR_HOLD)
                if loop.time() >= until - 0.05:
                    break
                if self.relay is not None and self.relay.guard.tripped(loop.time()):
                    reason = "bus guard tripped"
                    break
                ring = self._ring()
                try:
                    if ring is not None:
                        usable = ring.answered and not ring.hung_up and ring.event is not None
                        if not (usable and self._is_entrance_call(ring.event)):
                            skipped += 1  # a ring is up; it is not answered for this
                            continue
                        await self.session.open_door_in_call(ring, door.address, door.output_index or 1)
                    elif not (self.session.connected and self.session.registered):
                        reason = "the link went down"
                        break
                    else:
                        await self.session.open_door(door.address, door.output_index)
                except ViperRefusedError as err:
                    reason = f"refused, cause {err.cause}"
                    break
                except (ViperError, ValueError) as err:
                    reason = str(err)
                    break
                pulses += 1
        finally:
            self._holds.pop(door.key, None)
            record.update(
                hold_s=round(loop.time() - hold["started"], 1),
                pulses=pulses,
                pulses_skipped=skipped,
                presses=hold["presses"],
                hold_ended=reason,
            )
            self._save_history()
            data = {
                "type": EVENT_DOOR_HOLD_ENDED,
                "target": door.name,
                **{k: record[k] for k in ("hold_s", "pulses", "hold_ended")},
            }
            self._notify("event", data)
            self._notify("hold", {})
            self.hass.bus.async_fire(BUS_EVENT, {"entry_id": self.entry_id, **data})
            self._log_release(door, record, entity_id, context)
            _DOOR.info("%s: held open %.1f s with %d release(s), ended by: %s", door.name, record["hold_s"], pulses, reason)

    def _release_words(self, record: dict) -> str:
        """Put one release in words for the logbook, which puts the door's name in front."""
        who = record["by_name"] or (
            self._words("einem Benutzer", "a user")
            if record["by"] == "user"
            else self._words("einer Automation", "an automation")
        )
        if record["ok"]:
            how = f"({RELEASE_PATHS.get(record['path'], record['path'])}, {record['ms']} ms)"
            if record.get("pulses"):
                how += self._words(
                    f", {record['hold_s']:.0f} s offen gehalten mit {record['pulses']} Impulsen ({record['hold_ended']})",
                    f", held open {record['hold_s']:.0f} s with {record['pulses']} releases ({record['hold_ended']})",
                )
            return self._words(f"geöffnet von {who} {how}", f"opened by {who} {how}")
        return self._words(
            f"nicht geöffnet, ausgelöst von {who} ({record['result']}): {record['error']}",
            f"not opened, asked for by {who} ({record['result']}): {record['error']}",
        )

    def door_releases(self) -> list[dict]:
        """Return the last releases, oldest first, in the words of the sensor."""
        return [
            {
                "at": item.get("at"),
                "door": item.get("target"),
                "result": item.get("result") or ("ok" if item.get("ok") else "failed"),
                "path": RELEASE_PATHS.get(item.get("path") or "", item.get("path") or None),
                "by": item.get("by_name") or item.get("by"),
                "latency_ms": item.get("ms"),
                "hold_s": item.get("hold_s"),
                "pulses": item.get("pulses"),
            }
            for item in self.press_log
        ]

    async def _open_once(self, target: Door | Actuator, steps: dict[str, int], started: float) -> str:
        """Send one command by the path that fits the moment. Returns the name of that path."""
        loop = asyncio.get_running_loop()

        def mark(step: str) -> None:
            steps[step] = round((loop.time() - started) * 1000)

        was_up = self.session.connected and self.session.registered
        await self._ensure_link()
        if not was_up:
            mark("reconnected")
        ring = self._ring()
        if ring is not None and ring.hung_up:
            # Our hang-up is on its way. A command now would meet a panel still in the call.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(ring.ended.wait(), HANGUP_WAIT)
            mark("call_over")
            ring = self._ring()
        try:
            if ring is not None:
                if isinstance(target, Actuator) or ring.event is None or not self._is_entrance_call(ring.event):
                    raise ViperError(
                        "the panel is busy with a call (ring). Nothing was sent: a command now can make it drop the "
                        "connection. Press again when the call is over"
                    )
                path = "answered_call" if ring.answered else "ring"
                await self._open_in_ring(ring, target, mark)
                return path
            if isinstance(target, Actuator):
                await self.session.open_actuator(target.address, target.module_index, target.output_index)
            else:
                await self.session.open_door(target.address, target.output_index)
            mark("confirmed")
            return "idle" if was_up else "idle_after_reconnect"
        except ValueError as err:
            raise ViperError(str(err)) from err

    async def _open_in_ring(self, ring: CtpConnection, door: Door, mark: Callable[[str], None]) -> None:
        """Answer the ring if nobody here has, release the door inside it, and hang up later if we answered for this."""
        for_this = not ring.answered
        if for_this:
            _DOOR.info("answering the ring from %s to release %s inside the call", ring.event.origin, door.name)
            await self.session.answer(ring)
            mark("answered")
        if ring.ended.is_set():
            raise ViperError("the call ended while it was being answered; nothing was released. Press again")
        self._mark_answered(ring)
        await self.session.open_door_in_call(ring, door.address, door.output_index or 1)
        mark("released")
        if for_this:
            # Not waited for: the press is done once the release is out.
            self._spawn(self._hang_up_after_release(ring), "comelit_vip.release_hangup")

    async def _hang_up_after_release(self, ring: CtpConnection) -> None:
        """Hang up the ring we answered only to release the door, unless somebody took the call meanwhile."""
        await asyncio.sleep(IN_RING_HANGUP_DELAY)
        if ring.keep or ring.ended.is_set():
            return
        with contextlib.suppress(ViperError):
            await self.session.hang_up(ring)

    async def async_answer(self) -> None:
        """Answer the ring from an entrance. Only ever called for an explicit press."""
        await self._ensure_link()
        ring = self._ring()
        if ring is None or ring.event is None:
            raise ViperError("nobody is ringing")
        if not self._is_entrance_call(ring.event):
            raise ViperError("this is not a call from an entrance; there is nobody to talk to")
        loop = asyncio.get_running_loop()
        pressed = loop.time()
        async with self._ring_lock:
            ring.keep = True  # an explicit answer: a door press no longer hangs up
            ring.answered_at = pressed
            await self.session.answer(ring)
            self._mark_answered(ring)
            self.ring_timing["answer_ms"] = round((loop.time() - pressed) * 1000)
            # A preview may be running: the ring was joined when it started.
            # Its channels are kept and the sound is opened on them, so the
            # viewers stay and nothing has to be set up again.
            call = self.last_call
            if call is not None and call.inbound is ring and not call.voice and call.conn is not None:
                with contextlib.suppress(ViperError, OSError):
                    await call.open_voice()
                self._spawn(self._watch_voice(call, ring, pressed), "comelit_vip.voice_watch")

    async def _watch_voice(self, call: VideoCall, ring: CtpConnection, pressed: float) -> None:
        """Note when the sound came. If it does not, join the call again on fresh channels."""
        loop = asyncio.get_running_loop()
        while loop.time() - pressed < VOICE_FALLBACK and not ring.ended.is_set():
            if call.first_audio_at is not None:
                self.ring_timing["answer_to_audio_ms"] = round((call.first_audio_at - pressed) * 1000)
                return
            await asyncio.sleep(0.05)
        if ring.ended.is_set() or call.conn is None:
            return
        _CALL.info("no sound on the channels of the preview; joining the call again on fresh ones")
        await call.close()

    @callback
    def _ring_view_closed(self, ring: CtpConnection) -> None:
        """Hang up an answered ring when nobody watches or listens any more.

        A call left answered with no one on it would hold the entrance until
        the panel gives up on it.
        """
        if not ring.answered or ring.ended.is_set():
            return

        async def _hang_up_if_alone() -> None:
            # After an explicit answer the viewer may still be on its way: the
            # answer came from a notification, the view opens a moment later.
            waited = asyncio.get_running_loop().time() - (ring.answered_at or 0.0)
            await asyncio.sleep(max(RING_VIEW_GRACE, ANSWER_VIEW_GRACE - waited if ring.keep else 0.0))
            if ring.ended.is_set():
                return
            if self.relay is not None and self.relay.serving is not None:
                return  # the relay joined the call again
            with contextlib.suppress(ViperError):
                await self.session.hang_up(ring)

        self._spawn(_hang_up_if_alone(), "comelit_vip.ring_view")

    async def to_alaw(self, source: str | None = None, data: bytes | None = None) -> bytes:
        """Turn a sound into G.711 A-law, 8 kHz, mono: what the entrance's speaker takes.

        ``data`` is the sound itself, in any format ffmpeg knows; ``source``
        a URL or a file to read it from.
        """
        gain, self._gain_once = (self.talk_gain if self._gain_once is None else self._gain_once), None
        # The gain comes before the A-law encoding, and a limiter after the
        # gain: loud is compressed at the top instead of being cut off flat.
        filters = f"volume={max(gain, 0) / 100:.2f},alimiter=limit=0.89:attack=5:release=50:level=disabled"
        args = ["-i", source or "pipe:0", "-vn", "-t", str(SPEAK_MAX_SECONDS), "-af", filters]
        args += ["-ar", "8000", "-ac", "1", "-f", "alaw", "pipe:1"]
        code, alaw, stderr = await self._run_ffmpeg(args, timeout=30, capture=True, stdin=data if source is None else None)
        if code != 0 or not alaw:
            raise ViperError(f"could not convert the sound: {stderr.decode(errors='replace').strip()[:200] or 'no output'}")
        return alaw

    def speakable_ring(self, *, may_answer: bool | None = None, live_ok: bool = True) -> CtpConnection | None:
        """Return the ring something can be said in now; None if it is the live view; or raise ViperError saying why not.

        Speaking needs a call that is up: a ring from an entrance, the call
        that followed it, or the call of the Live view switch. Nothing here
        ever places a call. A conversation of the satellite is never held on
        a live view (``live_ok`` False): talking to an entrance nobody rang
        at is for a person, not for an automation.
        """
        ring = self._ring()
        if ring is None or ring.event is None or ring.hung_up:
            if live_ok and self._live is not None and self.last_call is not None and self.last_call.conn is not None:
                return None
            raise ViperError(
                "nobody is ringing and the camera is not live; something can only be said during a ring, a call "
                "or a live view (nur während Klingeln, Gespräch oder Kamera live)"
            )
        if not self._is_entrance_call(ring.event):
            raise ViperError("this is not a call from an entrance; there is nobody to talk to")
        allowed = self.speak_auto_answer if may_answer is None else may_answer
        if not ring.answered and not allowed:
            raise ViperError("the ring has not been answered; press Answer first, or allow speaking to answer in the options")
        if self.relay is None or self.config is None:
            raise ViperError("the video relay is not running")
        return ring

    async def _play(self, call: VideoCall, sound: bytes | AsyncIterator[bytes], over: asyncio.Event) -> tuple[float, float]:
        """Queue the sound on the call, as it comes, and wait until it is said. Returns seconds said and seconds given."""
        given = bytearray()
        if isinstance(sound, (bytes, bytearray)):
            call.say(sound)
            given += sound
        else:
            async for chunk in sound:
                if over.is_set():
                    break
                call.say(chunk)
                given += chunk
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(over.wait(), call.speech_left + 0.3)
        self._spoken = bytes(given)
        if call.speech_started_at is not None and self._speak_asked:
            self._speak_ms = round((call.speech_started_at - self._speak_asked) * 1000)
        seconds = len(given) / 8000
        return seconds - call.speech_left, seconds

    async def async_say(
        self, alaw: bytes | AsyncIterator[bytes], *, by: str = "an announcement", text: str | None = None
    ) -> dict:
        """Say A-law sound at the entrance, inside the call that is up. Answers a ring first if the option allows it.

        The sound may come in pieces, as a text-to-speech engine makes it:
        each piece is said as it arrives.
        """
        if not self._speak_asked:
            self._speak_asked = asyncio.get_running_loop().time()
        self._speak_ms = None
        try:
            return await self._say(alaw, by, text)
        finally:
            self._speak_asked = 0.0

    async def _say(self, alaw: bytes | AsyncIterator[bytes], by: str, text: str | None) -> dict:
        await self._ensure_link()
        ring = self.speakable_ring()
        if ring is None:
            return await self._say_live(alaw, by, text)
        target = ring.event.origin if self.config.is_entrance(ring.event.origin) else self.config.entrance
        async with self._speak_lock:
            if ring.ended.is_set():
                raise ViperError("the call ended before anything could be said")
            answered_for_this = not ring.answered
            if answered_for_this:
                await self.async_answer()
            self.relay.holds += 1
            try:
                try:
                    await self.relay.prepare(target)
                except Exception as err:
                    raise ViperError(f"could not join the call: {err}") from err
                call = await self._voice_call(ring)
                said, seconds = await self._play(call, alaw, ring.ended)
                _SATELLITE.info("said %.1f s of %.1f s at %s, started by %s", said, seconds, target, by)
            finally:
                self.relay.holds -= 1
        return self._said(said, seconds, answered_for_this, text, "ring")

    async def _say_live(self, alaw: bytes | AsyncIterator[bytes], by: str, text: str | None) -> dict:
        """Say something on the call of the live view, opening its sound first if it has none."""
        call = self.last_call
        async with self._speak_lock:
            if call is None or call.done.is_set():
                raise ViperError("the live view ended before anything could be said")
            if not call.voice:
                # A call placed without sound. Whether the panel opens it this late is not certain.
                with contextlib.suppress(ViperError, OSError):
                    await call.open_voice()
            if not call.voice:
                raise ViperError("the sound of the live view did not open; nothing was said")
            said, seconds = await self._play(call, alaw, call.done)
            _SATELLITE.info("said %.1f s of %.1f s at %s in the live view, started by %s", said, seconds, call.target, by)
        return self._said(said, seconds, False, text, "live_view")

    def _said(self, said: float, seconds: float, answered: bool, text: str | None, during: str) -> dict:
        result = {
            "seconds": round(said, 1),
            "complete": said >= seconds - 0.05,
            "answered": answered,
            "during": during,
            "text": text,
            # From the request to the first frame of it on its way to the entrance.
            "latency_ms": self._speak_ms,
            "cached": self._speak_cached,
        }
        if self._speak_ms is not None:
            self.speak_latency["cached" if self._speak_cached else "rendered"].append(self._speak_ms)
        if text and text in self.quick_replies and not self._speak_cached and result["complete"]:
            self._reply_cache[self._reply_key(text)] = self._spoken
        self.last_said = result
        self.transcript.add("wir", text)
        self._fire({"type": EVENT_SPOKEN, **result})
        return result

    async def async_speak(
        self,
        text: str | None = None,
        *,
        media: str | None = None,
        volume: float | None = None,
        by: str = "the speak action",
    ) -> dict:
        """Say a text or play a sound at the entrance, through the intercom's Assist satellite.

        The satellite's pipeline provides the voice: its text-to-speech
        engine, language and voice are the ones used.
        """
        if not text and not media:
            raise ViperError("nothing to say: give a text or a sound")
        self.speakable_ring()  # fail before anything is rendered
        if self.satellite is None:
            raise ViperError("the intercom's Assist satellite is not set up")
        self._speak_asked = asyncio.get_running_loop().time()
        self._gain_once = volume  # for this one utterance
        try:
            await self.satellite.async_internal_announce(message=text or None, media_id=media or None, preannounce=False)
        except HomeAssistantError as err:
            raise ViperError(str(err)) from err
        finally:
            self._gain_once = None
        return dict(self.last_said)

    @staticmethod
    def now() -> datetime:
        """Return the time, for a transcript."""
        return datetime.now(UTC)

    def conversation_started(self) -> None:
        """Note that the satellite talks with a visitor."""
        self.conversation_active = True
        self._conversation_started = self.now()
        self._notify("event", {})

    def conversation_ended(self, turns: list[dict]) -> None:
        """Note that the conversation is over; keep its transcript if the owner asked for transcripts."""
        self.conversation_active = False
        self._notify("event", {})
        ring = next(iter(self._calls.values()), {})
        record = {
            "at": self._conversation_started.isoformat(),
            "seconds": round((self.now() - self._conversation_started).total_seconds(), 1),
            "ring_id": self.ring_id,
            "call_type": ring.get("type"),
            "kind": ring.get("kind"),
            "entrance": ring.get("origin"),
            "visitor": dict(self.visitor),
            "responder": self.responder_mode,
        }
        self._spawn(self._finish_conversation(record, list(turns)), "comelit_vip.transcript")

    async def _finish_conversation(self, record: dict, turns: list[dict]) -> None:
        """Write the transcript, if wanted, and report the conversation on the bus."""
        event = {"type": EVENT_TRANSCRIPT, **record, "turns": len(turns), "stored": False}
        if self.transcripts:
            text = "\n".join(f"{turn['at'][11:19]} {turn['who']}: {turn['text']}" for turn in turns)
            folder = Path(self.record_path) / TRANSCRIPT_DIRNAME
            try:
                paths = await self.hass.async_add_executor_job(
                    _write_transcript, folder, {**record, "turns": turns}, text, self.transcript_days
                )
            except OSError as err:
                _SATELLITE.error("could not write the transcript: %s", err)
            else:
                event.update({"stored": True, "json": paths[0], "text_file": paths[1], "transcript": text})
        self._fire(event)

    async def async_delete_transcripts(self) -> int:
        """Delete every stored transcript, the live ones too. Returns how many files went."""
        self.transcript.history.clear()
        self._save_history()
        self._notify("transcript", {})
        folder = Path(self.record_path) / TRANSCRIPT_DIRNAME
        return await self.hass.async_add_executor_job(_delete_tree, folder)

    def note_visitor(self, **facts: Any) -> None:
        """Take what an automation found out about who rings: a category, a note."""
        self.visitor.update({key: value for key, value in facts.items() if value not in (None, "")})
        self._notify("event", {})

    async def async_identify_speaker(self, pcm16k: bytes) -> None:
        """Compare a visitor's voice with the enrolled ones. The sound is not kept, whatever the answer."""
        if self.speaker_id is None:
            return
        from .speaker_id import pcm_to_wav

        try:
            match = await self.speaker_id.identify(pcm_to_wav(pcm16k))
        except ViperError as err:
            _SPEAKER.info("no speaker identification: %s", err)
            return
        self.visitor["speaker"] = match[0] if match else "unknown"
        self.visitor["speaker_confidence"] = round(match[1], 2) if match else None
        self._fire(
            {
                "type": EVENT_SPEAKER,
                "ring_id": self.ring_id,
                "speaker": self.visitor["speaker"],
                "confidence": self.visitor["speaker_confidence"],
            }
        )

    async def async_enroll_voice(self, name: str, *, file: str | None = None, record_seconds: float = 0) -> dict:
        """Enroll a consenting person's voice: from a sound file, or from the answered call that is up now."""
        if self.speaker_id is None:
            raise ViperError("no speaker identification service is set in the options")
        from .speaker_id import pcm_to_wav

        if file:
            if not await self.hass.async_add_executor_job(self.hass.config.is_allowed_path, file):
                raise ViperError(f"{file} is not in a media folder or in allowlist_external_dirs")
            code, pcm, stderr = await self._run_ffmpeg(
                ["-i", file, "-vn", "-ar", "16000", "-ac", "1", "-f", "s16le", "pipe:1"], timeout=30, capture=True
            )
            if code != 0 or not pcm:
                raise ViperError(f"could not read {file}: {stderr.decode(errors='replace').strip()[:200]}")
        else:
            from .assist_satellite import alaw_to_pcm16k

            call = self.last_call
            if call is None or not call.voice or self.audio_sink is not None or record_seconds <= 0:
                raise ViperError("give a file, or record_seconds during a call that Home Assistant answered")
            heard = bytearray()
            self.audio_sink = heard.extend
            try:
                await asyncio.sleep(min(record_seconds, 30))
            finally:
                self.audio_sink = None
            pcm = alaw_to_pcm16k(bytes(heard))
        if len(pcm) < 32000 * 2:
            raise ViperError("at least two seconds of speech are needed")
        await self.speaker_id.enroll(name, pcm_to_wav(pcm))
        _SPEAKER.info("enrolled a voice sample for %s (%.1f s)", name, len(pcm) / 32000)
        return {"name": name, "seconds": round(len(pcm) / 32000, 1)}

    async def async_delete_voices(self, name: str | None = None) -> None:
        """Delete one enrolled voice print, or all of them."""
        if self.speaker_id is None:
            raise ViperError("no speaker identification service is set in the options")
        await self.speaker_id.delete(name)

    async def async_ring_action(
        self, ring_id: str, action: str, *, reply: int | str | None = None, by_user: bool
    ) -> dict | None:
        """Do one thing for one ring, once. For the buttons of a notification.

        The id is the ring's, from its event. An id of an earlier ring does
        nothing, and neither does a second use of the same action: a stale
        or repeated tap on a notification opens no door.
        """
        if not ring_id or ring_id != self.ring_id or self._ring() is None:
            raise ViperError("that ring is over; nothing was done")
        key = (action, str(reply or ""))
        if key in self._ring_actions_used:
            raise ViperError("that was already done for this ring; nothing was done again")
        self._ring_actions_used.add(key)
        if action == "answer":
            await self.async_answer()
        elif action == "hangup":
            await self.async_hang_up()
        elif action == "open_door":
            if self.config is None or not self.config.doors:
                raise ViperError("the panel names no door")
            await self.async_open(self.config.doors[0], by_user=by_user)
        elif action == "quick_reply":
            return await self.async_quick_reply(reply or 1, by="a notification")
        else:
            raise ViperError(f"unknown action {action!r}")
        return None

    def _on_call_audio(self, alaw: bytes) -> None:
        self.transcript.feed(alaw)
        if self.audio_sink is not None:
            self.audio_sink(alaw)

    async def _voice_call(self, ring: CtpConnection) -> VideoCall:
        """Return the relay's call on this ring once its sound is open."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + VOICE_CALL_WAIT
        while loop.time() < deadline and not ring.ended.is_set():
            call = self.last_call
            if call is not None and call.inbound is ring and call.conn is not None:
                if call.voice:
                    return call
                # A preview, on a ring that was answered by a door press: open its sound.
                with contextlib.suppress(ViperError, OSError):
                    await call.open_voice()
            await asyncio.sleep(0.05)
        raise ViperError("the sound of the call did not open; nothing was said")

    async def async_quick_reply(self, reply: int | str, *, by: str = "a quick reply") -> dict:
        """Say one of the quick replies of the options: by its number from 1, or by its text."""
        if isinstance(reply, int) or str(reply).isdigit():
            index = int(reply) - 1
            if not 0 <= index < len(self.quick_replies):
                raise ViperError(f"there is no quick reply {reply}; there are {len(self.quick_replies)}")
            text = self.quick_replies[index]
        else:
            text = next((item for item in self.quick_replies if item.casefold() == str(reply).strip().casefold()), "")
            if not text:
                raise ViperError(f"{reply!r} is not one of the quick replies")
        sound = self._reply_cache.get(self._reply_key(text))
        if sound is None:
            return await self.async_speak(text, by=by)
        # A fixed text, rendered before: nothing to wait for.
        self._speak_cached = True
        try:
            return await self.async_say(sound, by=by, text=text)
        finally:
            self._speak_cached = False

    def _reply_key(self, text: str) -> tuple:
        """Return what a rendered quick reply depends on: the text, the volume, and the pipeline that gives the voice."""
        select = self.satellite.pipeline_entity_id if self.satellite is not None else None
        state = self.hass.states.get(select) if select else None
        return (text, round(self.talk_gain), state.state if state else None)

    async def async_prepare_replies(self, delay: float = PREPARE_REPLIES_DELAY) -> None:
        """Render the quick replies ahead, so that the first press of each is as fast as the later ones.

        Best effort: a pipeline without text-to-speech, or one that is not
        loaded yet, leaves them to be rendered at their first use.
        """
        await asyncio.sleep(delay)
        for text in list(self.quick_replies):
            key = self._reply_key(text)
            if key in self._reply_cache or self.satellite is None:
                continue
            try:
                self._reply_cache[key] = await self.satellite.async_render(text)
            except Exception as err:
                _SATELLITE.debug("quick replies not rendered ahead: %s", err)
                return
        _SATELLITE.debug("%d quick replies rendered ahead", len(self._reply_cache))

    async def async_hang_up(self) -> None:
        """Hang up the call Home Assistant answered, or a call of its own."""
        ring = self._ring()
        if ring is not None and ring.answered:
            await self.session.hang_up(ring)
            return
        if self._live is not None and self.relay is not None:
            self._live["reason"] = "hung up"
            await self.relay.end_session()
            return
        if ring is not None:
            raise ViperError("the ring has not been answered; an unanswered ring cannot be ended from here")
        raise ViperError("there is no call to hang up")

    def _check_self_activation(self) -> None:
        """Raise ViperError, in words, if a call of our own to the entrance may not be placed now."""
        if not self.live_view:
            raise ViperError(
                "calls to the entrance without a ring are switched off; turn on 'Live view without a ring' in the options"
            )
        if self.mode == MODE_BUILDING:
            raise ViperError("a monitor in Building mode cannot call the entrance by itself; that needs Kit mode")
        if self.session.calls_active:
            raise ViperError("a call is in progress; the entrance is not called while it lasts")
        left = math.ceil(self._cooldown_until - asyncio.get_running_loop().time())
        if left > 0:
            raise ViperError(
                self._words(
                    f"Anlage noch belegt, wieder möglich in {left} s",
                    f"the entrance is still busy with the last call; possible again in {left} s",
                )
            )
        refusal = self.relay.guard.refusal(asyncio.get_running_loop().time()) if self.relay is not None else None
        if refusal is not None:
            raise ViperError(refusal)

    def arm_live_view(self, target: str | None, by: str) -> str:
        """Allow one call to ``target``, started by ``by``, if a viewer opens the stream soon.

        This is the only way a call of our own starts. Opening the stream is
        not enough: dashboards, still pictures, preloading and the stream
        keep-alive all open it without anybody asking.
        """
        self._check_self_activation()
        if self.config is None:
            raise ViperError("the configuration has not been read yet")
        target = target or self.config.entrance
        if target is None or not self.config.is_entrance(target):
            raise ViperError(f"{target} is not an entrance panel in the configuration")
        self._armed_until = asyncio.get_running_loop().time() + LIVE_VIEW_ARM_WINDOW
        self._armed_target = target
        self._armed_by = by
        self._armed_sound = False  # only the Live view switch asks for sound
        return target

    @property
    def live_until(self) -> datetime | None:
        """Return when the call of our own that is up will be hung up, or None if there is none."""
        return self._live["until"] if self._live is not None else None

    async def async_live_view_on(self, by: str, target: str | None = None) -> None:
        """Call the entrance now and keep the call until the timeout, a ring, or ``async_live_view_off``.

        The call is up whether anybody watches or not, so it has a time limit
        that no viewer can stretch. A viewer that opens the stream meanwhile
        joins this call.
        """
        if self._live is not None:
            return
        await self._ensure_link()
        if self.relay is None:
            raise ViperError("the video relay is not running")
        target = self.arm_live_view(target, by)
        self._armed_sound = self.live_view_sound
        self.relay.holds += 1
        self._live_hold = True
        try:
            await self.relay.prepare(target)
        except Exception as err:
            if self._live_hold:
                self._live_hold = False
                self.relay.holds -= 1
            self._armed_until = 0.0
            raise err if isinstance(err, ViperError) else ViperError(str(err)) from err

    async def async_live_view_off(self) -> None:
        """Hang up the call of our own, if one is up."""
        if self._live is not None and self.relay is not None:
            self._live["reason"] = "switched off"
            await self.relay.end_session()

    def _video_request(self) -> dict:
        """Return what the options ask the panel for: picture size, frame rate, rate."""
        return {"hd": self.video_hd, "size": self.video_size, "fps": self.video_fps, "bitrate": self.video_bitrate}

    async def _start_call(self, target: str) -> VideoCall:
        """Give the relay a call towards one entrance.

        A ring from that entrance is joined: its picture before an answer,
        picture and sound after one. That costs the bus nothing. Without a
        ring a call of our own is placed, if an explicit action allowed one.
        """
        loop = asyncio.get_running_loop()
        async with self._ring_lock:
            ring = self._ring_for(target)
            if ring is not None:
                call = VideoCall(self.session, target, logger=_MEDIA, inbound=ring, **self._video_request())
                call.on_audio = self._on_call_audio
                self.last_call = call
                call.on_close = lambda: self._ring_view_closed(ring)
                await call.open()
                return call
        if loop.time() > self._armed_until or self._armed_target != target:
            raise RelayClosedError("no live view was started for this entrance; opening the stream does not start one")
        by, self._armed_until = self._armed_by, 0.0
        if self.session.calls_active:
            raise RelayClosedError("a call is in progress")
        call = VideoCall(self.session, target, logger=_MEDIA, sound=self._armed_sound, **self._video_request())
        call.on_audio = self._on_call_audio
        self.last_call = call
        call.on_close = self._live_ended
        # Never longer than the bus guard still allows in this minute.
        limit = max(1.0, min(self.live_view_seconds, self.relay.guard.remaining(loop.time()) if self.relay else 0.0))
        now = datetime.now(UTC)
        self._live = {
            "target": target,
            "by": by,
            "started": loop.time(),
            "at": now,
            "until": now + timedelta(seconds=limit),
            "reason": "",
        }
        self._notify("live", {})
        if self._armed_sound:
            self.transcript.begin(f"live-{now:%Y%m%d-%H%M%S}", "live_view")
        _MEDIA.info("calling the entrance %s, started by %s, for at most %.0f s", target, by, limit)
        try:
            await call.open()
        except BaseException:
            self._live_ended()
            raise
        self._live_timer = loop.call_later(max(limit - (loop.time() - self._live["started"]), 0.1), self._live_expired)
        return call

    @callback
    def _live_expired(self) -> None:
        """Hang up a call of our own that reached its time limit."""
        self._live_timer = None
        if self._live is None or self.relay is None:
            return
        self._live["reason"] = f"the limit of {self.live_view_seconds:.0f} s"
        self._spawn(self.relay.end_session(), "comelit_vip.live_limit")

    @callback
    def _live_ended(self) -> None:
        """Count a call of our own that is over, and say who started it."""
        live, self._live = self._live, None
        if self._live_timer is not None:
            self._live_timer.cancel()
            self._live_timer = None
        if self._live_hold and self.relay is not None:
            self._live_hold = False
            self.relay.holds -= 1
        if live is None:
            return
        call = self.last_call
        if call is not None and call.opened:
            self._teardown_until = asyncio.get_running_loop().time() + TEARDOWN_WINDOW
        self._start_cooldown()
        self._notify("live", {})
        if self.transcript.call_type == "live_view":
            self._spawn(self.transcript.finish(), "comelit_vip.transcript_end")
        seconds = round(asyncio.get_running_loop().time() - live["started"], 1)
        reason = live["reason"] or (call.end_reason if call is not None else "") or "the viewer left"
        self.live_sessions += 1
        self.live_seconds += seconds
        self.live_log.append(
            {
                "at": live["at"].isoformat(),
                "entrance": live["target"],
                "started_by": live["by"],
                "seconds": seconds,
                "ended_by": reason,
                "video_frames": call.frames if call is not None else 0,
                "video": call.video_report() if call is not None else {},
                "sound": bool(call is not None and call.voice),
                "audio_frames": call.audio_frames if call is not None else 0,
                "first_audio_ms": round((call.first_audio_at - live["started"]) * 1000)
                if call is not None and call.first_audio_at is not None
                else None,
                "first_video_ms": round((call.first_video_at - live["started"]) * 1000)
                if call is not None and call.first_video_at is not None
                else None,
                # How often the sound was asked for again before it came.
                "audio_nudges": call.audio_nudges if call is not None else 0,
                "talk_back_frames_sent": call.talk_sent if call is not None else 0,
            }
        )
        self.capture.note("call", **self.live_log[-1])
        _MEDIA.info("the call to %s started by %s ended after %.1f s: %s", live["target"], live["by"], seconds, reason)

    def live_report(self) -> dict:
        """Return what calls of our own have cost the bus, for the diagnostics."""
        return {
            "enabled": self.live_view,
            "max_seconds": self.live_view_seconds,
            "sessions": self.live_sessions,
            "seconds_total": round(self.live_seconds, 1),
            "grabs": self.grabs,
            "grab_seconds_total": round(self.grab_seconds, 1),
            "in_progress": self._live is not None,
            "recent": list(self.live_log),
        }

    def stream_url(self, host: str | None = None, target: str | None = None) -> str | None:
        """Return the relay URL for the first entrance or a named one."""
        if self.relay is None:
            return None
        if host is None and not self.expose_stream:
            return self.relay.url(DEFAULT_HOST, target)
        return self.relay.url(host or self.rtsp_host or self.local_ip or DEFAULT_HOST, target)

    async def _dial(self, target: str | None, by: str) -> tuple[str, str]:
        """Start the call for a capture; return the entrance and the relay URL.

        Raises ViperError, in words, for whatever stops the call: calls of
        our own switched off, no entrance, a call in progress, or the panel
        refusing.
        """
        if self.config is None:
            raise ViperError("the configuration has not been read yet")
        target = target or self.config.entrance
        if target is None:
            raise ViperError("the configuration names no entrance panel")
        busy = self.relay.serving if self.relay is not None else None
        if busy is not None and busy != target:
            raise ViperError(f"a call towards {busy} is up and the panel allows one")
        url = self.stream_url("127.0.0.1", target)
        if url is None:
            raise ViperError("the video relay is not running")
        if busy is None and self._ring_for(target) is None:
            self.arm_live_view(target, by)
        if self.relay is not None:
            try:
                await self.relay.prepare(target)
            except RelayClosedError as err:
                raise ViperError(str(err)) from err
        return target, url

    async def async_capture_snapshot(self, target: str | None = None, *, by: str = "the snapshot on ring option") -> None:
        """Take a still from an entrance camera and keep it. This places a call."""
        target, url = await self._dial(target, by)
        code, stdout, stderr = await self._run_ffmpeg(
            ("-rtsp_transport", "tcp", "-i", url, "-an", "-frames:v", "1", "-q:v", "3", "-f", "image2", "-"),
            timeout=SNAPSHOT_TIMEOUT,
            capture=True,
        )
        if code != 0 or not stdout:
            _MEDIA.error("could not take a snapshot: %s", stderr.decode(errors="replace").strip())
            raise ViperError("ffmpeg could not read a frame from the relay; see the log")
        self.snapshots[target] = stdout
        self.snapshots_at[target] = datetime.now(UTC)
        self._notify("snapshot", {"entrance": target, "bytes": len(stdout)})

    async def async_record_clip(self, seconds: int | None = None, *, target: str | None = None) -> str | None:
        """Record a clip from the relay and return its path. This places a call."""
        try:
            target, url = await self._dial(target, "the record on ring option")
        except ViperError as err:
            _MEDIA.error("could not record a clip: %s", err)
            return None
        duration = seconds or self.record_seconds
        directory = Path(self.record_path)
        # is_allowed_path does blocking I/O.
        if not await self.hass.async_add_executor_job(self.hass.config.is_allowed_path, str(directory)):
            _MEDIA.error(
                "refusing to write clips to %s: add it to allowlist_external_dirs or use a media directory", directory
            )
            return None
        self._clip_number = (self._clip_number + 1) % 10000
        stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        target = directory / f"ring_{stamp}_{self._clip_number:04d}.mp4"
        try:
            await self.hass.async_add_executor_job(lambda: directory.mkdir(parents=True, exist_ok=True))
        except OSError as err:
            _MEDIA.error("cannot create %s: %s", directory, err)
            return None
        code, _stdout, stderr = await self._run_ffmpeg(
            # The sound of an answered call is G.711, which MP4 does not take.
            ("-rtsp_transport", "tcp", "-i", url, "-t", str(duration), "-c:v", "copy", "-c:a", "aac", "-y", str(target)),
            timeout=duration + RECORD_GRACE,
            capture=False,
        )
        if code != 0:
            _MEDIA.error("recording failed: %s", stderr.decode(errors="replace").strip())
            return None
        _MEDIA.info("saved ring clip %s", target)
        self._notify("recording", {"path": str(target)})
        return str(target)

    async def async_grab_video(
        self,
        *,
        duration: float = 10,
        filename: str | None = None,
        snapshot: bool = False,
        by: str = "the grab_video action",
        target: str | None = None,
    ) -> dict:
        """Call the entrance, record a clip, hang up, and return where the clip is.

        Kit mode only, never during a call, at most one per ``GRAB_INTERVAL``,
        and never longer than the limit for calls of our own. Nothing is
        queued: what cannot be done now raises ViperError.
        """
        loop = asyncio.get_running_loop()
        self._check_self_activation()
        if self._last_grab is not None and loop.time() - self._last_grab < GRAB_INTERVAL:
            wait = GRAB_INTERVAL - (loop.time() - self._last_grab)
            raise ViperError(f"a video was grabbed a moment ago; the next one is allowed in {wait:.0f} s")
        duration = float(max(1.0, min(float(duration), GRAB_MAX_SECONDS, self.live_view_seconds)))
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        video = Path(filename) if filename else Path(self.record_path) / f"grab-{stamp}.mp4"
        if video.suffix.lower() != ".mp4":
            raise ViperError("the file name has to end in .mp4")
        if not await self.hass.async_add_executor_job(self.hass.config.is_allowed_path, str(video)):
            raise ViperError(f"{video} is not in a media folder or in allowlist_external_dirs")
        picture = video.with_suffix(".jpg") if snapshot else None
        try:
            await self.hass.async_add_executor_job(lambda: video.parent.mkdir(parents=True, exist_ok=True))
        except OSError as err:
            raise ViperError(f"cannot create {video.parent}: {err}") from err
        self._last_grab = loop.time()
        target, url = await self._dial(target, by)
        call = self.last_call
        args = ["-rtsp_transport", "tcp", "-i", url, "-t", str(duration), "-c:v", "copy", "-c:a", "aac"]
        # Fragmented, so a clip cut short still plays.
        args += ["-movflags", "+frag_keyframe+empty_moov+default_base_moof", "-y", str(video)]
        if picture is not None:
            args += ["-map", "0:v", "-frames:v", "1", "-q:v", "3", "-update", "1", "-y", str(picture)]
        started = loop.time()
        try:
            code, _stdout, stderr = await self._run_ffmpeg(args, timeout=duration + RECORD_GRACE, capture=False)
        finally:
            # The clip is done: hang up now rather than when the idle time is over.
            if self.relay is not None and self._live is not None:
                await self.relay.end_session()
        seconds = round(loop.time() - started, 1)
        self.grabs += 1
        self.grab_seconds += seconds
        # Whatever ended the call before we did: a call coming in, the time limit, the panel.
        ended_by = self.live_log[-1]["ended_by"] if self.live_log else ""
        aborted = "" if ended_by == "the viewer left" else ended_by
        if code != 0 and not aborted:
            _MEDIA.debug("ffmpeg ended with %s: %s", code, stderr.decode(errors="replace").strip())
        size = await self.hass.async_add_executor_job(lambda: video.stat().st_size if video.exists() else 0)
        if size == 0:
            reason = aborted or stderr.decode(errors="replace").strip() or "no video arrived"
            raise ViperError(f"no video was recorded: {reason}")
        result: dict = {
            "video": str(video),
            "snapshot": None,
            "duration": seconds,
            "frames": call.pictures if call is not None else 0,
            "entrance": target,
            "started_by": by,
        }
        if aborted:
            result["cut_short_by"] = aborted
        if picture is not None:
            still = await self.hass.async_add_executor_job(lambda: picture.read_bytes() if picture.exists() else b"")
            if still:
                result["snapshot"] = str(picture)
                self.snapshots[target] = still
                self.snapshots_at[target] = datetime.now(UTC)
                self._notify("snapshot", {"entrance": target, "bytes": len(still)})
        data = {"type": EVENT_VIDEO_GRABBED, "timestamp": datetime.now(UTC).isoformat(), **result}
        self._notify("event", data)
        self.hass.bus.async_fire(BUS_EVENT, {"entry_id": self.entry_id, **data})
        return result

    # ------------------------------------------------------------------ ffmpeg
    async def _run_ffmpeg(
        self, args: Sequence[str], *, timeout: float, capture: bool, stdin: bytes | None = None
    ) -> tuple[int, bytes, bytes]:
        """Run ffmpeg with a timeout, and make sure it is dead before returning."""
        binary = self._ffmpeg_binary()
        try:
            process = await asyncio.create_subprocess_exec(
                binary,
                "-loglevel",
                "error",
                *args,
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE if capture else asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
        except (OSError, FileNotFoundError) as err:
            _MEDIA.error("cannot run %s: %s", binary, err)
            return 1, b"", str(err).encode()
        self._processes.add(process)
        try:
            async with asyncio.timeout(timeout):
                stdout, stderr = await process.communicate(stdin)
        except TimeoutError:
            _MEDIA.error("%s took longer than %.0fs; stopping it", binary, timeout)
            await _end(process)
            return 1, b"", b"timed out"
        except asyncio.CancelledError:
            await _end(process)
            raise
        finally:
            self._processes.discard(process)
        return process.returncode or 0, stdout or b"", stderr or b""

    def _ffmpeg_binary(self) -> str:
        """Return the ffmpeg binary: the ffmpeg integration's if it is set up, else the one on PATH."""
        try:
            from homeassistant.components.ffmpeg import get_ffmpeg_manager

            return get_ffmpeg_manager(self.hass).binary
        except ImportError, KeyError, ValueError:
            _MEDIA.debug("the ffmpeg integration is not set up; falling back to ffmpeg on the path")
            return "ffmpeg"

    async def _stop_processes(self) -> None:
        """Stop every ffmpeg this entry started."""
        processes, self._processes = list(self._processes), set()
        for process in processes:
            await _end(process)

    # ------------------------------------------------------------------ helpers
    @property
    def device_info(self) -> dict:
        """Return the device registry entry shared by every entity."""
        info = {
            "identifiers": {(DOMAIN, self.unique_id)},
            "manufacturer": MANUFACTURER,
            "name": "Comelit intercom",
            "configuration_url": f"http://{self.host}:{self.web_port}/",
        }
        if self.device is not None:
            info["model"] = self.device.model
            info["sw_version"] = self.device.firmware
            info["serial_number"] = self.device.vip_address
        return info


async def _end(process: asyncio.subprocess.Process) -> None:
    """Terminate a process, kill it if it does not exit, and reap it."""
    if process.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError, OSError):
        process.terminate()
    try:
        async with asyncio.timeout(TERMINATE_GRACE):
            await process.wait()
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError, OSError):
            process.kill()
        with contextlib.suppress(Exception):
            await process.wait()


def _prepare_folder(directory: Path) -> None:
    """Create the folder for the files of a ring and delete the oldest of them."""
    directory.mkdir(parents=True, exist_ok=True)
    files = sorted(directory.glob("ring-*.*"), key=lambda path: path.name)
    for old in files[: max(len(files) - RING_FILES_KEPT, 0)]:
        with contextlib.suppress(OSError):
            old.unlink()


def _read_jpeg(path: Path) -> bytes:
    """Return a JPEG file's bytes once it is complete, else nothing."""
    try:
        data = path.read_bytes()
    except OSError:
        return b""
    return data if data[:2] == b"\xff\xd8" and data.rstrip(b"\x00")[-2:] == b"\xff\xd9" else b""


def _size(path: Path) -> int:
    """Return a file's size, 0 if it is not there."""
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _write_transcript(folder: Path, record: dict, text: str, keep_days: int) -> tuple[str, str]:
    """Write one transcript as JSON and as text, and delete the days that are older than ``keep_days``."""
    import json
    from datetime import timedelta

    day = folder / record["at"][:10]
    day.mkdir(parents=True, exist_ok=True)
    stem = day / record["at"][11:19].replace(":", "")
    stem.with_suffix(".json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    stem.with_suffix(".txt").write_text(text + "\n", encoding="utf-8")
    oldest = (datetime.now(UTC) - timedelta(days=keep_days)).date().isoformat()
    for old in folder.iterdir():
        if old.is_dir() and old.name < oldest:
            _delete_tree(old)
    return str(stem.with_suffix(".json")), str(stem.with_suffix(".txt"))


def _delete_tree(folder: Path) -> int:
    """Delete a folder of transcripts. Returns how many files went."""
    import shutil

    count = sum(1 for path in folder.rglob("*") if path.is_file()) if folder.exists() else 0
    shutil.rmtree(folder, ignore_errors=True)
    return count
