"""What survives a restart: calls, presses, times, the last picture. And the speaking volume."""

from __future__ import annotations

from pathlib import Path

import pytest
from fake_panel import ENTRANCE, FakePanel, until
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.comelit_vip.const import CONF_RTSP_PORT, CONF_TALK_GAIN, CONF_TOKEN, DOMAIN
from custom_components.comelit_vip.diagnostics import async_get_config_entry_diagnostics
from custom_components.comelit_vip.placeholder import PLACEHOLDER_JPEG

UNIQUE_ID = "aa:bb:cc:dd:ee:ff"
JPEG = b"\xff\xd8 the visitor \xff\xd9"


@pytest.fixture
async def panel(socket_enabled, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.hub.async_discover", _no_discovery)
    monkeypatch.setattr("custom_components.comelit_vip.hub.RING_SNAPSHOT_DELAY", 0.02)
    monkeypatch.setattr("custom_components.comelit_vip.hub.HISTORY_SAVE_DELAY", 0)
    panel = FakePanel()
    await panel.start()
    try:
        yield panel
    finally:
        await panel.stop()


@pytest.fixture
async def entry(hass, panel, tmp_path, monkeypatch):
    hass.config.media_dirs = {"local": str(tmp_path)}
    monkeypatch.setattr(hass.config, "is_allowed_path", lambda path: True)
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=UNIQUE_ID,
        data={CONF_HOST: panel.host, CONF_PORT: panel.port, CONF_TOKEN: "t" * 32},
        options={CONF_RTSP_PORT: 0},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    yield entry
    if entry.state.recoverable:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


def _entity(hass, domain: str, key: str) -> str:
    return er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"{UNIQUE_ID}_{key}")


def _picture(hub, panel):
    async def _run(args, *, timeout, capture, stdin=None):
        await until(lambda: panel.media_handle is not None)
        await panel.push_video(b"\x65visitor", payload_type=99)
        await until(lambda: hub.last_call is not None and hub.last_call.frames > 0)
        for name in (arg for arg in args if arg.endswith((".jpg", ".mp4"))):
            Path(name).write_bytes(JPEG)  # noqa: ASYNC240
        return 0, b"", b""

    hub._run_ffmpeg = _run


async def _restart(hass, entry) -> None:
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


async def test_history_is_there_again_after_a_restart(hass, entry, panel):
    from homeassistant.components.camera import async_get_image

    hub = entry.runtime_data
    _picture(hub, panel)
    connection = await panel.ring()
    await until(lambda: ENTRANCE in hub.last_pictures and hub.last_pictures[ENTRANCE]["video"])
    await panel.release(connection, 0)
    await until(lambda: len(hub.call_log) == 1)
    await hub.async_open(hub.config.doors[0])
    before = {key: hass.states.get(_entity(hass, "sensor", key)).state for key in ("last_ring", "last_missed")}
    assert "unknown" not in before.values()

    await _restart(hass, entry)

    hub = entry.runtime_data
    assert {key: hass.states.get(_entity(hass, "sensor", key)).state for key in before} == before
    call = hass.states.get(_entity(hass, "sensor", "call_state"))
    assert call.state == "idle"
    assert (
        call.attributes["recent_calls"][0]["type"] == "ring" and call.attributes["recent_calls"][0]["answered_here"] is False
    )
    assert call.attributes["door_presses"][0]["target"] == "Entrance lock"
    assert "snapshot_ms" in call.attributes["last_ring_timing"]
    camera = _entity(hass, "camera", f"camera_{ENTRANCE}")
    assert (await async_get_image(hass, camera)).content == JPEG  # the visitor, not the placeholder
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert len(report["history"]["calls"]) == 1 and len(report["history"]["door_presses"]) == 1


async def test_a_call_that_was_up_at_the_restart_is_not_up_after_it(hass, entry, panel):
    await panel.ring()
    await until(lambda: hass.states.get(_entity(hass, "sensor", "call_state")).state == "ringing")
    panel.ring_connection = None  # the panel forgets the call with the connection

    await _restart(hass, entry)

    assert hass.states.get(_entity(hass, "sensor", "call_state")).state == "idle"
    assert entry.runtime_data._ring() is None


