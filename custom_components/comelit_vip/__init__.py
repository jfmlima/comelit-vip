"""The Comelit ViP intercom integration."""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady, HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import debug
from .capture import DEFAULT_BUNDLE_HOURS, DEFAULT_MAX_MB
from .const import (
    CONF_CALL_BUDGET,
    CONF_CALL_COOLDOWN,
    CONF_CAPTURE_BUNDLE_HOURS,
    CONF_CAPTURE_DAYS,
    CONF_CAPTURE_MAX_MB,
    CONF_CONVERSATION_SECONDS,
    CONF_DOOR_HOLD,
    CONF_DOOR_HOLD_INTERVAL,
    CONF_EXPOSE_STREAM,
    CONF_KEEPALIVE_INTERVAL,
    CONF_LIVE_TRANSCRIPT,
    CONF_LIVE_VIEW,
    CONF_LIVE_VIEW_SECONDS,
    CONF_LIVE_VIEW_SOUND,
    CONF_LOG_LEVEL,
    CONF_LOG_SUBSYSTEMS,
    CONF_MONITOR_MODE,
    CONF_PANEL_CACHE,
    CONF_PREVIEW_CLIP_SECONDS,
    CONF_PREVIEW_ON_RING,
    CONF_PROBE_INTERVAL,
    CONF_QUICK_REPLIES,
    CONF_RECONNECT_MAX,
    CONF_RECORD_ON_RING,
    CONF_RECORD_PATH,
    CONF_RECORD_SECONDS,
    CONF_RTSP_HOST,
    CONF_RTSP_PORT,
    CONF_SNAPSHOT_ON_RING,
    CONF_SPEAK_AUTO_ANSWER,
    CONF_SPEAKER_ID_URL,
    CONF_TALK_GAIN,
    CONF_TOKEN,
    CONF_TRACE_FILE,
    CONF_TRACE_MINUTES,
    CONF_TRANSCRIPT_CLOUD_OK,
    CONF_TRANSCRIPT_DAYS,
    CONF_TRANSCRIPT_INTERIM,
    CONF_TRANSCRIPT_STT,
    CONF_TRANSCRIPT_VAD_MS,
    CONF_TRANSCRIPTS,
    CONF_VIDEO_BITRATE,
    CONF_VIDEO_FPS,
    CONF_VIDEO_HD,
    CONF_VIDEO_SIZE,
    CONF_WEB_PORT,
    DEFAULT_CALL_BUDGET,
    DEFAULT_CALL_COOLDOWN,
    DEFAULT_CONVERSATION_SECONDS,
    DEFAULT_DOOR_HOLD_INTERVAL,
    DEFAULT_LIVE_VIEW_SECONDS,
    DEFAULT_PORT,
    DEFAULT_PREVIEW_CLIP_SECONDS,
    DEFAULT_QUICK_REPLIES,
    DEFAULT_RECORD_SECONDS,
    DEFAULT_RTSP_PORT,
    DEFAULT_TALK_GAIN,
    DEFAULT_TRACE_MINUTES,
    DEFAULT_TRANSCRIPT_DAYS,
    DEFAULT_TRANSCRIPT_VAD_MS,
    DEFAULT_VIDEO_FPS,
    DEFAULT_WEB_PORT,
    DOMAIN,
    GRAB_MAX_SECONDS,
    GRAB_SECONDS,
    MAX_DOOR_HOLD,
    MAX_QUICK_REPLIES,
    MAX_TALK_GAIN,
    MODE_AUTO,
    NO_QUICK_REPLIES,
    PROBE_INTERVAL,
    SERVICE_ANSWER,
    SERVICE_CLEAR_HISTORY,
    SERVICE_DELETE_TRANSCRIPTS,
    SERVICE_DELETE_VOICES,
    SERVICE_ENROLL_VOICE,
    SERVICE_GRAB_VIDEO,
    SERVICE_HANGUP,
    SERVICE_NOTE_VISITOR,
    SERVICE_QUICK_REPLY,
    SERVICE_RING_ACTION,
    SERVICE_SPEAK,
    VIDEO_SIZES,
)
from .hub import ComelitVipHub, default_record_path
from .speaker_id import HttpSpeakerId
from .viper.session import ViperAuthError, ViperError

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.ASSIST_SATELLITE,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.EVENT,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]

