"""The long debug capture: hourly files, a size limit, nothing secret, and an end."""

from __future__ import annotations

import gzip
import json
import logging
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fake_panel import ENTRANCE, until
from test_live_switch import _entity
from test_live_view import on, panel  # noqa: F401

from custom_components.comelit_vip import debug
from custom_components.comelit_vip.capture import Capture
from custom_components.comelit_vip.viper.ctp import FLAG_DATA, build_ctp_packet
from custom_components.comelit_vip.viper.rtp import build_rtp_packet

TOKEN = "0123456789abcdef0123456789abcdef"
TOOL = Path(__file__).parent.parent / "tools" / "capture_summary.py"


def _records(folder: Path) -> list[dict]:
    lines = []
    for path in sorted(folder.glob("*/*.jsonl.gz")):
        with gzip.open(path, "rt", encoding="utf-8") as file:
            lines += [json.loads(line) for line in file]
    return lines


def _capture(tmp_path: Path) -> Capture:
    capture = Capture(tmp_path / "capture", [TOKEN])
    capture.active = True
    capture.min_free = 0
    capture.meta = lambda: {"our": "SB000006"}
    return capture


def test_one_file_an_hour_appended_to_and_read_back(tmp_path):
    capture = _capture(tmp_path)
    start = datetime(2026, 11, 29, 22, 59, tzinfo=UTC)
    capture.note("event", type="ring")
    capture.write(capture.take(), start)
    capture.note("event", type="call_ended")
    capture.write(capture.take(), start + timedelta(seconds=30))
    capture.note("event", type="ring")
    capture.write(capture.take(), start + timedelta(minutes=2))  # the next hour: the next file

    files = [f"{path.parent.name}/{path.name}" for path in capture.list_files()]
    assert files == ["2026-11-29/22.jsonl.gz", "2026-11-29/23.jsonl.gz"]
    kinds = [(record["k"], record.get("type")) for record in _records(capture.folder)]
    assert kinds == [("meta", None), ("event", "ring"), ("event", "call_ended"), ("event", "ring")]
    assert capture.files == len(files) and capture.size > 0
    assert capture.list_files(start + timedelta(hours=1)) == [capture.folder / "2026-11-29" / "23.jsonl.gz"]


def test_the_oldest_hours_go_when_the_limit_is_reached(tmp_path):
    capture = _capture(tmp_path)
    start = datetime(2026, 11, 28, 22, tzinfo=UTC)
    for hour in range(4):
        capture.note("log", msg=f"{hour} " + "".join(chr(33 + (index * 7 + hour) % 90) for index in range(4000)))
        capture.write(capture.take(), start + timedelta(hours=hour))
    assert capture.files == 4
    each = capture.size // 4

    capture.max_bytes = each * 2 + each // 2
    capture.write([], start + timedelta(hours=4))

    names = [f"{path.parent.name}/{path.name[:2]}" for path in capture.list_files()]
    assert names == ["2026-11-29/00", "2026-11-29/01"]
    assert not (capture.folder / "2026-11-28").exists()  # the emptied day is gone too
    assert capture.size <= capture.max_bytes


def test_it_pauses_when_the_disk_is_nearly_full(tmp_path, monkeypatch):
    capture = _capture(tmp_path)
    capture.min_free = 5 * 1024**3
    monkeypatch.setattr("shutil.disk_usage", lambda path: type("Usage", (), {"free": 1024**3})())
    capture.note("event", type="ring")

    capture.write(capture.take())

    assert capture.report()["state"] == "paused" and "5 GB" in capture.paused
    assert capture.list_files() == [] and capture.dropped == 2


def test_no_token_no_sound_no_picture_and_no_words(tmp_path):
    capture = _capture(tmp_path)
    sound = build_rtp_packet(payload_type=8, sequence=7, timestamp=1600, ssrc=0xCAFE, payload=b"\xd5SECRETSOUND" * 12)
    capture.frame("rx", 0x7477, sound, True, False)
    capture.frame("tx", 0x7475, json.dumps({"message": "access", "user-token": TOKEN}).encode(), False, False)
    capture.frame("tx", 0x7476, json.dumps({"message": "server-info", "note": TOKEN}).encode(), False, False)
    packet = build_ctp_packet(
        flags=FLAG_DATA, connection=b"\x12\x34", sequence=1, acknowledgement=2, body=bytes.fromhex("000e08"),
        source="SB000006", destination=ENTRANCE,
    )  # fmt: skip
    capture.frame("rx", 0x7474, packet, False, True)
    capture.note("event", type="transcript_segment", who="visitor", text="Ich bin der Paketbote")
    capture.note("log", src="link", msg=f"token {TOKEN}")
    capture.write(capture.take())

    raw = b"".join(gzip.decompress(path.read_bytes()) for path in capture.list_files()).decode()
    assert TOKEN not in raw and "SECRETSOUND" not in raw and "Paketbote" not in raw
    records = _records(capture.folder)
    media = next(record for record in records if record.get("ch") == "media")
    assert (media["pt"], media["seq"], media["ts"], media["ssrc"], media["len"]) == (8, 7, 1600, "0000cafe", len(sound))
    assert "hex" not in media
    ctp = next(record for record in records if record.get("ch") == "ctpp")
    assert ctp["op"] == "0x000e" and ctp["name"] == "release" and ctp["dst"] == ENTRANCE and ctp["conn"] == "1234"
    assert "cause 8" in ctp["what"] and ctp["hex"] == packet.hex()
    assert "withheld" in next(record for record in records if record.get("ch") == "json")["text"]

    # With the live transcript switched on the words are kept.
    capture.with_text = True
    capture.note("event", type="transcript_segment", who="visitor", text="Ich bin der Paketbote")
    capture.write(capture.take())
    assert "Paketbote" in gzip.decompress(capture.list_files()[-1].read_bytes()).decode()


