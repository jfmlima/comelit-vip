"""What live use of 0.3.2 turned up: the options form, video requests and stats, speech timing, and small fixes."""

from __future__ import annotations

import logging
import struct
import warnings
import wave
from io import BytesIO

import pytest
from fake_panel import ENTRANCE, until
from homeassistant.const import CONF_HOST, CONF_TOKEN
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry
from test_live_switch import _turn
from test_live_view import on, panel  # noqa: F401
from test_video_quality import PPS, SLICE, _Feed, _fu, _stap

from custom_components.comelit_vip import quick_replies
from custom_components.comelit_vip.const import (
    CONF_QUICK_REPLIES,
    CONF_VIDEO_HD,
    CONF_VIDEO_SIZE,
    DEFAULT_QUICK_REPLIES,
    DOMAIN,
)
from custom_components.comelit_vip.speech import WavToAlaw
from custom_components.comelit_vip.viper.call import VideoCall, _video_settings
from custom_components.comelit_vip.viper.discovery import DeviceInfo
from custom_components.comelit_vip.viper.frames import MGMT_HANDLE
from custom_components.comelit_vip.viper.h264 import VideoGate, parse_sps


# ------------------------------------------------------------------ the options form
def _entry(**options) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="aa:bb:cc:dd:ee:01",
        data={CONF_HOST: "192.0.2.21", CONF_TOKEN: "a" * 32},
        options=options,
    )


async def _save_as_shown(hass, entry) -> dict:
    """Send the form back as a client does that only has its defaults: every field at the value shown."""
    form = await hass.config_entries.options.async_init(entry.entry_id)
    shown = {}
    for key in form["data_schema"].schema:
        if callable(getattr(key, "default", None)) and key.default() is not None:
            shown[str(key)] = key.default()
    result = await hass.config_entries.options.async_configure(form["flow_id"], shown)
    assert result["type"].value == "create_entry"
    return dict(result["data"])


async def test_saving_the_form_unchanged_keeps_every_option(hass):
    entry = _entry(**{CONF_QUICK_REPLIES: "Ich komme.\nBitte warten."})
    entry.add_to_hass(hass)
    first = await _save_as_shown(hass, entry)
    hass.config_entries.async_update_entry(entry, options=first)

    second = await _save_as_shown(hass, entry)

    assert first[CONF_QUICK_REPLIES] == "Ich komme.\nBitte warten.", "the quick replies were wiped by a save"
    assert second == first
    assert quick_replies(entry) == ["Ich komme.", "Bitte warten."]


async def test_quick_replies_are_read_as_text_or_as_a_list_and_a_dash_means_none(hass):
    for stored, wanted in (
        (["Ja.", " Nein. "], ["Ja.", "Nein."]),
        ("Ja.\n\nNein.", ["Ja.", "Nein."]),
        ("-", []),
        ("", []),
        (None, list(DEFAULT_QUICK_REPLIES)),
    ):
        entry = _entry(**({} if stored is None else {CONF_QUICK_REPLIES: stored}))
        assert quick_replies(entry) == wanted, stored
    entry = _entry(**{CONF_QUICK_REPLIES: ["Ja.", "Nein."]})
    entry.add_to_hass(hass)
    assert (await _save_as_shown(hass, entry))[CONF_QUICK_REPLIES] == "Ja.\nNein."


async def test_the_larger_picture_of_before_becomes_a_size(hass):
    entry = _entry(**{CONF_VIDEO_HD: True})
    entry.add_to_hass(hass)

    saved = await _save_as_shown(hass, entry)

    assert saved[CONF_VIDEO_SIZE] == "800x480" and CONF_VIDEO_HD not in saved


# ------------------------------------------------------------------ small fixes
async def test_no_deprecated_device_lookup(hass, on, panel):  # noqa: F811
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        on.runtime_data._remember()
    assert not [item for item in caught if "async_get_device" in str(item.message)]