_MAC_RE = re.compile(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", re.IGNORECASE)

type ComelitVipEntry = ConfigEntry[ComelitVipHub]


async def async_setup_entry(hass: HomeAssistant, entry: ComelitVipEntry) -> bool:
    """Set up one intercom."""
    hub = ComelitVipHub(
        hass,
        entry.entry_id,
        unique_id=_panel_id(entry),
        host=entry.data[CONF_HOST],
        token=entry.data[CONF_TOKEN],
        port=entry.data.get(CONF_PORT, DEFAULT_PORT),
        rtsp_port=entry.options.get(CONF_RTSP_PORT, DEFAULT_RTSP_PORT),
        rtsp_host=entry.options.get(CONF_RTSP_HOST) or None,
        expose_stream=entry.options.get(CONF_EXPOSE_STREAM, False),
        web_port=entry.data.get(CONF_WEB_PORT, DEFAULT_WEB_PORT),
    )
    _apply_options(hub, entry)
    try:
        await hub.async_setup(entry.data.get(CONF_PANEL_CACHE))
    except ViperAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except (ViperError, OSError) as err:
        await hub.async_shutdown()
        raise ConfigEntryNotReady(f"cannot reach the intercom at {entry.data[CONF_HOST]}: {err}") from err

    entry.runtime_data = hub
    _register_services(hass)
    _rekey_first_entrance(hass, hub)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(async_update_options))
    return True


def _panel_id(entry: ConfigEntry) -> str | None:
    """Return the panel's MAC if that is what the entry is keyed by; None otherwise."""
    return entry.unique_id if entry.unique_id and _MAC_RE.fullmatch(entry.unique_id) else None


@callback
def _rekey_first_entrance(hass: HomeAssistant, hub: ComelitVipHub) -> None:
    """Move the first entrance's entities from position-keyed to address-keyed unique ids."""
    if hub.config is None or hub.config.entrance is None:
        return
    registry = er.async_get(hass)
    for domain, key in (("camera", "camera"), ("button", "snapshot")):
        entity_id = registry.async_get_entity_id(domain, DOMAIN, f"{hub.unique_id}_{key}")
        new_unique_id = f"{hub.unique_id}_{key}_{hub.config.entrance}"
        if entity_id is not None and registry.async_get_entity_id(domain, DOMAIN, new_unique_id) is None:
            registry.async_update_entity(entity_id, new_unique_id=new_unique_id)


async def async_migrate_entry(hass: HomeAssistant, entry: ComelitVipEntry) -> bool:
    """Rekey entities and the device from the entry id to the panel MAC (version 1 to 2)."""
    if entry.version >= 2:
        return True
    panel = _panel_id(entry)
    if panel is not None and panel != entry.entry_id:
        old = f"{entry.entry_id}_"

        @callback
        def _rekey(item: er.RegistryEntry) -> dict[str, str] | None:
            if not item.unique_id.startswith(old):
                return None
            return {"new_unique_id": f"{panel}_{item.unique_id[len(old) :]}"}

        await er.async_migrate_entries(hass, entry.entry_id, _rekey)
        devices = dr.async_get(hass)
        for device in dr.async_entries_for_config_entry(devices, entry.entry_id):
            if (DOMAIN, entry.entry_id) in device.identifiers:
                devices.async_update_device(device.id, new_identifiers={(DOMAIN, panel)})
    hass.config_entries.async_update_entry(entry, version=2)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ComelitVipEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_shutdown()
    return unloaded


async def async_update_options(hass: HomeAssistant, entry: ComelitVipEntry) -> None:
    """Apply changed options, reloading if the RTSP listener has to move."""
    hub = entry.runtime_data
    moved = entry.options.get(CONF_RTSP_PORT, DEFAULT_RTSP_PORT) != hub.rtsp_port
    exposed = entry.options.get(CONF_EXPOSE_STREAM, False) != hub.expose_stream
    # The quick replies are buttons: a changed list needs them made again.
    replies = quick_replies(entry) != hub.quick_replies
    if moved or exposed or replies:
        await hass.config_entries.async_reload(entry.entry_id)
        return
    _apply_options(hub, entry)
    await hub.async_sync_capture()


