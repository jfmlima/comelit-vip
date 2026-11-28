# Changelog

This fork starts from `jfmlima/comelit-vip` at commit `787d1af` (version 0.1.0).

## Unreleased

### Added

- Monitor mode. The integration reads the monitor's `pm-always-on` flag and
  infers Building mode (the monitor sleeps between calls) or Kit mode from it.
  New option **Monitor mode** to override. New binary sensor **Power management
  always on**.
- Keep-awake. In Kit mode the monitor is probed with `server-info` after 30 s
  of silence. New option **Keep-awake interval**, 10 to 240 s.
- Fast recovery. Reconnect waits are 5, 10, 20, then 30 s. In Building mode
  they stay at 5 s. New option for the longest wait.
- A door or actuator press with the link down reconnects at once, ignoring the
  backoff. It fails with an error and a persistent notification if the panel
  cannot be reached. Nothing is queued.
- Door and actuator buttons stay available while the link is down, so a press
  is not dropped by Home Assistant.
- Start without the monitor. The address books of the last connection are
  kept in the config entry. If the monitor is off the network when Home
  Assistant starts, the entities are created from them and the link comes up
  when the monitor is back.
- The log tells a storm of closes by the panel from a rejected token.
- New entities: **Connection** binary sensor, **Last connected** sensor,
  **Reconnect** button.
- Diagnostics: time since the last word from the monitor, counts of connects,
  disconnects and keep-awake probes, the monitor's `server-info`.
- TCP keep-alive timers: a dead connection is noticed in about a minute.
- `docs/feature-matrix.md` and `NOTICE`.
- German texts for the new entities and for the "panel asleep" error.

### Changed

- The reconnect backoff no longer climbs to 600 s. Set the option to get the
  old behaviour.
- Diagnostics hide the monitor's cloud relay settings (`viper-p2p`).