async def test_new_device_lookup_gets_the_entry_id(hass, on, panel, monkeypatch):  # noqa: F811
    """Home Assistant 2026.11 added the lookup with a required ``config_entry_id``."""
    seen = []

    def by_identifier(self, identifier, config_entry_id):
        seen.append((identifier, config_entry_id))

    monkeypatch.setattr(dr.DeviceRegistry, "async_get_device_by_identifier", by_identifier, raising=False)
    hub = on.runtime_data
    # The fake panel answers no discovery, so give the hub the monitor it would have found.
    monkeypatch.setattr(hub, "device", DeviceInfo("SB000042", "00:00:00:00:00:01", "", "", "1.0", "", "0"))
    hub._remember()
    assert seen == [((DOMAIN, on.runtime_data.unique_id), on.entry_id)]


async def test_a_channel_the_panel_closes_is_acknowledged(hass, on, panel, caplog):  # noqa: F811
    """``ef010300 02000000 9b96``: close, length 2, handle 0x969b. Seen after a call was refused as busy."""
    session = on.runtime_data.session
    session._open_handles.add(0x969B)

    with caplog.at_level(logging.DEBUG, logger="custom_components.comelit_vip.link"):
        await panel._send(MGMT_HANDLE, bytes.fromhex("ef010300020000009b96"))
        await until(lambda: 0x969B not in session._open_handles)

    assert "unknown mgmt frame" not in caplog.text
    assert "the panel closed channel 0x969b" in caplog.text


async def test_traffic_nobody_asked_for_is_counted_without_addresses(hass, on, panel):  # noqa: F811
    session = on.runtime_data.session
    await panel.knock(0x002D)
    await until(lambda: session.unsolicited_counts.get("ctp_open") == 1)

    noted = on.runtime_data.history()["unsolicited"]
    assert noted["counts"] == {"ctp_open": 1}
    assert noted["recent"][0]["what"].startswith("opcode 0x002d, flags 0xc0")
    assert "SB" not in str(noted)


# ------------------------------------------------------------------ video
def test_video_request_carries_size_rate_and_frame_rate():
    assert _video_settings((320, 240), 0) == bytes.fromhex("ffff000000002003e0014001f0001000")
    block = _video_settings((640, 480), 1024, 25)
    assert struct.unpack("<HIHHHHH", block) == (0xFFFF, 1024, 800, 480, 640, 480, 25)


async def test_stats_say_what_was_asked_for_and_what_came(hass, on, panel):  # noqa: F811
    session = on.runtime_data.session
    call = VideoCall(session, ENTRANCE, size=(800, 480), fps=25)
    assert (call.resolution, call.bitrate, call.fps) == ((800, 480), 1000, 25)
    call.gate.info = {"width": 640, "height": 240, "fields": False}

    report = call.video_report()

    assert report["requested"] == {"width": 800, "height": 480, "fps": 25, "rate": 1000}
    assert report["granted_as_requested"] is False and report["half_height_fields"] is True
    assert VideoCall(session, ENTRANCE, hd=True).resolution == (800, 480)
    assert VideoCall(session, ENTRANCE).video_report()["granted_as_requested"] is None