def test_summary_counts_and_keeps_neighbours_out(tmp_path):
    capture = _capture(tmp_path)
    for destination in ("SB000006", "SB000009"):
        packet = build_ctp_packet(
            flags=FLAG_DATA, connection=b"\x12\x34", sequence=1, acknowledgement=2, body=bytes.fromhex("002d") + b"\x00" * 11,
            source=ENTRANCE, destination=destination,
        )  # fmt: skip
        capture.frame("rx", 0x7474, packet, False, True)
    capture.frame("rx", 0, bytes.fromhex("ab01030002000000aaaa"), False, False)
    capture.note("event", type="door_released", target="Entrance lock", ok=True, ms=500)
    capture.note("log", src="link", level="INFO", msg="disconnected: the panel closed the connection")
    capture.write(capture.take())

    run = [sys.executable, str(TOOL), str(capture.folder)]
    out = subprocess.run(run, capture_output=True, text=True, check=True).stdout

    assert "ctpp rx 0x002d open door: 2" in out
    assert "not addressed to us: 1" in out and "SB000009" not in out
    assert "door_released: 1" in out and "disconnected" in out
    assert "SB000009" in subprocess.run([*run, "--addresses"], capture_output=True, text=True, check=True).stdout


async def test_switch_records_everything_and_the_bundle_takes_it_along(hass, on, panel, tmp_path):  # noqa: F811
    hub = on.runtime_data
    hub.capture.folder = tmp_path / "capture"
    hub.capture.min_free = 0
    hub.record_path = str(tmp_path / "media")
    hass.config.allowlist_external_dirs = {str(tmp_path)}
    switch = _entity(hass, "switch", "debug_capture_switch")
    link = logging.getLogger("custom_components.comelit_vip.link")
    before = link.level

    await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
    assert hass.states.get(switch).state == "on" and hub.capture.until > hub.now() + timedelta(hours=23)
    assert link.level == logging.DEBUG and not link.propagate
    await hub.session.refresh_registration()
    await hub.async_open(hub.config.doors[0])
    path = await hub.async_debug_bundle({"diagnostics": True})

    records = _records(hub.capture.folder)
    assert {"meta", "frame", "event", "log"} <= {record["k"] for record in records}
    assert any(record.get("ch") == "ctpp" and record["dir"] == "tx" for record in records)
    assert any(record.get("type") == "door_released" for record in records)
    import zipfile

    with zipfile.ZipFile(path) as bundle:
        assert any(name.startswith("capture/") and name.endswith(".jsonl.gz") for name in bundle.namelist())
    size = hass.states.get(_entity(hass, "sensor", "debug_capture"))
    assert float(size.state) >= 0 and size.attributes["state"] == "recording" and size.attributes["until"]

    await hass.services.async_call("switch", "turn_off", {"entity_id": switch}, blocking=True)
    assert hass.states.get(switch).state == "off" and hub.session.tap is None
    assert link.level == before and link.propagate
    assert debug._capturing == []


async def test_it_ends_by_itself_and_goes_on_after_a_restart(hass, on, panel, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr("custom_components.comelit_vip.hub.FLUSH_SECONDS", 0.05)
    hub = on.runtime_data
    hub.capture.folder = tmp_path / "capture"
    hub.capture.min_free = 0

    # The option set to days is a command to start; kept in the history for the restart.
    hub.capture_days = 2
    await hub.async_sync_capture()
    assert hub.capture.active and hub._history()["capture"]["days"] == 2
    until_before = hub.capture.until

    # A restart: the same days, the stored end. It goes on, and does not start anew.
    hub._capture_stop()
    await hub.async_sync_capture()
    assert hub.capture.active and hub.capture.until == until_before

    # Its time is up.
    hub.capture.until = hub.now() + timedelta(seconds=0.1)
    await until(lambda: not hub.capture.active, passes=800)
    assert hub._capture_run["until"] is None and hub.session.tap is None

    # And the option back at 0 stops one that runs.
    await hub.async_set_capture(True)
    hub.capture_days = 0
    await hub.async_sync_capture()
    assert not hub.capture.active
