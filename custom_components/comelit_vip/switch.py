"""The Responder mode switch: lets the Assist satellite answer a ring to talk with the visitor."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import ComelitVipEntry
from .entity import ComelitVipEntity
from .hub import ComelitVipHub


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ComelitVipEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the switch, if there is a satellite it could matter for."""
    if entry.runtime_data.relay is not None:
        async_add_entities([ComelitVipResponderSwitch(entry.runtime_data)])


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