def _sps(width: int, height: int) -> bytes:
    """Write a baseline sequence parameter set for a picture size."""
    bits = ""

    def ue(value: int) -> str:
        code = bin(value + 1)[2:]
        return "0" * (len(code) - 1) + code

    bits += f"{66:08b}{0xC0:08b}{30:08b}" + ue(0) + ue(0) + ue(0) + ue(0) + ue(1) + "0"
    bits += ue(width // 16 - 1) + ue(height // 16 - 1) + "1" + "1" + "0" + "0" + "1"
    bits += "0" * (-len(bits) % 8)
    return b"\x67" + int(bits, 2).to_bytes(len(bits) // 8, "big")


def test_after_a_gap_a_key_frame_in_several_slices_opens_the_stream_again():
    """640x240 at 1 Mbit/s: a picture is many packets, a key frame may be several slices.

    Live, one gap held back 266 packets. That is one key frame interval of
    2.7 s at about 100 packets a second, not 17 s.
    """
    sps = _sps(640, 240)
    assert parse_sps(sps)["width"] == 640 and parse_sps(sps)["height"] == 240
    first, later = b"\x65\x88" + b"\x11" * 40, b"\x65\x08" + b"\x22" * 40  # first macroblock 0, then a later one
    feed = _Feed(VideoGate())

    def group(lose_in: int | None = None) -> None:
        feed.send(_stap(sps, PPS))
        for part in _fu(first) + _fu(later):
            feed.send(part)
        feed.send(_fu(later)[-1], marker=True)
        for number in range(40):
            for index, part in enumerate(_fu(SLICE * 3)):
                feed.send(part, marker=index == len(_fu(SLICE * 3)) - 1, lose=number == lose_in and index == 2)
            feed.now += 0.06

    group()
    group(lose_in=5)
    held_back = feed.gate.dropped_waiting
    passed = len(feed.out)
    group()
    report = feed.gate.report(feed.now)

    assert report["width"] == 640 and report["height"] == 240
    assert report["sequence_gaps"] == 1 and held_back > 100
    assert feed.gate.dropped_waiting == held_back, "nothing more is held back once the key frame came"
    assert len(feed.out) - passed == 1 + len(_fu(first)) + len(_fu(later)) + 1 + 40 * len(_fu(SLICE * 3))
    assert report["key_frames"] == 3, "one a picture, however many slices"
    # From the loss to the next key frame, on the clock of this feed: the rest of the group.
    assert 3 < report["withheld_after_loss_s"] < 6
    assert report["key_frame_interval_s"] > 2


# ------------------------------------------------------------------ speech
def _wav(rate: int, samples: list[int], channels: int = 1) -> bytes:
    buffer = BytesIO()
    with wave.open(buffer, "wb") as file:
        file.setnchannels(channels)
        file.setsampwidth(2)
        file.setframerate(rate)
        file.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return buffer.getvalue()


def test_speech_is_converted_while_it_arrives():
    data = _wav(16000, [8000, -8000] * 1600)  # 0.2 s
    converter = WavToAlaw()
    out = [converter.feed(data[start : start + 700]) for start in range(0, len(data), 700)]

    assert out[0], "the first piece gives sound already"
    assert 1590 <= len(b"".join(out)) <= 1600  # 0.2 s at 8 kHz, a byte a sample
    assert converter.rate == 16000


def test_loud_is_turned_down_not_cut_off():
    import audioop

    loud = WavToAlaw(gain=2.0).feed(_wav(8000, [20000, -20000] * 800))
    quiet = WavToAlaw(gain=2.0).feed(_wav(8000, [2000, -2000] * 800))

    assert audioop.max(audioop.alaw2lin(loud, 2), 2) <= 0.92 * 32767
    assert 3600 <= audioop.max(audioop.alaw2lin(quiet, 2), 2) <= 4400  # twice as loud


def test_what_is_not_wav_is_left_to_ffmpeg():
    converter = WavToAlaw()
    with pytest.raises(ValueError, match="not a WAV"):
        converter.feed(b"ID3\x04" + b"\x00" * 60)
    assert len(converter.buffer) == 64
    assert WavToAlaw().feed(b"reply") == b""  # too short to tell


async def test_live_view_stats_have_the_first_frame_times_and_the_nudges(hass, on, panel, monkeypatch):  # noqa: F811
    monkeypatch.setattr("custom_components.comelit_vip.viper.call.AUDIO_NUDGES", ((0.05, False), (0.05, True)))
    hub = on.runtime_data
    await _turn(hass, "on")
    await until(lambda: hub.last_call is not None and hub.last_call.audio_nudges == 2, passes=800)
    # Asked for again: the audio request alone, then with the voice status.
    await until(lambda: len(panel.voice_statuses) == 2)  # the panel reads them a moment after they were sent
    assert [flag for _address, flag in panel.voice_statuses] == [1, 1]
    await panel.push_video(b"\x65picture", payload_type=99)
    await panel.push_audio()
    await until(lambda: hub.last_call.first_audio_at is not None)
    await _turn(hass, "off")

    last = hub.live_log[-1]
    assert last["audio_nudges"] == 2 and last["first_video_ms"] >= 0 and last["first_audio_ms"] >= last["first_video_ms"]
    latency = hub.latency_report()
    assert latency["live_view_first_audio"]["count"] == 1 and latency["live_view_first_video"]["p50"] == last["first_video_ms"]
