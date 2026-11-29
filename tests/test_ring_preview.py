"""The preview of a ring: its first picture and a short clip, without answering. And the sound right after an answer."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fake_panel import ENTRANCE, FakePanel, until
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.comelit_vip.const import (
    BUS_EVENT,
    CONF_PREVIEW_CLIP_SECONDS,
    CONF_PREVIEW_ON_RING,
    CONF_RTSP_PORT,
    CONF_TOKEN,
    DOMAIN,
    RING_FILES_KEPT,
)
from custom_components.comelit_vip.diagnostics import async_get_config_entry_diagnostics
from custom_components.comelit_vip.hub import _prepare_folder, _read_jpeg

UNIQUE_ID = "aa:bb:cc:dd:ee:ff"
JPEG = b"\xff\xd8 the visitor \xff\xd9"


@pytest.fixture
async def panel(socket_enabled, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.hub.async_discover", _no_discovery)
    monkeypatch.setattr("custom_components.comelit_vip.hub.RING_SNAPSHOT_DELAY", 0.02)
    monkeypatch.setattr("custom_components.comelit_vip.viper.session.ANSWER_CONFIRM_TIMEOUT", 0.3)
    panel = FakePanel()
    await panel.start()
    try:
        yield panel
    finally:
        await panel.stop()


async def _setup(hass, panel, tmp_path, monkeypatch, **options):
    hass.config.media_dirs = {"local": str(tmp_path)}
    monkeypatch.setattr(hass.config, "is_allowed_path", lambda path: True)
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=UNIQUE_ID,
        data={CONF_HOST: panel.host, CONF_PORT: panel.port, CONF_TOKEN: "t" * 32},
        options={CONF_RTSP_PORT: 0, **options},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.fixture
async def entry(hass, panel, tmp_path, monkeypatch):
    entry = await _setup(hass, panel, tmp_path, monkeypatch)
    yield entry
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def _events(hass) -> list[dict]:
    seen: list[dict] = []

    @callback
    def _keep(event) -> None:
        seen.append(dict(event.data))

    hass.bus.async_listen(BUS_EVENT, _keep)
    return seen


def _fake_ffmpeg(hub, panel, *, clip_after: float = 0.1, hold: asyncio.Event | None = None):
    """Stand in for ffmpeg: write the still at once and the clip a moment later, as the real one does."""
    calls: list[list[str]] = []

    async def _run(args, *, timeout, capture):
        args = list(args)
        calls.append(args)
        await until(lambda: panel.media_handle is not None)
        await panel.push_video(b"\x65visitor", payload_type=99)
        await until(lambda: hub.last_call is not None and hub.last_call.frames > 0)  # no picture before a frame
        files = [Path(arg) for arg in args if arg.endswith((".jpg", ".mp4"))]
        files[0].write_bytes(JPEG)
        if hold is not None:
            await hold.wait()
        await asyncio.sleep(clip_after)
        for path in files[1:]:
            path.write_bytes(b"mp4")
        return 0, b"", b""

    hub._run_ffmpeg = _run
    return calls


class _Viewer:
    def __init__(self) -> None:
        self.playing = True
        self.gone = False
        self.backed_up = False
        self.needs_key = False
        self.generation = -1
        self.audio_channel = None
        self.writer = self

    def rtp_frame(self, packet, generation):
        return b""

    def write(self, data: bytes) -> None:
        return None

    def close(self) -> None:
        return None


async def test_ring_gives_a_picture_then_a_clip_without_answering(hass, entry, panel, tmp_path):
    hub = entry.runtime_data
    ffmpeg = _fake_ffmpeg(hub, panel)
    events = _events(hass)

    await panel.ring()
    await until(lambda: sum(event["type"] == "ring_preview" for event in events) == 2, passes=800)

    picture, clip = (event for event in events if event["type"] == "ring_preview")
    assert picture["stage"] == "picture"
    assert Path(picture["snapshot"]).parent == tmp_path / "comelit_vip"
    assert picture["snapshot_url"].startswith("/media/local/comelit_vip/ring-") and picture["snapshot_url"].endswith(".jpg")
    assert picture["snapshot_ms"] >= 0 and picture["first_frame_ms"] is not None
    assert clip["stage"] == "clip" and clip["video_url"].endswith(".mp4")
    assert clip["snapshot_url"] == picture["snapshot_url"]
    assert hub.snapshots[ENTRANCE] == JPEG
    # What phones play: H.264 baseline with the index in front, five seconds, no sound.
    args = ffmpeg[0]
    assert args[args.index("-profile:v") + 1] == "baseline"
    assert args[args.index("-movflags") + 1] == "+faststart"
    assert args[args.index("-t") + 1] == "5.0"
    assert "-an" in args
    # And it cost nothing: no answer, no call of our own, nothing on the bus guard.
    assert not panel.answered
    assert panel.calls == 0
    assert hub.relay.guard.calls == 0
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert {"snapshot_ms", "first_frame_ms", "clip_ms"} <= set(report["last_ring_timing"])
    # Every step of a ring, and what lets an automation time itself.
    steps = report["history"]["latency"]["last_ring"]
    assert {"ring_at", "preview_call_ms", "picture_event_ms", "clip_event_ms"} <= set(steps)
    assert steps["preview_call_ms"] <= steps["snapshot_ms"] <= steps["picture_event_ms"] <= steps["clip_event_ms"]
    assert picture["ring_at"] == steps["ring_at"] and picture["since_ring_ms"] >= picture["snapshot_ms"]


async def test_camera_still_is_the_visitor(hass, entry, panel):
    from homeassistant.components.camera import async_get_image

    hub = entry.runtime_data
    _fake_ffmpeg(hub, panel)
    camera = er.async_get(hass).async_get_entity_id("camera", DOMAIN, f"{UNIQUE_ID}_camera_{ENTRANCE}")

    await panel.ring()
    await until(lambda: ENTRANCE in hub.snapshots)

    assert (await async_get_image(hass, camera)).content == JPEG


async def test_no_clip_when_its_length_is_zero(hass, panel, tmp_path, monkeypatch):
    entry = await _setup(hass, panel, tmp_path, monkeypatch, **{CONF_PREVIEW_CLIP_SECONDS: 0})
    try:
        hub = entry.runtime_data
        ffmpeg = _fake_ffmpeg(hub, panel)
        events = _events(hass)

        await panel.ring()
        await until(lambda: any(event["type"] == "ring_preview" for event in events))
        await asyncio.sleep(0.3)

        assert [event["stage"] for event in events if event["type"] == "ring_preview"] == ["picture"]
        assert not any(arg.endswith(".mp4") for arg in ffmpeg[0])
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_preview_off_leaves_the_ring_alone(hass, panel, tmp_path, monkeypatch):
    entry = await _setup(hass, panel, tmp_path, monkeypatch, **{CONF_PREVIEW_ON_RING: False})
    try:
        hub = entry.runtime_data
        ffmpeg = _fake_ffmpeg(hub, panel)

        await panel.ring()
        await until(lambda: hub.session.inbound_call() is not None)
        await asyncio.sleep(0.3)

        assert ffmpeg == []
        assert not panel.echoed
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_floor_call_gets_no_preview(hass, entry, panel):
    ffmpeg = _fake_ffmpeg(entry.runtime_data, panel)

    await panel.ring(tag=b"FF")
    await asyncio.sleep(0.3)

    assert ffmpeg == []
    assert not panel.echoed


async def test_answer_during_the_preview_opens_the_sound_on_the_same_channels(hass, entry, panel):
    """Nothing is closed and set up again: the viewer stays, and the sound comes as soon as the panel sends it."""
    hub = entry.runtime_data
    hold = asyncio.Event()
    _fake_ffmpeg(hub, panel, hold=hold)
    viewer = _Viewer()
    hub.relay._clients.add(viewer)
    await panel.ring()
    await until(lambda: ENTRANCE in hub.snapshots)
    channels = list(panel.rtpc_handles)
    preview = hub.last_call

    await hub.async_answer()
    await until(lambda: panel.voice_on)
    await panel.push_audio()
    await until(lambda: "answer_to_audio_ms" in hub.ring_timing)

    assert hub.last_call is preview and preview.voice
    assert panel.rtpc_handles == channels  # no new channels
    assert not viewer.gone
    assert panel.voice_refused == 0 and panel.empty_data_frames == 0
    assert hub.ring_timing["answer_ms"] >= 0
    hold.set()
    await hub.async_hang_up()


async def test_no_sound_on_the_previews_channels_joins_again_on_fresh_ones(hass, entry, panel, monkeypatch):
    monkeypatch.setattr("custom_components.comelit_vip.hub.VOICE_FALLBACK", 0.2)
    hub = entry.runtime_data
    hold = asyncio.Event()
    _fake_ffmpeg(hub, panel, hold=hold)
    hub.relay._clients.add(_Viewer())
    await panel.ring()
    await until(lambda: ENTRANCE in hub.snapshots)
    channels = len(panel.rtpc_handles)
    preview = hub.last_call

    await hub.async_answer()
    await until(lambda: hub.last_call is not preview and hub.last_call.voice, passes=800)

    assert len(panel.rtpc_handles) == channels + 2
    hold.set()
    await hub.async_hang_up()


async def test_answered_call_waits_for_the_view_to_open(hass, entry, panel, monkeypatch):
    """The answer came from a notification. The view opens a few seconds later; the call must still be there."""
    monkeypatch.setattr("custom_components.comelit_vip.hub.RING_VIEW_GRACE", 0.05)
    monkeypatch.setattr("custom_components.comelit_vip.hub.ANSWER_VIEW_GRACE", 0.6)
    hub = entry.runtime_data
    _fake_ffmpeg(hub, panel)
    await panel.ring()
    await until(lambda: ENTRANCE in hub.snapshots)
    await hub.async_answer()

    await hub.relay.end_session()  # the preview's viewer is gone
    await asyncio.sleep(0.3)
    assert panel.hangups == 0

    await until(lambda: panel.hangups == 1, passes=800)  # nobody came


def test_old_ring_files_are_deleted(tmp_path):
    for number in range(RING_FILES_KEPT + 6):
        (tmp_path / f"ring-20261129-{number:06d}.jpg").write_bytes(JPEG)
    (tmp_path / "grab-keep.mp4").write_bytes(b"x")

    _prepare_folder(tmp_path)

    left = sorted(path.name for path in tmp_path.iterdir())
    assert len(left) == RING_FILES_KEPT + 1
    assert "grab-keep.mp4" in left
    assert "ring-20261129-000000.jpg" not in left


def test_half_written_picture_is_not_read(tmp_path):
    (tmp_path / "a.jpg").write_bytes(b"\xff\xd8 half")
    (tmp_path / "b.jpg").write_bytes(JPEG)

    assert _read_jpeg(tmp_path / "a.jpg") == b""
    assert _read_jpeg(tmp_path / "b.jpg") == JPEG
    assert _read_jpeg(tmp_path / "none.jpg") == b""


async def _no_discovery(host: str, **kwargs) -> None:
    return None
