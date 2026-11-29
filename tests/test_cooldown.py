"""After a call of our own: the panel's side of the teardown is finished, and the next call waits."""

from __future__ import annotations

import logging

import pytest
from fake_panel import ENTRANCE, until
from homeassistant.exceptions import HomeAssistantError
from test_live_switch import _entity, _turn
from test_live_view import on, panel  # noqa: F401

from custom_components.comelit_vip.viper.call import VideoCall
from custom_components.comelit_vip.viper.ctp import CAUSE_BUSY, FLAG_ACK, FLAG_DATA_FIN, FLAG_FIN, peer_connection_id


async def test_release_carries_the_fin_and_the_panels_last_frames_are_answered(hass, on, panel, caplog):  # noqa: F811
    """Without this a 6741W kept the call for a minute, and refused the next one as busy."""
    session = on.runtime_data.session
    panel.teardown_frames = True
    call = VideoCall(session, ENTRANCE)
    await call.open()
    connection = panel.call_connection
    panel.ack_log.clear()

    with caplog.at_level(logging.DEBUG):
        await call.close()
        await until(lambda: session.late_frames == 2 and len(panel.ack_log) >= 3)

    assert panel.release_flags == [FLAG_DATA_FIN]
    ours = peer_connection_id(connection)
    # The stop of the sound acknowledged; the panel's end of the call acknowledged and closed.
    answers = [(flags, conn) for flags, conn, _seq, _ack in panel.ack_log]
    assert answers[-3:] == [(FLAG_ACK, ours), (FLAG_ACK, ours), (FLAG_FIN, ours)]
    assert "unknown connection" not in caplog.text
    assert on.runtime_data.history()["unsolicited"]["frames_on_released_calls"] == 2


async def test_on_again_at_once_is_refused_in_words_and_places_no_call(hass, on, panel):  # noqa: F811
    hub = on.runtime_data
    hub.call_cooldown = 20
    hass.config.language = "de"
    await _turn(hass, "on")
    await panel.push_video(b"\x65picture", payload_type=99)
    await _turn(hass, "off")
    await until(lambda: panel.call_releases == [0])

    with pytest.raises(HomeAssistantError, match=r"Anlage noch belegt, wieder möglich in \d+ s"):
        await _turn(hass, "on")

    assert panel.calls == 1  # nothing went to the panel
    assert hub.relay.guard.trips == 0
    switch = hass.states.get(_entity(hass, "switch", "live_view"))
    assert switch.state == "off" and 15 <= switch.attributes["cooldown_seconds"] <= 20
    assert switch.attributes["cooldown_until"]
    assert hass.states.get(_entity(hass, "sensor", "cooldown_ends")).state not in ("unknown", "unavailable")


async def test_after_the_pause_the_next_call_goes_out(hass, on, panel):  # noqa: F811
    hub = on.runtime_data
    hub.call_cooldown = 0.2
    await _turn(hass, "on")
    await _turn(hass, "off")
    await until(lambda: panel.call_releases == [0])
    await until(lambda: hub.cooldown_ends is None, passes=800)

    await _turn(hass, "on")

    assert panel.calls == 2
    assert hass.states.get(_entity(hass, "switch", "live_view")).attributes["cooldown_until"] is None
    await _turn(hass, "off")


async def test_busy_right_after_our_own_call_is_no_strike(hass, on, panel):  # noqa: F811
    """The panel is still ending the call before: wait again, do not trip the bus guard."""
    hub = on.runtime_data
    hub.call_cooldown = 0.05
    await _turn(hass, "on")
    await panel.push_video(b"\x65picture", payload_type=99)
    await _turn(hass, "off")
    await until(lambda: panel.call_releases == [0] and hub.cooldown_ends is None, passes=800)
    panel.refuse_call_cause = CAUSE_BUSY
    hub.call_cooldown = 20

    with pytest.raises(HomeAssistantError, match="busy"):
        await _turn(hass, "on")

    assert hub.relay.guard.trips == 0
    assert hub.cooldown_ends is not None  # and it waits again
    assert panel.call_releases == [0], "the refusal is answered with a FIN, not with a release of our own"

    # Long after any call of ours, busy is somebody else's call: that counts.
    hub._teardown_until = hub._cooldown_until = 0.0
    with pytest.raises(HomeAssistantError, match="busy"):
        await _turn(hass, "on")
    assert hub.relay.guard.trips == 1


async def test_a_late_frame_puts_the_next_call_off(hass, on, panel):  # noqa: F811
    hub = on.runtime_data
    hub.call_cooldown = 0.05
    panel.teardown_frames = True
    await _turn(hass, "on")
    await panel.push_video(b"\x65picture", payload_type=99)

    await _turn(hass, "off")
    await until(lambda: hub.session.late_frames == 2)

    left = hub._cooldown_until - hass.loop.time()
    assert 4 < left <= 5  # not the 0.05 s of the option: the panel is still at it


async def test_refused_viewers_are_logged_once_a_minute(hass, on, panel, caplog):  # noqa: F811
    """A card that is refused tries again every second."""
    from custom_components.comelit_vip.viper.rtsp import RelayBusyError

    relay = on.runtime_data.relay

    async def refuse(target):
        raise RelayBusyError("bus guard: tripped")

    relay._ensure_call = refuse

    class _Writer:
        def write(self, data):
            pass

        async def drain(self):
            pass

    with caplog.at_level(logging.DEBUG, logger="custom_components.comelit_vip.rtsp"):
        for _ in range(5):
            assert not await relay._try_call(_Writer(), "1", ENTRANCE)

    lines = [record for record in caplog.records if "refusing an RTSP client" in record.getMessage()]
    assert [record.levelno for record in lines] == [logging.INFO] + [logging.DEBUG] * 4
