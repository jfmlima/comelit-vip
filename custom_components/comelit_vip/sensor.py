"""Sensors: when the link last came up."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import EntityCategory, UnitOfInformation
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
            ComelitVipTimestamp(hub, "cooldown_ends"),
            ComelitVipLastDoorRelease(hub),
            ComelitVipCaptureSize(hub),
            ComelitVipLiveTranscript(hub),
            ComelitVipLastTranscript(hub),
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


class ComelitVipLastDoorRelease(ComelitVipEntity, SensorEntity):
    """When a door release was last sent from here, and how the last twenty went.

    The panel does not say whether a door opened, and tells nothing about
    releases by the wall monitor or by other flats. So this is a record of
    what Home Assistant sent, kept across restarts.
    """

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_translation_key = "last_door_release"
    _unrecorded_attributes = frozenset({"releases"})

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "last_door_release")

    @property
    def available(self) -> bool:
        """Return True: the record is as true with the link down."""
        return True

    @property
    def native_value(self) -> datetime | None:
        """Return when the last release was sent or refused."""
        releases = self.hub.door_releases()
        try:
            return datetime.fromisoformat(releases[-1]["at"]) if releases else None
        except TypeError, ValueError:
            return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the last release, and the last twenty, newest first."""
        releases = self.hub.door_releases()
        last = releases[-1] if releases else {}
        return {
            "result": last.get("result"),
            "door": last.get("door"),
            "path": last.get("path"),
            "by": last.get("by"),
            "latency_ms": last.get("latency_ms"),
            "releases": releases[::-1],
        }

    def _handle_hub_event(self, kind: str, data: dict) -> None:
        if kind == "event":
            self.async_write_ha_state()


class ComelitVipCaptureSize(ComelitVipEntity, SensorEntity):
    """How much the long debug capture holds on disk, and until when it runs."""

    _attr_device_class = SensorDeviceClass.DATA_SIZE
    _attr_native_unit_of_measurement = UnitOfInformation.MEGABYTES
    _attr_suggested_display_precision = 1
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "debug_capture"

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "debug_capture")

    @property
    def available(self) -> bool:
        """Return True: a capture is wanted most when the link is down."""
        return True

    @property
    def native_value(self) -> float:
        """Return the size of the capture files."""
        return round(self.hub.capture.size / 1024**2, 1)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return whether it records, until when, and where."""
        return {key: value for key, value in self.hub.capture.report().items() if key not in ("megabytes", "records")}

    def _handle_hub_event(self, kind: str, data: dict) -> None:
        if kind == "capture":
            self.async_write_ha_state()


class _Transcript(ComelitVipEntity, SensorEntity):
    """A transcript sensor. Its turns are kept out of the recorder: only its short state is recorded."""

    _unrecorded_attributes = frozenset({"turns", "partial", "recent"})

    @property
    def available(self) -> bool:
        """Return True: a transcript is read after the call, whatever the link does."""
        return True

    def _handle_hub_event(self, kind: str, data: dict) -> None:
        if kind == "transcript":
            self.async_write_ha_state()


class ComelitVipLiveTranscript(_Transcript):
    """What was said last in the call that is up, with all its turns."""

    _attr_translation_key = "live_transcript"

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "live_transcript")

    @property
    def native_value(self) -> str | None:
        """Return the latest utterance of the call that is up."""
        live = self.hub.transcript
        return (live.latest[:255] or None) if live.call_id else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the turns of the call that is up, and the text of the utterance still being spoken."""
        live = self.hub.transcript
        active = bool(live.call_id)
        return {
            "active": active,
            "call_id": live.call_id or None,
            "call_type": live.call_type if active else None,
            "partial": live.partial if active else "",
            "turns": list(live.turns) if active else [],
        }


class ComelitVipLastTranscript(_Transcript):
    """The transcript of the last call that had one, and short previews of the calls before."""

    _attr_translation_key = "last_transcript"

    def __init__(self, hub: ComelitVipHub) -> None:
        """Initialize the entity."""
        super().__init__(hub, "last_transcript")

    @property
    def native_value(self) -> str | None:
        """Return the last thing said in the last call that was transcribed."""
        history = self.hub.transcript.history
        return history[-1]["turns"][-1]["text"][:255] if history and history[-1]["turns"] else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return that call's turns, and a line for each of the ten calls before it."""
        history = list(self.hub.transcript.history)
        last = history[-1] if history else {}
        return {
            "call_id": last.get("call_id"),
            "at": last.get("at"),
            "call_type": last.get("type"),
            "turns": last.get("turns", []),
            "recent": [
                {
                    "at": item.get("at"),
                    "type": item.get("type"),
                    "turns": len(item["turns"]),
                    "preview": next((t["text"] for t in item["turns"] if t["who"] == "visitor"), item["turns"][0]["text"])[
                        :80
                    ],
                }
                for item in reversed(history[-11:-1])
                if item.get("turns")
            ],
        }
