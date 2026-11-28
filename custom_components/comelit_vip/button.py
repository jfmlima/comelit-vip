"""Buttons for doors, actuators, the camera snapshot and a reconnect."""

from __future__ import annotations

from homeassistant.components import persistent_notification
from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ComelitVipEntry
from .const import DOMAIN
from .entity import ComelitVipEntity
from .hub import ComelitVipHub, PanelAsleepError
from .viper.models import Actuator, Door
from .viper.session import ViperError


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ComelitVipEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up a button per door and actuator, plus the snapshot button."""
    hub = entry.runtime_data
    config = hub.config
    if config is None:
        return
    entities: list[ButtonEntity] = [ComelitVipReconnectButton(hub)]
    entities += [ComelitVipOpenButton(hub, door) for door in config.doors]
    entities += [ComelitVipOpenButton(hub, actuator) for actuator in config.actuators]
    if hub.relay is not None:
        only = len(config.entrances) == 1
        entities += [ComelitVipSnapshotButton(hub, address, name, only=only) for name, address in config.entrances]
    async_add_entities(entities)


class ComelitVipOpenButton(ComelitVipEntity, ButtonEntity):
    """Fires a door release or an actuator."""

    _attr_icon = "mdi:door-open"

    def __init__(self, hub: ComelitVipHub, target: Door | Actuator) -> None:
        super().__init__(hub, target.key)
        self._target = target
        self._attr_name = target.name
        if isinstance(target, Actuator):
            self._attr_icon = "mdi:electric-switch"

    @property
    def available(self) -> bool:
        """Return True, also with the link down.

        Home Assistant drops a press on an unavailable entity without a word.
        A press here reconnects first, and fails loudly if it cannot.
        """
        return True

    async def async_press(self) -> None:
        """Press the button.

        A press is never lost in silence. It either goes out now, or it fails
        with an error and a notification; nothing is kept for later.
        """
        notification_id = f"{self.unique_id}_not_opened"
        try:
            await self.hub.async_open(self._target)
        except ViperError as err:
            message = f"could not open {self._target.name}: {err}"
            persistent_notification.async_create(
                self.hass,
                f"{message}. The command was not sent and will not be sent later. Press again when the intercom is reachable.",
                title="Comelit intercom: not opened",
                notification_id=notification_id,
            )
            if isinstance(err, PanelAsleepError):
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="panel_asleep") from err
            raise HomeAssistantError(message) from err
        persistent_notification.async_dismiss(self.hass, notification_id)


class ComelitVipReconnectButton(ComelitVipEntity, ButtonEntity):
    """Reconnects now instead of at the next scheduled attempt.

    Meant for an automation that knows the monitor just woke, for example
    from the access point reporting it connected.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "reconnect"

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "reconnect")

    @property
    def available(self) -> bool:
        """Return True: this button is for when the link is down."""
        return True

    async def async_press(self) -> None:
        """Press the button."""
        try:
            await self.hub.async_reconnect()
        except PanelAsleepError as err:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="panel_asleep") from err
        except ViperError as err:
            raise HomeAssistantError(f"could not reconnect to the intercom: {err}") from err


class ComelitVipSnapshotButton(ComelitVipEntity, ButtonEntity):
    """Takes a still from one entrance camera."""

    def __init__(self, hub: ComelitVipHub, address: str, name: str, *, only: bool) -> None:
        """Set up the button for one entrance, keyed by its address."""
        super().__init__(hub, f"snapshot_{address}")
        self.address = address
        if only:
            self._attr_translation_key = "snapshot"
        else:
            self._attr_name = f"Update snapshot {name or address}"

    async def async_press(self) -> None:
        """Press the button."""
        try:
            await self.hub.async_capture_snapshot(self.address)
        except ViperError as err:
            raise HomeAssistantError(f"could not take a picture from the entrance panel at {self.address}: {err}") from err
