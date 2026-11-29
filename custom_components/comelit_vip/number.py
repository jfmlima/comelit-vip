"""The timeout of the live view, set per use."""

from __future__ import annotations

from homeassistant.components.number import NumberMode, RestoreNumber
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ComelitVipEntry
from .const import MAX_DOOR_HOLD, MAX_LIVE_VIEW_SECONDS, MAX_TALK_GAIN, MIN_LIVE_VIEW_SECONDS
from .entity import ComelitVipEntity
from .hub import ComelitVipHub


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ComelitVipEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the timeout, if there is an entrance to look at."""
    if entry.runtime_data.relay is not None:
        async_add_entities([ComelitVipLiveViewTimeout(entry.runtime_data), ComelitVipTalkVolume(entry.runtime_data)])
    if entry.runtime_data.config is not None and entry.runtime_data.config.doors:
        async_add_entities([ComelitVipDoorHold(entry.runtime_data)])


class ComelitVipDoorHold(ComelitVipEntity, RestoreNumber):
    """How long a press on a door button keeps the door released. 0 is one release.

    The release is repeated in pulses for this long. It starts at the option
    Hold the door open and keeps what was set here across a restart.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.SLIDER
    _attr_native_min_value = 0
    _attr_native_max_value = MAX_DOOR_HOLD
    _attr_native_step = 1
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_translation_key = "door_hold"

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "door_hold")

    async def async_added_to_hass(self) -> None:
        """Take the value from before the restart."""
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last is not None and last.native_value is not None:
            self.hub.door_hold_seconds = min(max(last.native_value, 0), MAX_DOOR_HOLD)

    @property
    def available(self) -> bool:
        """Return True: the time is set ahead of a press."""
        return True

    @property
    def native_value(self) -> float:
        """Return the time."""
        return self.hub.door_hold_seconds

    async def async_set_native_value(self, value: float) -> None:
        """Set the time for the next press."""
        self.hub.door_hold_seconds = min(max(value, 0), MAX_DOOR_HOLD)
        self.async_write_ha_state()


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


class ComelitVipTalkVolume(ComelitVipEntity, RestoreNumber):
    """How loud texts and sounds are said at the entrance. It applies from the next thing said.

    It starts at the option Volume of spoken text and sounds and keeps what
    was set here across a restart. Not for the microphone of a live talk.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.SLIDER
    _attr_native_min_value = 0
    _attr_native_max_value = MAX_TALK_GAIN
    _attr_native_step = 5
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_translation_key = "tts_volume"

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "tts_volume")

    async def async_added_to_hass(self) -> None:
        """Take the value from before the restart."""
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last is not None and last.native_value is not None:
            self.hub.talk_gain = min(max(last.native_value, 0), MAX_TALK_GAIN)

    @property
    def available(self) -> bool:
        """Return True: the volume is set ahead of time."""
        return True

    @property
    def native_value(self) -> float:
        """Return the volume."""
        return self.hub.talk_gain

    async def async_set_native_value(self, value: float) -> None:
        """Set the volume of what is said next."""
        self.hub.talk_gain = value
        self.async_write_ha_state()
