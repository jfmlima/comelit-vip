"""The Responder mode switch: lets the Assist satellite answer a ring to talk with the visitor."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import ComelitVipEntry
from .entity import ComelitVipEntity, async_initiator
from .hub import ComelitVipHub
from .viper.session import ViperError


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ComelitVipEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the switch, if there is a satellite it could matter for."""
    hub = entry.runtime_data
    entities: list[SwitchEntity] = [ComelitVipTraceSwitch(hub), ComelitVipCaptureSwitch(hub)]
    if hub.relay is not None:
        entities += [ComelitVipResponderSwitch(hub), ComelitVipLiveViewSwitch(hub)]
    async_add_entities(entities)


class ComelitVipResponderSwitch(ComelitVipEntity, SwitchEntity, RestoreEntity):
    """Off: a conversation of the satellite needs a ring somebody answered. On: it may answer the ring itself.

    It never opens anything, on or off.
    """

    _attr_translation_key = "responder_mode"

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "responder_mode")

    async def async_added_to_hass(self) -> None:
        """Take the state from before the restart."""
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        self.hub.responder_mode = last is not None and last.state == "on"

    @property
    def available(self) -> bool:
        """Return True: the mode is set ahead of time, whatever the link does."""
        return True

    @property
    def is_on(self) -> bool:
        """Return whether the satellite may answer."""
        return self.hub.responder_mode

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return whether a conversation is under way, and what is known about the visitor."""
        return {"conversation_active": self.hub.conversation_active, "visitor": dict(self.hub.visitor)}

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Let the satellite answer rings for a conversation."""
        self.hub.responder_mode = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Stop that."""
        self.hub.responder_mode = False
        self.async_write_ha_state()

    def _handle_hub_event(self, kind: str, data: dict) -> None:
        if kind in ("event", "connection"):
            self.async_write_ha_state()


class ComelitVipTraceSwitch(ComelitVipEntity, SwitchEntity):
    """Records every protocol frame into memory, for a debug bundle. Switches itself off after a while."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "protocol_trace"

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "protocol_trace")

    @property
    def available(self) -> bool:
        """Return True: a trace is wanted most when the link is down."""
        return True

    @property
    def is_on(self) -> bool:
        """Return whether frames are being recorded."""
        return self.hub.trace_until is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return when it switches itself off and how much it holds."""
        until = self.hub.trace_until
        return {"until": until.isoformat() if until else None, "frames": len(self.hub.trace.lines)}

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Start recording."""
        await self.hub.async_set_trace(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Stop recording."""
        await self.hub.async_set_trace(False)

    def _handle_hub_event(self, kind: str, data: dict) -> None:
        if kind == "trace":
            self.async_write_ha_state()


class ComelitVipCaptureSwitch(ComelitVipEntity, SwitchEntity):
    """The long debug capture: everything the integration sees and does, to disk, for days.

    On starts it for the days of the option, or one day if that is none. It
    switches itself off when that time is up, and goes on after a restart.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "debug_capture"

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "debug_capture_switch")

    @property
    def available(self) -> bool:
        """Return True: a capture is wanted most when the link is down."""
        return True

    @property
    def is_on(self) -> bool:
        """Return whether the capture runs."""
        return self.hub.capture.active

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return until when it runs, and why it is paused if it is."""
        report = self.hub.capture.report()
        return {key: report[key] for key in ("state", "until", "paused_because", "folder")}

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Start the capture."""
        await self.hub.async_set_capture(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Stop the capture. The files stay."""
        await self.hub.async_set_capture(False)

    def _handle_hub_event(self, kind: str, data: dict) -> None:
        if kind == "capture":
            self.async_write_ha_state()


class ComelitVipLiveViewSwitch(ComelitVipEntity, SwitchEntity):
    """On calls the entrance, off hangs up. It goes off by itself: at the timeout, on a ring, or when the panel ends the call.

    Needs the option Live view without a ring, and Kit mode.
    """

    _attr_translation_key = "live_view"

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "live_view")

    @property
    def is_on(self) -> bool:
        """Return whether a call of our own is up."""
        return self.hub.live_until is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return when the call ends, how long that is from now, and the timeout the next call gets."""
        until = self.hub.live_until
        cooldown = self.hub.cooldown_ends
        return {
            "until": until.isoformat() if until else None,
            "remaining_seconds": max(round((until - self.hub.now()).total_seconds()), 0) if until else 0,
            "timeout": self.hub.live_view_seconds,
            # After a call the panel needs a while. Until then, on is refused.
            "cooldown_until": cooldown.isoformat() if cooldown else None,
            "cooldown_seconds": max(round((cooldown - self.hub.now()).total_seconds()), 0) if cooldown else 0,
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Call the entrance."""
        try:
            await self.hub.async_live_view_on(await async_initiator(self.hass, self._context, "the live view switch"))
        except ViperError as err:
            raise HomeAssistantError(f"no live view: {err}") from err

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Hang up."""
        await self.hub.async_live_view_off()

    def _handle_hub_event(self, kind: str, data: dict) -> None:
        if kind in ("live", "connection"):
            self.async_write_ha_state()
