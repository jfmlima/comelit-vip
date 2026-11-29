"""Diagnostics for a config entry."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import ComelitVipEntry

# viper-p2p holds the monitor's cloud relay settings and their credentials.
REDACT = {"token", "user-token", "serial-code", "duuid", "email", "viper-p2p", "password", "username", "credential"}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ComelitVipEntry) -> dict[str, Any]:
    """Return diagnostics for a config entry, loaded or not."""
    hub = getattr(entry, "runtime_data", None)
    if hub is None:
        return {
            "loaded": False,
            "state": str(entry.state),
            "version": entry.version,
            "entry": async_redact_data(dict(entry.data), REDACT),
            "options": dict(entry.options),
        }
    config = hub.config
    return {
        "loaded": True,
        "available": hub.available,
        "connected": hub.session.connected,
        "registered": hub.session.registered,
        "registration_age": hub.session.registration_age,
        "registration_refreshes": hub.session.refreshes,
        # Always 0 on a 6741W; other panels may renew on their own.
        "panel_renewals": hub.session.renewals,
        "last_ring": hub.last_ring.isoformat() if hub.last_ring else None,
        "stream_url": hub.stream_url(),
        "viewers": hub.relay.viewers if hub.relay else 0,
        "serving": hub.relay.serving if hub.relay else None,
        "auth_failures": hub._auth_failures,
        "monitor_mode": {
            "mode": hub.mode,
            "source": hub.mode_source,
            "option": hub.mode_option,
            "pm_always_on": hub.pm_always_on,
        },
        "server_info": async_redact_data(hub.server_info or {}, REDACT),
        "call_state": hub.call_state,
        "history": hub.history(),
        "logging": {
            "level": entry.options.get("log_level", "info"),
            "subsystems": entry.options.get("log_subsystems", []),
            "protocol_trace_until": hub.trace_until.isoformat() if hub.trace_until else None,
            "protocol_trace_lines": len(hub.trace.lines),
        },
        "door_presses": list(hub.press_log),
        # ms from the ring; answer_to_audio_ms from the answer.
        "last_ring_timing": dict(hub.ring_timing),
        "recent_calls": list(hub.call_log),
        "bus_guard": hub.guard_report(),
        "calls_of_our_own": hub.live_report(),
        "link": {
            "seconds_since_last_rx": round(hass.loop.time() - hub.session.last_rx, 1) if hub.session.last_rx else None,
            "connects": hub.connects,
            "reconnects": max(hub.connects - 1, 0),
            # Of those, the planned ones: a fresh connection every 50 minutes
            # for a fresh registration lease. They are not disconnects.
            "planned_recycles": hub.planned_recycles,
            "disconnects": hub.disconnects,
            "connect_failures": hub.connect_failures,
            "keepalive_probes": hub.probes,
            "keepalive_interval": hub.keepalive_interval,
            "reconnect_max": hub.reconnect_max,
            "storms": hub.storms,
            "storm": hub.storm,
            "last_connected": hub.last_connected.isoformat() if hub.last_connected else None,
            "last_disconnected": hub.last_disconnected.isoformat() if hub.last_disconnected else None,
            "last_disconnect_reason": hub.last_disconnect_reason,
            "last_error": hub.last_error,
            "probing_while_down": hub.probing,
            "probe_interval": hub.probe_interval,
            "wakes": hub.wakes,
            "last_wake": hub.last_wake.isoformat() if hub.last_wake else None,
            "last_down_seconds": hub.last_down_seconds,
            # From the port answering to the registration for calls.
            "last_connect_seconds": hub.last_connect_seconds,
            "last_command_before_drop": hub.last_command_before_drop,
        },
        "device": {
            "model": hub.device.model if hub.device else None,
            "model_id": hub.device.model_id if hub.device else None,
            "firmware": hub.device.firmware if hub.device else None,
        },
        "panel": {
            "source": config.source if config else None,
            "entrances": config.entrances if config else [],
            "doors": [d.name for d in config.doors] if config else [],
            "actuators": [a.name for a in config.actuators] if config else [],
        },
        "raw_configuration": async_redact_data(config.raw if config else {}, REDACT),
    }
