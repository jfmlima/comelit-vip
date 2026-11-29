"""Sensors: when the link last came up."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ComelitVipEntry
from .const import CALL_STATES
from .entity import ComelitVipEntity
from .hub import ComelitVipHub


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ComelitVipEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the sensors."""
    hub = entry.runtime_data
    async_add_entities(
        [
            ComelitVipLastConnected(hub),
            ComelitVipCallState(hub),
            ComelitVipTimestamp(hub, "last_ring"),
            ComelitVipTimestamp(hub, "last_missed"),
            ComelitVipTimestamp(hub, "live_until"),
        ]
    )


class ComelitVipLastConnected(ComelitVipEntity, SensorEntity):
    """When the session last connected and registered."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "last_connected"

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "last_connected")

    @property
    def available(self) -> bool:
        """Return True: the time of the last connection matters most while the link is down."""
        return True

    @property
    def native_value(self) -> datetime | None:
        """Return when the link last came up."""
        return self.hub.last_connected


class ComelitVipCallState(ComelitVipEntity, SensorEntity):
    """Idle, ringing, answered here, or a live view of our own. With the last calls as an attribute."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = CALL_STATES
    _attr_translation_key = "call_state"

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "call_state")

    @property
    def native_value(self) -> str:
        """Return the state of the call."""
        return self.hub.call_state

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the calls this session saw last. The panel keeps no log that can be read."""
        return {
            "recent_calls": list(self.hub.call_log)[-20:],
            "last_ring_timing": dict(self.hub.ring_timing),
            "door_presses": list(self.hub.press_log)[-5:],
        }

    def _handle_hub_event(self, kind: str, data: dict) -> None:
        if kind in ("event", "connection", "live", "snapshot"):
            self.async_write_ha_state()


class ComelitVipTimestamp(ComelitVipEntity, SensorEntity):
    """When somebody last rang at an entrance, or when a call was last missed."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, hub: ComelitVipHub, key: str) -> None:
        """Initialize the entity; ``key`` names both the hub attribute and the translation."""
        super().__init__(hub, key)
        self._key = key
        self._attr_translation_key = key

    @property
    def available(self) -> bool:
        """Return True: the time of the last ring is as true with the link down."""
        return True

    @property
    def native_value(self) -> datetime | None:
        """Return the time."""
        return getattr(self.hub, self._key)

    def _handle_hub_event(self, kind: str, data: dict) -> None:
        if kind in ("event", "connection", "live"):
            self.async_write_ha_state()
