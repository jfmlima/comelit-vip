"""Selects: the Assist satellite's pipeline and pause, and the log level."""

from __future__ import annotations

from homeassistant.components.assist_pipeline.select import AssistPipelineSelect, VadSensitivitySelect
from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ComelitVipEntry
from .const import CONF_LOG_LEVEL, DOMAIN
from .debug import DEFAULT_LEVEL, LEVELS
from .entity import ComelitVipEntity
from .hub import ComelitVipHub


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ComelitVipEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the pipeline select and the pause select."""
    hub = entry.runtime_data
    pipeline = AssistPipelineSelect(hass, DOMAIN, hub.unique_id)
    pause = VadSensitivitySelect(hass, hub.unique_id)
    for entity in (pipeline, pause):
        entity._attr_has_entity_name = True
        entity._attr_device_info = DeviceInfo(**hub.device_info)
    async_add_entities([pipeline, pause, ComelitVipLogLevel(hub, entry)])


class ComelitVipLogLevel(ComelitVipEntity, SelectEntity):
    """How much the integration logs. Kept in the options, so it survives a restart.

    It applies to the parts chosen in the options, or to all of them. The
    other parts stay at info, where every change of state carries its cause.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = list(LEVELS)  # noqa: RUF012
    _attr_translation_key = "log_level"

    def __init__(self, hub: ComelitVipHub, entry: ComelitVipEntry) -> None:
        """Initialize the entity."""
        super().__init__(hub, "log_level")
        self._entry = entry

    @property
    def available(self) -> bool:
        """Return True: the log is wanted most when the link is down."""
        return True

    @property
    def current_option(self) -> str:
        """Return the level in use."""
        return self._entry.options.get(CONF_LOG_LEVEL, DEFAULT_LEVEL)

    async def async_select_option(self, option: str) -> None:
        """Set the level. The options listener applies it."""
        self.hass.config_entries.async_update_entry(self._entry, options={**self._entry.options, CONF_LOG_LEVEL: option})
        self.async_write_ha_state()
