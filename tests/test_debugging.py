"""Logs, the protocol trace and the debug bundle: enough to see what happened, and no secret in any of it."""

from __future__ import annotations

import io
import logging
import zipfile
from pathlib import Path

import pytest
from fake_panel import ENTRANCE, FakePanel, until
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.comelit_vip import debug
from custom_components.comelit_vip.const import CONF_LOG_LEVEL, CONF_LOG_SUBSYSTEMS, CONF_RTSP_PORT, CONF_TOKEN, DOMAIN
from custom_components.comelit_vip.diagnostics import async_get_config_entry_diagnostics
from custom_components.comelit_vip.viper.wire import describe_frame, scrub

UNIQUE_ID = "aa:bb:cc:dd:ee:ff"
TOKEN = "0123456789abcdef0123456789abcdef"


@pytest.fixture
async def panel(socket_enabled, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.hub.async_discover", _no_discovery)
    panel = FakePanel()
    panel.extra_configuration["viper-p2p"] = {"mqtt": {"password": "hunter2", "user": "cloud-user-17"}}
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
        data={CONF_HOST: panel.host, CONF_PORT: panel.port, CONF_TOKEN: TOKEN},
        options={CONF_RTSP_PORT: 0},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    yield entry
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    debug.set_levels("info")


def _entity(hass, domain: str, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"{UNIQUE_ID}{key}")
    assert entity_id is not None, key
    return entity_id


# ------------------------------------------------------------------ redaction
def test_scrub_removes_tokens_passwords_and_macs():
    text = f'{{"user-token": "{TOKEN}", "password":"comelit"}} mac 00:25:29:aa:bb:cc secret-thing'

    clean = scrub(text, ["secret-thing"])

    assert TOKEN not in clean and "comelit" not in clean and "00:25:29" not in clean and "secret-thing" not in clean
    assert clean.count("<redacted>") == 3 and "<mac>" in clean


def test_frames_are_described_without_their_secrets_or_their_sound():
    access = f'{{"message":"access","user-token":"{TOKEN}","message-type":"request"}}'.encode()
    config = b'{"message":"get-configuration","response-code":200,"viper-p2p":{"mqtt":{"password":"hunter2"}}}'
    rtp = bytes([0x80, 8, 0x12, 0x34]) + bytes(8) + b"\xd5" * 160

    assert TOKEN not in describe_frame(0x7475, access, media=False)
    assert "message=access" in describe_frame(0x7475, access, media=False)
    assert "hunter2" not in describe_frame(0x7476, config, media=False)
    assert describe_frame(0x7480, rtp, media=True) == "handle=0x7480 media len=172 pt=8 seq=4660"
    assert describe_frame(0x7477, b"\x40\x18\x12\x34", media=False).endswith("40181234")
    assert "server-info" in describe_frame(1, b'{"message":"server-info","model":"MSVF"}', media=False)


# -------------------------------------------------------------------- levels
async def test_log_level_select_sets_the_chosen_parts_and_is_kept(hass, entry):
    select = _entity(hass, "select", "_log_level")
    assert hass.states.get(select).state == "info"
    assert debug.logger("link").level == logging.INFO

    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_LOG_SUBSYSTEMS: ["door", "call"]})
    await hass.services.async_call("select", "select_option", {"entity_id": select, "option": "debug"}, blocking=True)
    await hass.async_block_till_done()

    assert entry.options[CONF_LOG_LEVEL] == "debug"  # an option: it survives a restart
    assert debug.logger("door").level == logging.DEBUG and debug.logger("call").level == logging.DEBUG
    assert debug.logger("link").level == logging.INFO
    assert debug.logger("viper.wire").level != logging.DEBUG  # the trace has a switch of its own


