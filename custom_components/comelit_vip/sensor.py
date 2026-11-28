"""Sensors: when the link last came up."""

from __future__ import annotations

from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ComelitVipEntry
from .entity import ComelitVipEntity
from .hub import ComelitVipHub


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ComelitVipEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the sensors."""
    async_add_entities([ComelitVipLastConnected(entry.runtime_data)])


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
