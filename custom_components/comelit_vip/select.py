"""Selects of the Assist satellite: its pipeline and how long a pause ends a sentence."""

from __future__ import annotations

from homeassistant.components.assist_pipeline.select import AssistPipelineSelect, VadSensitivitySelect
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ComelitVipEntry
from .const import DOMAIN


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
    async_add_entities([pipeline, pause])
