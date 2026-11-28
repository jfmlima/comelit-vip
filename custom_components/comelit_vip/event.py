"""Doorbell event entity."""

from __future__ import annotations

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ComelitVipEntry
from .const import EVENT_PANEL_WOKE, EVENT_TYPES, EVENT_VIDEO_GRABBED
from .entity import ComelitVipEntity
from .hub import ComelitVipHub


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ComelitVipEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the doorbell event entity."""
    hub = entry.runtime_data
    entities: list[EventEntity] = [ComelitVipDoorbell(hub), ComelitVipPanelWoke(hub)]
    if hub.relay is not None:
        entities.append(ComelitVipVideoGrabbed(hub))
    async_add_entities(entities)


class ComelitVipDoorbell(ComelitVipEntity, EventEntity):
    """Fires on an incoming call and when that call ends."""

    _attr_device_class = EventDeviceClass.DOORBELL
    _attr_event_types = EVENT_TYPES
    _attr_translation_key = "doorbell"

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "doorbell")

    def _handle_hub_event(self, kind: str, data: dict) -> None:
        if kind == "connection":
            self.async_write_ha_state()
            return
        if kind != "event":
            return
        event_type = data.get("type")
        if event_type not in EVENT_TYPES:
            return
        self._trigger_event(event_type, {k: v for k, v in data.items() if k != "type"})
        self.async_write_ha_state()


class ComelitVipVideoGrabbed(ComelitVipEntity, EventEntity):
    """Fires when a clip of the entrance was recorded on demand; carries its paths."""

    _attr_event_types = [EVENT_VIDEO_GRABBED]  # noqa: RUF012
    _attr_translation_key = "video_grabbed"

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "video_grabbed")

    def _handle_hub_event(self, kind: str, data: dict) -> None:
        if kind == "connection":
            self.async_write_ha_state()
        if kind != "event" or data.get("type") != EVENT_VIDEO_GRABBED:
            return
        self._trigger_event(EVENT_VIDEO_GRABBED, {k: v for k, v in data.items() if k != "type"})
        self.async_write_ha_state()


class ComelitVipPanelWoke(ComelitVipEntity, EventEntity):
    """Fires when the monitor is back on the network after being off it.

    A ring wakes a monitor in Building mode, and so does a touch on its
    screen. When the ring itself is not delivered, this is the next best
    thing an automation can act on.
    """

    _attr_event_types = [EVENT_PANEL_WOKE]  # noqa: RUF012
    _attr_translation_key = "panel_woke"

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "panel_woke")

    @property
    def available(self) -> bool:
        """Return True: the last wake stays readable while the monitor sleeps again."""
        return True

    def _handle_hub_event(self, kind: str, data: dict) -> None:
        if kind != "event" or data.get("type") != EVENT_PANEL_WOKE:
            return
        self._trigger_event(EVENT_PANEL_WOKE, {k: v for k, v in data.items() if k != "type"})
        self.async_write_ha_state()