def quick_replies(entry: ComelitVipEntry) -> list[str]:
    """Return the quick replies of the options: one per line, empty lines dropped."""
    raw = entry.options.get(CONF_QUICK_REPLIES)
    if raw is None:
        return list(DEFAULT_QUICK_REPLIES)
    lines = raw if isinstance(raw, (list, tuple)) else str(raw).splitlines()
    return [str(line).strip() for line in lines if str(line).strip() not in ("", NO_QUICK_REPLIES)][:MAX_QUICK_REPLIES]


def _apply_options(hub: ComelitVipHub, entry: ComelitVipEntry) -> None:
    """Copy the options onto the hub."""
    hub.record_on_ring = entry.options.get(CONF_RECORD_ON_RING, False)
    hub.snapshot_on_ring = entry.options.get(CONF_SNAPSHOT_ON_RING, False)
    hub.record_seconds = entry.options.get(CONF_RECORD_SECONDS, DEFAULT_RECORD_SECONDS)
    hub.record_path = entry.options.get(CONF_RECORD_PATH) or default_record_path(hub.hass)
    hub.rtsp_host = entry.options.get(CONF_RTSP_HOST) or None
    hub.mode_option = entry.options.get(CONF_MONITOR_MODE, MODE_AUTO)
    keepalive = entry.options.get(CONF_KEEPALIVE_INTERVAL)
    hub.keepalive_option = float(keepalive) if keepalive else None
    reconnect = entry.options.get(CONF_RECONNECT_MAX)
    hub.reconnect_option = float(reconnect) if reconnect else None
    hub.probe_interval = float(entry.options.get(CONF_PROBE_INTERVAL, PROBE_INTERVAL))
    hub.quick_replies = quick_replies(entry)
    hub.call_cooldown = float(entry.options.get(CONF_CALL_COOLDOWN, DEFAULT_CALL_COOLDOWN))
    hub.capture_days = int(entry.options.get(CONF_CAPTURE_DAYS, 0))
    hub.capture.max_bytes = int(entry.options.get(CONF_CAPTURE_MAX_MB, DEFAULT_MAX_MB)) * 1024**2
    hub.capture_bundle_hours = int(entry.options.get(CONF_CAPTURE_BUNDLE_HOURS, DEFAULT_BUNDLE_HOURS))
    hub.capture.with_text = entry.options.get(CONF_LIVE_TRANSCRIPT, False)
    debug.set_levels(entry.options.get(CONF_LOG_LEVEL, debug.DEFAULT_LEVEL), entry.options.get(CONF_LOG_SUBSYSTEMS, ()))
    hub.trace_minutes = int(entry.options.get(CONF_TRACE_MINUTES, DEFAULT_TRACE_MINUTES))
    hub.trace_to_file = entry.options.get(CONF_TRACE_FILE, False)
    hub.transcripts = entry.options.get(CONF_TRANSCRIPTS, False)
    hub.transcript_days = int(entry.options.get(CONF_TRANSCRIPT_DAYS, DEFAULT_TRANSCRIPT_DAYS))
    live = hub.transcript
    live.enabled = entry.options.get(CONF_LIVE_TRANSCRIPT, False)
    live.engine_id = entry.options.get(CONF_TRANSCRIPT_STT) or None
    live.cloud_ok = entry.options.get(CONF_TRANSCRIPT_CLOUD_OK, False)
    live.interim = entry.options.get(CONF_TRANSCRIPT_INTERIM, True)
    live.vad_ms = int(entry.options.get(CONF_TRANSCRIPT_VAD_MS, DEFAULT_TRANSCRIPT_VAD_MS))
    live.keep_days = hub.transcript_days
    url = (entry.options.get(CONF_SPEAKER_ID_URL) or "").strip()
    try:
        hub.speaker_id = HttpSpeakerId(async_get_clientsession(hub.hass), url) if url else None
    except ViperError as err:
        _LOGGER.error("speaker identification stays off: %s", err)
        hub.speaker_id = None
    hub.conversation_max_seconds = float(entry.options.get(CONF_CONVERSATION_SECONDS, DEFAULT_CONVERSATION_SECONDS))
    hub.speak_auto_answer = entry.options.get(CONF_SPEAK_AUTO_ANSWER, True)
    default_gain = min(int(entry.options.get(CONF_TALK_GAIN, DEFAULT_TALK_GAIN)), MAX_TALK_GAIN)
    if default_gain != hub.talk_gain_default:
        # The option is the default; the number entity sets the volume from then on.
        hub.talk_gain_default = hub.talk_gain = default_gain
    hub.preview_on_ring = entry.options.get(CONF_PREVIEW_ON_RING, True)
    hub.prearm_ring = hub.preview_on_ring
    hub.preview_clip_seconds = float(entry.options.get(CONF_PREVIEW_CLIP_SECONDS, DEFAULT_PREVIEW_CLIP_SECONDS))
    hub.video_hd = entry.options.get(CONF_VIDEO_HD, False)
    size = entry.options.get(CONF_VIDEO_SIZE)
    hub.video_size = tuple(int(part) for part in size.split("x")) if size in VIDEO_SIZES else None
    hub.video_fps = int(entry.options.get(CONF_VIDEO_FPS, DEFAULT_VIDEO_FPS))
    rate = str(entry.options.get(CONF_VIDEO_BITRATE, "auto"))
    hub.video_bitrate = int(rate) if rate.isdigit() else None
    hold = float(min(entry.options.get(CONF_DOOR_HOLD, 0), MAX_DOOR_HOLD))
    if hold != hub.door_hold_default:
        # The option is the default; the number entity sets it from then on.
        hub.door_hold_default = hub.door_hold_seconds = hold
    hub.door_hold_interval = float(entry.options.get(CONF_DOOR_HOLD_INTERVAL, DEFAULT_DOOR_HOLD_INTERVAL))
    hub.live_view_sound = entry.options.get(CONF_LIVE_VIEW_SOUND, True)
    hub.live_view = entry.options.get(CONF_LIVE_VIEW, False)
    default_timeout = float(entry.options.get(CONF_LIVE_VIEW_SECONDS, DEFAULT_LIVE_VIEW_SECONDS))
    if default_timeout != hub.live_view_default:
        # The option is the default; the number entity sets the timeout per use.
        hub.live_view_default = hub.live_view_seconds = default_timeout
    hub.call_budget = float(entry.options.get(CONF_CALL_BUDGET, DEFAULT_CALL_BUDGET))
    hub.async_options_changed()