async def test_history_is_bounded_and_holds_no_words(hass, entry, panel):
    hub = entry.runtime_data
    for number in range(60):
        hub.call_log.append({"at": f"2026-11-29T10:{number:02d}:00+00:00", "type": "ring"})
    for _ in range(30):
        hub.press_log.append({"target": "Entrance lock", "ok": True})
    hub.satellite.turns = [{"at": "x", "who": "visitor", "text": "Mein Name ist Hase."}]
    hub.last_said = {"text": "Ich komme gleich."}

    stored = hub._history()

    assert len(stored["calls"]) == 50 and len(stored["door_presses"]) == 20
    assert "Hase" not in str(stored) and "komme" not in str(stored)


async def test_clear_history_forgets_everything(hass, entry, panel):
    from homeassistant.components.camera import async_get_image

    hub = entry.runtime_data
    _picture(hub, panel)
    connection = await panel.ring()
    await until(lambda: ENTRANCE in hub.snapshots)
    await panel.release(connection, 0)
    await until(lambda: len(hub.call_log) == 1)

    await hass.services.async_call(DOMAIN, "clear_history", {}, blocking=True)
    await _restart(hass, entry)

    assert hass.states.get(_entity(hass, "sensor", "last_ring")).state == "unknown"
    assert hass.states.get(_entity(hass, "sensor", "call_state")).attributes["recent_calls"] == []
    assert (await async_get_image(hass, _entity(hass, "camera", f"camera_{ENTRANCE}"))).content == PLACEHOLDER_JPEG


# ------------------------------------------------------------------- volume
async def _gain_of(hub, **kwargs) -> str:
    ran = []

    async def _ffmpeg(args, *, timeout, capture, stdin=None):
        ran.append(list(args))
        return 0, b"alaw", b""

    hub._run_ffmpeg = _ffmpeg
    await hub.to_alaw(data=b"wav", **kwargs)
    return ran[0][ran[0].index("-af") + 1]


@pytest.mark.parametrize(("percent", "gain"), [(0, "0.00"), (100, "1.00"), (200, "2.00")])
async def test_volume_entity_sets_the_gain_of_the_next_thing_said(hass, entry, percent, gain):
    hub = entry.runtime_data
    number = _entity(hass, "number", "tts_volume")
    assert float(hass.states.get(number).state) == 100

    await hass.services.async_call("number", "set_value", {"entity_id": number, "value": percent}, blocking=True)

    filters = await _gain_of(hub)
    assert filters.startswith(f"volume={gain},alimiter=")  # the gain first, then the limiter, then A-law
    assert "limit=0.89" in filters


async def test_volume_for_one_utterance_and_then_the_entity_again(hass, entry):
    hub = entry.runtime_data
    hub._gain_once = 150

    assert (await _gain_of(hub)).startswith("volume=1.50,")
    assert (await _gain_of(hub)).startswith("volume=1.00,")


async def test_speak_action_takes_a_volume(hass, entry, panel):
    hub = entry.runtime_data
    seen = []

    async def _announce(message=None, media_id=None, preannounce=True):
        seen.append(hub._gain_once)

    hub.satellite.async_internal_announce = _announce
    await panel.ring()
    await until(lambda: hub._ring() is not None)

    await hass.services.async_call(DOMAIN, "speak", {"text": "Hallo", "volume": 180}, blocking=True)

    assert seen == [180] and hub._gain_once is None


async def test_volume_starts_at_the_option_and_keeps_what_was_set(hass, panel, monkeypatch):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=UNIQUE_ID,
        data={CONF_HOST: panel.host, CONF_PORT: panel.port, CONF_TOKEN: "t" * 32},
        options={CONF_RTSP_PORT: 0, CONF_TALK_GAIN: 400},  # from 0.3.0, when the option went to 400
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    try:
        number = _entity(hass, "number", "tts_volume")
        assert float(hass.states.get(number).state) == 200  # capped

        await hass.services.async_call("number", "set_value", {"entity_id": number, "value": 60}, blocking=True)
        # Another option changes; the volume set on the entity stays.
        hass.config_entries.async_update_entry(entry, options={**entry.options, "transcript_days": 10})
        await hass.async_block_till_done()

        assert entry.runtime_data.talk_gain == 60
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def _no_discovery(host: str, **kwargs) -> None:
    return None
