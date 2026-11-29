"""Buttons for doors, actuators, the camera snapshot and a reconnect."""

from __future__ import annotations

from homeassistant.components import persistent_notification
from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import ComelitVipEntry
from .const import DOMAIN
from .entity import ComelitVipEntity, async_initiator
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
    entities: list[ButtonEntity] = [
        ComelitVipBundleButton(hub, entry),
        ComelitVipReconnectButton(hub),
        ComelitVipAnswerButton(hub),
        ComelitVipHangUpButton(hub),
    ]
    entities += [ComelitVipOpenButton(hub, door) for door in config.doors]
    if config.doors:
        entities.append(ComelitVipStopHoldButton(hub))
    entities += [ComelitVipOpenButton(hub, actuator) for actuator in config.actuators]
    if hub.relay is not None:
        only = len(config.entrances) == 1
        entities += [ComelitVipSnapshotButton(hub, address, name, only=only) for name, address in config.entrances]
        entities += [ComelitVipLiveViewButton(hub, address, name, only=only) for name, address in config.entrances]
        entities.append(ComelitVipGrabButton(hub))
        entities += [ComelitVipQuickReplyButton(hub, number, text) for number, text in enumerate(hub.quick_replies, 1)]
    # Buttons of quick replies that were removed from the options.
    registry = er.async_get(hass)
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        prefix = f"{hub.unique_id}_quick_reply_"
        number = item.unique_id[len(prefix) :] if item.unique_id.startswith(prefix) else ""
        if item.domain == "button" and number.isdigit() and int(number) > len(hub.quick_replies):
            registry.async_remove(item.entity_id)
    async_add_entities(entities)


class ComelitVipOpenButton(ComelitVipEntity, ButtonEntity):
    """Fires a door release or an actuator."""

    _attr_icon = "mdi:door-open"
    # A door release is not something a voice assistant should offer. Home
    # Assistant does not expose entities of a category to Assist, Google or
    # Alexa by default, and leaves them out of generated dashboards.
    _attr_entity_category = EntityCategory.CONFIG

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
            # A press by a person in Home Assistant carries that person; one by an automation or an agent does not.
            user_id = self._context.user_id if self._context else None
            user = await self.hass.auth.async_get_user(user_id) if user_id else None
            await self.hub.async_open(
                self._target,
                by_user=bool(user_id),
                who=user.name if user else None,
                entity_id=self.entity_id,
                context=self._context,
            )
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


class ComelitVipStopHoldButton(ComelitVipEntity, ButtonEntity):
    """Stops holding a door open: no further release is sent. The lock finishes the release it has."""

    _attr_translation_key = "door_hold_stop"

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "door_hold_stop")

    @property
    def available(self) -> bool:
        """Return True: stopping must always work."""
        return True

    @property
    def extra_state_attributes(self) -> dict[str, bool]:
        """Return whether a door is being held open now."""
        return {"holding": self.hub.holding}

    async def async_press(self) -> None:
        """Stop the hold."""
        self.hub.stop_holds()

    def _handle_hub_event(self, kind: str, data: dict) -> None:
        if kind == "hold":
            self.async_write_ha_state()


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
            by = await async_initiator(self.hass, self._context, "the snapshot button")
            await self.hub.async_capture_snapshot(self.address, by=by)
        except ViperError as err:
            raise HomeAssistantError(f"could not take a picture from the entrance panel at {self.address}: {err}") from err


class ComelitVipLiveViewButton(ComelitVipEntity, ButtonEntity):
    """Allows one live view of an entrance: press, then open the camera.

    Opening the camera alone starts nothing. A call to the entrance holds the
    shared bus, and cameras are opened by dashboards and keep-alives that
    nobody asked.
    """

    def __init__(self, hub: ComelitVipHub, address: str, name: str, *, only: bool) -> None:
        """Set up the button for one entrance, keyed by its address."""
        super().__init__(hub, f"live_view_{address}")
        self.address = address
        if only:
            self._attr_translation_key = "live_view"
        else:
            self._attr_name = f"Start live view {name or address}"

    async def async_press(self) -> None:
        """Press the button."""
        try:
            self.hub.arm_live_view(self.address, await async_initiator(self.hass, self._context, "the live view button"))
        except ViperError as err:
            raise HomeAssistantError(f"no live view: {err}") from err


class ComelitVipGrabButton(ComelitVipEntity, ButtonEntity):
    """Records a short clip of the first entrance, with the defaults of the grab_video action."""

    _attr_translation_key = "grab_video"

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "grab_video")

    async def async_press(self) -> None:
        """Press the button."""
        try:
            by = await async_initiator(self.hass, self._context, "the grab video button")
            await self.hub.async_grab_video(snapshot=True, by=by)
        except ViperError as err:
            raise HomeAssistantError(f"no video was grabbed: {err}") from err


class ComelitVipAnswerButton(ComelitVipEntity, ButtonEntity):
    """Answers the ring from an entrance. Nothing in this integration answers by itself."""

    _attr_translation_key = "answer"

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "answer")

    async def async_press(self) -> None:
        """Press the button."""
        try:
            await self.hub.async_answer()
        except ViperError as err:
            raise HomeAssistantError(f"could not answer: {err}") from err


class ComelitVipHangUpButton(ComelitVipEntity, ButtonEntity):
    """Hangs up the call Home Assistant answered or placed."""

    _attr_translation_key = "hang_up"

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "hang_up")

    async def async_press(self) -> None:
        """Press the button."""
        try:
            await self.hub.async_hang_up()
        except ViperError as err:
            raise HomeAssistantError(f"could not hang up: {err}") from err


class ComelitVipQuickReplyButton(ComelitVipEntity, ButtonEntity):
    """Says one of the quick replies at the entrance. Works during a ring or the call that follows it."""

    _attr_icon = "mdi:message-reply-text"

    def __init__(self, hub: ComelitVipHub, number: int, text: str) -> None:
        """Set up the button for the reply with this number, from 1."""
        super().__init__(hub, f"quick_reply_{number}")
        self._number = number
        self._attr_name = text if len(text) <= 40 else f"{text[:39]}…"
        self._attr_extra_state_attributes = {"reply": number, "text": text}

    async def async_press(self) -> None:
        """Press the button."""
        try:
            by = await async_initiator(self.hass, self._context, f"the quick reply {self._number} button")
            await self.hub.async_quick_reply(self._number, by=by)
        except ViperError as err:
            raise HomeAssistantError(f"nothing was said: {err}") from err


class ComelitVipBundleButton(ComelitVipEntity, ButtonEntity):
    """Writes the diagnostics, the protocol trace and the recent history into one zip, with secrets removed."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "debug_bundle"

    def __init__(self, hub: ComelitVipHub, entry: ComelitVipEntry) -> None:
        """Initialize the entity."""
        super().__init__(hub, "debug_bundle")
        self._entry = entry

    @property
    def available(self) -> bool:
        """Return True: a bundle is wanted most when the link is down."""
        return True

    async def async_press(self) -> None:
        """Press the button."""
        from .diagnostics import async_get_config_entry_diagnostics

        try:
            path = await self.hub.async_debug_bundle(await async_get_config_entry_diagnostics(self.hass, self._entry))
        except (ViperError, OSError) as err:
            raise HomeAssistantError(f"no debug bundle: {err}") from err
        self._attr_extra_state_attributes = {"last_bundle": path}
        persistent_notification.async_create(
            self.hass,
            f"Written to `{path}`. Tokens, passwords, cloud settings and MAC addresses are removed. Look through it before you share it.",
            title="Comelit intercom: debug bundle",
            notification_id=f"{self.unique_id}_bundle",
        )
