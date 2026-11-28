"""The link to the intercom, and whether the monitor stays powered between calls."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ComelitVipEntry
from .const import MODE_BUILDING
from .entity import ComelitVipEntity
from .hub import ComelitVipHub


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ComelitVipEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the connection sensor and the power management sensor."""
    hub = entry.runtime_data
    entities: list[BinarySensorEntity] = [ComelitVipConnection(hub), ComelitVipAlwaysOn(hub)]
    if hub.relay is not None:
        entities.append(ComelitVipBusGuard(hub))
    async_add_entities(entities)


class ComelitVipConnection(ComelitVipEntity, BinarySensorEntity):
    """On while the session is connected and registered for calls."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "connection"

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "connection")

    @property
    def available(self) -> bool:
        """Return True: this entity is the one that reports the link being down."""
        return True

    @property
    def is_on(self) -> bool:
        """Return whether the link is up."""
        return self.hub.available

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return what the link has been through."""
        hub = self.hub
        return {
            "last_disconnect_reason": hub.last_disconnect_reason,
            "last_error": hub.last_error,
            "last_command_before_drop": hub.last_command_before_drop,
            "disconnects": hub.disconnects,
            "reconnects": max(hub.connects - 1, 0),
            "closed_by_panel_storm": hub.storm,
            "wakes": hub.wakes,
            "last_connect_seconds": hub.last_connect_seconds,
        }


class ComelitVipAlwaysOn(ComelitVipEntity, BinarySensorEntity):
    """The panel's ``pm-always-on`` flag.

    Off, the monitor powers its Wi-Fi down in standby; this is taken to be
    Building mode. On is taken to be Kit mode. The reading is inferred.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "always_on"

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "always_on")

    @property
    def available(self) -> bool:
        """Return whether the panel reported the flag; it explains a link that is down, so it stays up with it."""
        return self.hub.pm_always_on is not None

    @property
    def is_on(self) -> bool | None:
        """Return the flag."""
        return self.hub.pm_always_on

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the mode in use and what it sets."""
        hub = self.hub
        return {
            "mode": hub.mode,
            "mode_source": hub.mode_source,
            "sleeps_between_calls": hub.mode == MODE_BUILDING,
            "keepalive_interval": hub.keepalive_interval,
            "probing_while_down": hub.probing,
        }


class ComelitVipBusGuard(ComelitVipEntity, BinarySensorEntity):
    """On while the bus guard refuses calls to the entrance.

    It trips when a call brings no video, cannot be placed, is restarted too
    often, or when the calls of the last minute used up their time. The bus
    is shared with the other flats.
    """

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "bus_guard"

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "bus_guard")

    @property
    def available(self) -> bool:
        """Return True: the guard matters whatever the link does."""
        return True

    @property
    def is_on(self) -> bool:
        """Return whether calls are refused for now."""
        return bool(self.hub.guard_report().get("tripped"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return why it tripped and what the calls have cost."""
        report = self.hub.guard_report()
        return {key: report.get(key) for key in ("last_trip", "trips", "blocked_seconds", "calls", "call_seconds")}

    def _handle_hub_event(self, kind: str, data: dict) -> None:
        if kind in ("guard", "connection"):
            self.async_write_ha_state()