TARGET_SCHEMA = vol.Schema({vol.Optional("entry_id"): cv.string, vol.Optional("device_id"): cv.string})

GRAB_VIDEO_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): cv.string,
        vol.Optional("device_id"): cv.string,
        vol.Optional("duration", default=GRAB_SECONDS): vol.All(vol.Coerce(float), vol.Range(min=1, max=GRAB_MAX_SECONDS)),
        vol.Optional("filename"): cv.string,
        vol.Optional("snapshot", default=False): cv.boolean,
    }
)


@callback
def _register_services(hass: HomeAssistant) -> None:
    """Register the actions of the integration, once."""
    if hass.services.has_service(DOMAIN, SERVICE_GRAB_VIDEO):
        return

    async def _grab_video(call: ServiceCall) -> ServiceResponse:
        from .entity import async_initiator

        hub = _hub_for(hass, call)
        try:
            return await hub.async_grab_video(
                duration=call.data["duration"],
                filename=call.data.get("filename"),
                snapshot=call.data["snapshot"],
                by=await async_initiator(hass, call.context, "the grab_video action"),
            )
        except ViperError as err:
            raise HomeAssistantError(f"no video was grabbed: {err}") from err

    hass.services.async_register(
        DOMAIN, SERVICE_GRAB_VIDEO, _grab_video, schema=GRAB_VIDEO_SCHEMA, supports_response=SupportsResponse.OPTIONAL
    )

    def _action(
        name: str, schema: vol.Schema, run: Callable[[ComelitVipHub, ServiceCall, str], Awaitable[dict | None]]
    ) -> None:
        async def _handle(call: ServiceCall) -> ServiceResponse:
            from .entity import async_initiator

            hub = _hub_for(hass, call)
            try:
                return await run(hub, call, await async_initiator(hass, call.context, f"the {name} action"))
            except ViperError as err:
                raise HomeAssistantError(f"{name}: {err}") from err

        hass.services.async_register(DOMAIN, name, _handle, schema=schema, supports_response=SupportsResponse.OPTIONAL)

    async def _answer(hub: ComelitVipHub, call: ServiceCall, by: str) -> None:
        await hub.async_answer()

    async def _hangup(hub: ComelitVipHub, call: ServiceCall, by: str) -> None:
        await hub.async_hang_up()

    async def _speak(hub: ComelitVipHub, call: ServiceCall, by: str) -> dict:
        return await hub.async_speak(
            call.data.get("text"), media=call.data.get("media"), volume=call.data.get("volume"), by=by
        )

    async def _clear_history(hub: ComelitVipHub, call: ServiceCall, by: str) -> None:
        await hub.async_clear_history()

    async def _quick_reply(hub: ComelitVipHub, call: ServiceCall, by: str) -> dict:
        return await hub.async_quick_reply(call.data["reply"], by=by)

    async def _ring_action(hub: ComelitVipHub, call: ServiceCall, by: str) -> dict | None:
        return await hub.async_ring_action(
            call.data["ring_id"], call.data["action"], reply=call.data.get("reply"), by_user=bool(call.context.user_id)
        )

    async def _note_visitor(hub: ComelitVipHub, call: ServiceCall, by: str) -> None:
        hub.note_visitor(category=call.data.get("category"), note=call.data.get("note"))

    async def _enroll(hub: ComelitVipHub, call: ServiceCall, by: str) -> dict:
        return await hub.async_enroll_voice(
            call.data["name"], file=call.data.get("file"), record_seconds=call.data.get("record_seconds", 0)
        )

    async def _delete_voices(hub: ComelitVipHub, call: ServiceCall, by: str) -> None:
        await hub.async_delete_voices(call.data.get("name"))

    async def _delete_transcripts(hub: ComelitVipHub, call: ServiceCall, by: str) -> dict:
        return {"deleted": await hub.async_delete_transcripts()}

    _action(
        SERVICE_RING_ACTION,
        TARGET_SCHEMA.extend(
            {
                vol.Required("ring_id"): cv.string,
                vol.Required("action"): vol.In(["answer", "hangup", "open_door", "quick_reply"]),
                vol.Optional("reply"): vol.Any(cv.positive_int, cv.string),
            }
        ),
        _ring_action,
    )
    _action(
        SERVICE_NOTE_VISITOR,
        TARGET_SCHEMA.extend({vol.Optional("category"): cv.string, vol.Optional("note"): cv.string}),
        _note_visitor,
    )
    _action(
        SERVICE_ENROLL_VOICE,
        TARGET_SCHEMA.extend(
            {
                vol.Required("name"): cv.string,
                vol.Exclusive("file", "source"): cv.string,
                vol.Exclusive("record_seconds", "source"): vol.All(vol.Coerce(float), vol.Range(min=2, max=30)),
            }
        ),
        _enroll,
    )
    _action(SERVICE_DELETE_VOICES, TARGET_SCHEMA.extend({vol.Optional("name"): cv.string}), _delete_voices)
    _action(SERVICE_DELETE_TRANSCRIPTS, TARGET_SCHEMA, _delete_transcripts)
    _action(SERVICE_CLEAR_HISTORY, TARGET_SCHEMA, _clear_history)
    _action(SERVICE_ANSWER, TARGET_SCHEMA, _answer)
    _action(SERVICE_HANGUP, TARGET_SCHEMA, _hangup)
    _action(
        SERVICE_SPEAK,
        TARGET_SCHEMA.extend(
            {
                vol.Exclusive("text", "what"): cv.string,
                vol.Exclusive("media", "what"): cv.string,
                vol.Optional("volume"): vol.All(vol.Coerce(float), vol.Range(min=0, max=MAX_TALK_GAIN)),
            }
        ),
        _speak,
    )
    _action(
        SERVICE_QUICK_REPLY, TARGET_SCHEMA.extend({vol.Required("reply"): vol.Any(cv.positive_int, cv.string)}), _quick_reply
    )


def _hub_for(hass: HomeAssistant, call: ServiceCall) -> ComelitVipHub:
    """Return the intercom an action is meant for: by entry, by device, or the only one."""
    entry_id = call.data.get("entry_id")
    if entry_id is None and (device_id := call.data.get("device_id")) is not None:
        device = dr.async_get(hass).async_get(device_id)
        entry_id = next(iter(device.config_entries), None) if device is not None else None
    loaded = [entry for entry in hass.config_entries.async_loaded_entries(DOMAIN) if hasattr(entry, "runtime_data")]
    if entry_id is None and len(loaded) == 1:
        return loaded[0].runtime_data
    for entry in loaded:
        if entry.entry_id == entry_id:
            return entry.runtime_data
    raise ServiceValidationError("name the intercom with entry_id or device_id")
