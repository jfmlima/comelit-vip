"""The timeout of the live view, set per use."""

from __future__ import annotations

from homeassistant.components.number import NumberMode, RestoreNumber
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ComelitVipEntry
from .const import MAX_LIVE_VIEW_SECONDS, MIN_LIVE_VIEW_SECONDS
from .entity import ComelitVipEntity
from .hub import ComelitVipHub


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ComelitVipEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the timeout, if there is an entrance to look at."""
    if entry.runtime_data.relay is not None:
        async_add_entities([ComelitVipLiveViewTimeout(entry.runtime_data)])


class ComelitVipLiveViewTimeout(ComelitVipEntity, RestoreNumber):
    """How long the next call of our own to the entrance may last.

    It starts at the option Longest call to the entrance and keeps what was
    set here across a restart. The bus guard caps it further: a call never
    lasts longer than the seconds of call still allowed in that minute.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.SLIDER
    _attr_native_min_value = MIN_LIVE_VIEW_SECONDS
    _attr_native_max_value = MAX_LIVE_VIEW_SECONDS
    _attr_native_step = 5
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_translation_key = "live_view_timeout"

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "live_view_timeout")

    async def async_added_to_hass(self) -> None:
        """Take the value from before the restart."""
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last is not None and last.native_value is not None:
            self.hub.live_view_seconds = min(max(last.native_value, MIN_LIVE_VIEW_SECONDS), MAX_LIVE_VIEW_SECONDS)

    @property
    def available(self) -> bool:
        """Return True: the timeout is set ahead of time."""
        return True

    @property
    def native_value(self) -> float:
        """Return the timeout."""
        return self.hub.live_view_seconds

    async def async_set_native_value(self, value: float) -> None:
        """Set the timeout of the next call."""
        self.hub.live_view_seconds = value
        self.async_write_ha_state()
        self.hub._notify("live", {})
