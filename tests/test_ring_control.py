"""Taking part in a ring: answer, release the door inside the call, hang up. Never by itself."""

from __future__ import annotations

import asyncio
import logging

import pytest
from fake_panel import ENTRANCE, FakePanel, until
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.comelit_vip.const import CONF_RTSP_PORT, CONF_TOKEN, DOMAIN
from custom_components.comelit_vip.viper.ctp import FLAG_ACK, peer_connection_id
from custom_components.comelit_vip.viper.models import Actuator
from custom_components.comelit_vip.viper.session import ViperError, ViperSession

UNIQUE_ID = "aa:bb:cc:dd:ee:ff"
DOOR = f"door_0_{ENTRANCE}_1"


@pytest.fixture
async def panel(socket_enabled, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.hub.async_discover", _no_discovery)
    monkeypatch.setattr("custom_components.comelit_vip.hub.IN_RING_HANGUP_DELAY", 0.05)
    monkeypatch.setattr("custom_components.comelit_vip.viper.session.IN_CALL_OPEN_WAIT", 0.05)
    monkeypatch.setattr("custom_components.comelit_vip.viper.session.ANSWER_CONFIRM_TIMEOUT", 0.3)
    panel = FakePanel()
    await panel.start()
    try:
        yield panel
    finally:
        await panel.stop()


@pytest.fixture
async def session(panel):
    session = ViperSession(panel.host, panel.port)
    await session.connect()
    await session.authenticate("t" * 32)
    await session.get_configuration()
    await session.start_ctp()
    try:
        yield session
    finally:
        await session.close()


async def _ringing(session: ViperSession, panel: FakePanel, **ring):
    await panel.ring(**ring)
    await until(lambda: session.inbound_call() is not None)
    return session.inbound_call()


# ---------------------------------------------------------------- the session
async def test_a_ring_is_never_answered_by_itself(session, panel):
    await _ringing(session, panel)
    await asyncio.sleep(0.2)

    assert not panel.echoed
    assert not panel.capabilities_received
    assert not panel.answered


async def test_first_sequence_number_is_the_invites_acknowledgement(session, panel):
    """Any other number is acknowledged and then dropped, so no answer would get through."""
    panel.ring_expected_sequence = 0x57
    call = await _ringing(session, panel)

    await session.handshake(call)
    await until(lambda: panel.capabilities_received)

    assert panel.echoed
    assert panel.out_of_order == 0
    assert not panel.answered  # a handshake is not an answer


async def test_answer(session, panel):
    call = await _ringing(session, panel)

    await session.answer(call)
    await until(lambda: call.tx_handle is not None)

    assert panel.answered
    assert call.confirmed.is_set()
    assert call.tx_handle == panel.tx_handle  # where the panel wants our sound
    assert panel.out_of_order == 0


async def test_hang_up_ends_the_call(session, panel):
    ended = []
    session.on_call_end = lambda event, cause: ended.append(cause)
    call = await _ringing(session, panel)
    await session.answer(call)

    await session.hang_up(call)
    await until(lambda: bool(ended))

    assert panel.hangups == 1
    assert ended == [0]
    assert session.inbound_call() is None


async def test_an_unanswered_ring_cannot_be_hung_up(session, panel):
    """The ring belongs to the other stations too, and the panel answers such a release with busy."""
    call = await _ringing(session, panel)

    with pytest.raises(ViperError, match="not been answered"):
        await session.hang_up(call)

    assert panel.hangups == 0


async def test_door_release_inside_the_answered_call(session, panel):
    call = await _ringing(session, panel)
    await session.answer(call)

    await session.open_door_in_call(call, ENTRANCE, 1)

    assert panel.opened_in_call == [(ENTRANCE, 1)]
    assert panel.opened == []


async def test_door_release_needs_the_answer(session, panel):
    call = await _ringing(session, panel)

    with pytest.raises(ViperError, match="no answered call"):
        await session.open_door_in_call(call, ENTRANCE, 1)


async def test_keep_alive_probe_is_acknowledged_without_using_a_number(session, panel):
    """A 6741W sends an empty data frame after 20 s of ringing, and repeats it until it is acknowledged."""
    connection = await panel.ring()
    await until(lambda: session.inbound_call() is not None)
    await until(lambda: panel.acks >= 2)  # the INVITE and the capabilities
    before = panel.ack_log[-1]
    panel.ack_log.clear()

    await panel.probe(connection)
    await until(lambda: bool(panel.ack_log))

    flags, conn, _sequence, acknowledgement = panel.ack_log[0]
    assert (flags, conn) == (FLAG_ACK, peer_connection_id(connection))
    assert acknowledgement == before[3]


# -------------------------------------------------------------------- the hub
@pytest.fixture
async def entry(hass, panel):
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
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def _entity(hass, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{UNIQUE_ID}_{key}")
    assert entity_id is not None, key
    return entity_id


async def _press(hass, key: str) -> None:
    await hass.services.async_call("button", "press", {"entity_id": _entity(hass, key)}, blocking=True)


async def test_door_press_during_a_ring_goes_through_the_call(hass, entry, panel):
    """Seen on a 6741W: a release on its own connection during a ring made the panel close the session."""
    hub = entry.runtime_data
    await _ringing(hub.session, panel)

    await _press(hass, DOOR)
    await until(lambda: panel.hangups == 1)

    assert panel.answered
    assert panel.opened_in_call == [(ENTRANCE, 1)]
    assert panel.opened == []  # nothing on a connection of its own
    assert panel.connections == 1  # and the session lived
    assert hub.disconnects == 0


async def test_door_press_in_a_call_we_answered_does_not_hang_up(hass, entry, panel):
    hub = entry.runtime_data
    await _ringing(hub.session, panel)
    await _press(hass, "answer")

    await _press(hass, DOOR)
    await asyncio.sleep(0.2)

    assert panel.opened_in_call == [(ENTRANCE, 1)]
    assert panel.hangups == 0

    await _press(hass, "hang_up")
    await until(lambda: panel.hangups == 1)


async def test_actuator_during_a_ring_is_refused_and_nothing_is_sent(hass, entry, panel):
    hub = entry.runtime_data
    await _ringing(hub.session, panel)

    with pytest.raises(ViperError, match=r"busy with a call \(ring\)"):
        await hub.async_open(Actuator(0, "Gate", "SBIO0255", 255, 1))

    assert panel.fired == []
    assert panel.connections == 1
    assert not panel.answered


async def test_door_press_during_a_floor_call_is_refused(hass, entry, panel):
    hub = entry.runtime_data
    await _ringing(hub.session, panel, tag=b"FF")

    with pytest.raises(HomeAssistantError, match="busy with a call"):
        await _press(hass, DOOR)

    assert panel.opened == [] and panel.opened_in_call == []
    assert not panel.answered
    assert panel.connections == 1


async def test_door_press_after_the_ring_uses_its_own_connection(hass, entry, panel):
    hub = entry.runtime_data
    connection = await panel.ring()
    await until(lambda: hub.session.inbound_call() is not None)
    await panel.release(connection)
    await until(lambda: hub.session.inbound_call() is None)

    await _press(hass, DOOR)

    assert panel.opened == [(ENTRANCE, 1)]
    assert not panel.answered


async def test_answer_and_hang_up_buttons(hass, entry, panel):
    with pytest.raises(HomeAssistantError, match="nobody is ringing"):
        await _press(hass, "answer")
    with pytest.raises(HomeAssistantError, match="no call to hang up"):
        await _press(hass, "hang_up")
    hub = entry.runtime_data
    await _ringing(hub.session, panel)
    with pytest.raises(HomeAssistantError, match="not been answered"):
        await _press(hass, "hang_up")

    await _press(hass, "answer")
    assert panel.answered

    await _press(hass, "hang_up")
    await until(lambda: panel.hangups == 1)


async def test_floor_call_is_not_answered(hass, entry, panel):
    await _ringing(entry.runtime_data.session, panel, tag=b"FF")

    with pytest.raises(HomeAssistantError, match="not a call from an entrance"):
        await _press(hass, "answer")

    assert not panel.answered


async def test_a_drop_is_logged_with_the_last_command(hass, entry, panel, caplog):
    hub = entry.runtime_data

    with caplog.at_level(logging.INFO, logger="custom_components.comelit_vip.hub"):
        await panel.drop()
        await until(lambda: hub.disconnects == 1)

    assert "Last command sent: " in caplog.text
    assert hub.last_command_before_drop.endswith("s before")
    assert "Call in progress: no" in caplog.text


async def _no_discovery(host: str, **kwargs) -> None:
    return None