async def test_info_already_says_why_it_reconnected(hass, entry, panel, caplog, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.hub.RECONNECT_BACKOFF", (0.01,))
    hub = entry.runtime_data
    hub.probe_interval = 0.05

    with caplog.at_level(logging.INFO, logger="custom_components.comelit_vip"):
        await panel.drop()
        await until(lambda: hub.connects == 2, passes=800)
        await panel.ring()
        await until(lambda: hub._ring() is not None)

    link = [record.getMessage() for record in caplog.records if record.name.endswith(".link")]
    call = [record.getMessage() for record in caplog.records if record.name.endswith(".call")]
    assert any("lost (closed_by_panel)" in line and "Last command sent" in line for line in link)
    assert any(line.startswith("connected: the connection was lost (closed_by_panel") for line in link)
    assert any(line.startswith("ring from") and "ring id" in line for line in call)
    events = [item["event"] for item in hub.link_log]
    assert events == ["connected", "disconnected", "connected"]
    assert "set up" in hub.link_log[0]["cause"]


# ----------------------------------------------------------------- the trace
async def test_trace_records_frames_without_the_token_and_switches_itself_off(hass, entry, panel, caplog):
    hub = entry.runtime_data
    switch = _entity(hass, "switch", "_protocol_trace")
    assert hass.states.get(switch).state == "off"

    with caplog.at_level(logging.DEBUG):
        await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
        await hub.session.close()  # the next connection sends the token again, with the trace on
        hub._lower_link(immediate=True)
        await until(lambda: hub.connects == 2, passes=800)
        await hub.async_open(hub.config.doors[0])

    trace = "\n".join(hub.trace.lines)
    assert "message=access" in trace and "body withheld" in trace
    assert "tx handle=" in trace and "002d" in trace  # the door release, in hex
    assert TOKEN not in trace and "hunter2" not in trace
    assert TOKEN not in caplog.text and "hunter2" not in caplog.text  # nor anywhere in a debug log
    assert hass.states.get(switch).state == "on"
    assert len(hub.trace.lines) > 5

    hub._trace_expired(None)  # its time is up

    assert hass.states.get(switch).state == "off"
    assert debug.logger("viper.wire").level == logging.WARNING
    assert len(hub.trace.lines) > 5  # kept for a bundle


async def test_trace_to_a_file(hass, entry, tmp_path, monkeypatch):
    hub = entry.runtime_data
    hub.trace_to_file = True
    monkeypatch.setattr(hass.config, "path", lambda *parts: str(tmp_path.joinpath("config", *parts)))

    await hub.async_set_trace(True)
    await hub.session.server_info()
    await hub.async_set_trace(False)

    files = list((tmp_path / "config" / DOMAIN).glob("trace-*.log"))
    assert len(files) == 1 and "server-info" in files[0].read_text()


# ---------------------------------------------------------------- the bundle
async def test_bundle_holds_what_is_needed_and_no_secret(hass, entry, panel, tmp_path):
    hub = entry.runtime_data
    await hub.async_set_trace(True)
    await hub.session.close()
    hub._lower_link(immediate=True)
    await until(lambda: hub.connects == 2, passes=800)
    await hub.async_open(hub.config.doors[0])
    hub.satellite.turns = [{"at": "2026-11-29T10:00:00+00:00", "who": "visitor", "text": "Mein Name ist Hase."}]

    await hass.services.async_call("button", "press", {"entity_id": _entity(hass, "button", "_debug_bundle")}, blocking=True)

    bundles = list((tmp_path / "comelit_vip" / "debug").glob("bundle-*.zip"))
    assert len(bundles) == 1
    with zipfile.ZipFile(io.BytesIO(Path(bundles[0]).read_bytes())) as bundle:  # noqa: ASYNC240
        files = {name: bundle.read(name).decode() for name in bundle.namelist()}
    assert set(files) == {"diagnostics.json", "history.json", "trace.log"}
    everything = "\n".join(files.values())
    for secret in (TOKEN, "hunter2", "cloud-user-17", UNIQUE_ID, "Mein Name ist Hase"):
        assert secret not in everything, secret
    assert '"door_presses"' in files["history.json"] and "Entrance lock" in files["history.json"]
    assert '"link_events"' in files["history.json"] and "closed" not in files["history.json"]
    assert '"characters": 19' in files["history.json"]  # a turn is its length, not its words
    assert "message=access" in files["trace.log"]
    assert ENTRANCE in files["diagnostics.json"]


async def test_diagnostics_carry_the_history(hass, entry):
    report = await async_get_config_entry_diagnostics(hass, entry)

    assert report["history"]["link_events"][0]["event"] == "connected"
    assert report["logging"]["level"] == "info"
    assert TOKEN not in str(report) and "hunter2" not in str(report)


async def _no_discovery(host: str, **kwargs) -> None:
    return None
