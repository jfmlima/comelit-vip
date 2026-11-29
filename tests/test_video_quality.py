"""Only video that decodes is passed on: one stream, from a key frame, and not the rest of a group after a loss."""

from __future__ import annotations

import pytest

from custom_components.comelit_vip.viper.h264 import VideoGate, nal_units, parse_sps, starts_key_frame
from custom_components.comelit_vip.viper.rtp import RtpPacket
from custom_components.comelit_vip.viper.rtsp import RtspRelay, _Client

SPS = bytes.fromhex("6742c00cd90141fb011000000300100000030180f142a480")  # x264, baseline, 320x240
SPS_FIELDS = bytes.fromhex("67640016acd940a07b6022000003000200000300303e28532c")  # high, 640x480 interlaced
PPS = bytes.fromhex("68cb83cb20")
IDR = b"\x65" + b"\x88" * 20
SLICE = b"\x41" + b"\x9a" * 20


def _fu(unit: bytes, size: int = 8) -> list[bytes]:
    """Split one NAL unit into FU-A fragments."""
    body, parts = unit[1:], []
    chunks = [body[i : i + size] for i in range(0, len(body), size)]
    for index, chunk in enumerate(chunks):
        flags = (0x80 if index == 0 else 0) | (0x40 if index == len(chunks) - 1 else 0)
        parts.append(bytes(((unit[0] & 0xE0) | 28, flags | (unit[0] & 0x1F))) + chunk)
    return parts


def _stap(*units: bytes) -> bytes:
    return bytes((24,)) + b"".join(len(unit).to_bytes(2, "big") + unit for unit in units)


class _Feed:
    """Numbers packets the way a sender does, and remembers what the gate let through."""

    def __init__(self, gate: VideoGate, ssrc: int = 0xAAAA, handle: int = 0x7477) -> None:
        self.gate, self.ssrc, self.handle, self.sequence, self.now, self.out = gate, ssrc, handle, 100, 0.0, []

    def send(self, payload: bytes, *, marker: bool = False, lose: bool = False, sequence: int | None = None) -> bool:
        number = self.sequence if sequence is None else sequence
        if sequence is None:
            self.sequence = (self.sequence + 1) & 0xFFFF
        self.now += 0.01
        if lose:
            return False
        packet = RtpPacket(marker, 99, number, 0, self.ssrc, payload)
        passed = self.gate.accept(packet, self.handle, self.now)
        if passed:
            self.out.append(payload)
        return passed

    def picture(self, unit: bytes, **kwargs) -> None:
        parts = _fu(unit)
        for index, part in enumerate(parts):
            self.send(part, marker=index == len(parts) - 1, **kwargs)


# ------------------------------------------------------------------ packets
def test_packet_formats_are_told_apart():
    assert nal_units(IDR) == [(5, True, IDR)]
    assert [(kind, first) for kind, first, _ in (nal_units(p)[0] for p in _fu(IDR))] == [
        (5, True),
        (5, False),
        (5, False),
    ]
    assert [kind for kind, _first, _unit in nal_units(_stap(SPS, PPS, IDR))] == [7, 8, 5]
    assert starts_key_frame(_stap(SPS, PPS)) and starts_key_frame(_fu(IDR)[0]) and starts_key_frame(SPS)
    assert not starts_key_frame(_fu(IDR)[1]) and not starts_key_frame(SLICE) and not starts_key_frame(PPS)
    assert nal_units(b"") == [] and nal_units(bytes((28,))) == [] and nal_units(bytes((24, 0, 9, 1))) == []


def test_sps_tells_the_picture():
    assert parse_sps(SPS) == {"profile": "baseline", "level": 1.2, "width": 320, "height": 240, "fields": False}
    assert parse_sps(SPS_FIELDS) == {"profile": "high", "level": 2.2, "width": 640, "height": 480, "fields": True}
    assert parse_sps(b"\x67\x42") is None


# --------------------------------------------------------------------- gate
def test_nothing_passes_before_a_key_frame():
    feed = _Feed(VideoGate())

    feed.picture(SLICE)
    feed.picture(SLICE)
    feed.send(SPS)
    feed.send(PPS)
    feed.picture(IDR)
    feed.picture(SLICE)

    assert feed.out[0] == SPS and feed.out[1] == PPS
    assert feed.gate.dropped_waiting == 2 * len(_fu(SLICE))
    assert feed.gate.info["width"] == 320 and feed.gate.idrs == 1


def test_after_a_lost_packet_the_rest_of_the_group_is_held_back():
    """Passed on, those slices are the grey and coloured blocks. The next key frame is clean."""
    asked = []
    feed = _Feed(VideoGate(on_loss=lambda: asked.append(1)))
    feed.send(SPS)
    feed.send(PPS)
    feed.picture(IDR)
    feed.picture(SLICE)
    before = len(feed.out)

    feed.send(_fu(SLICE)[0], lose=True)  # one fragment never arrives
    for part in _fu(SLICE)[1:]:
        feed.send(part)
    feed.picture(SLICE)
    feed.picture(SLICE)

    assert len(feed.out) == before  # nothing of the broken group went on
    assert feed.gate.gaps == 1 and feed.gate.lost_packets == 1 and asked == [1]

    feed.picture(IDR)
    feed.picture(SLICE)

    assert len(feed.out) == before + len(_fu(IDR)) + len(_fu(SLICE))
    assert feed.gate.resyncs == 1


def test_a_packet_out_of_order_closes_the_gate_too():
    feed = _Feed(VideoGate())
    feed.send(SPS)
    feed.picture(IDR)
    parts = _fu(SLICE)

    feed.send(parts[1], sequence=feed.sequence + 1)  # the second fragment first
    feed.send(parts[0], sequence=feed.sequence)

    assert feed.out[-1] == _fu(IDR)[-1]
    assert feed.gate.gaps >= 1


def test_a_loss_inside_a_key_frame_waits_for_the_next_one():
    feed = _Feed(VideoGate())
    feed.send(SPS)
    parts = _fu(IDR)
    feed.send(parts[0])
    feed.send(parts[1], lose=True)
    feed.send(parts[2], marker=True)
    feed.picture(SLICE)

    assert feed.out == [SPS, parts[0]]


def test_a_second_stream_is_not_mixed_in():
    """Two encodings side by side, on two handles: shown together they are rubble."""
    gate = VideoGate()
    main, second = _Feed(gate, ssrc=0x1111, handle=0x7477), _Feed(gate, ssrc=0x2222, handle=0x7478)
    main.send(SPS)
    second.send(SPS_FIELDS)
    for _ in range(3):
        main.picture(IDR)
        second.picture(IDR)
        main.picture(SLICE)
        second.picture(SLICE)

    assert second.out == []
    assert gate.other_stream > 0 and gate.gaps == 0
    assert gate.info["width"] == 320  # the parameters of the stream that is shown
    report = gate.report(main.now)
    assert len(report["sources"]) == 2 and report["packets_of_other_streams"] == gate.other_stream


def test_a_new_source_takes_over_when_the_old_one_is_gone():
    gate = VideoGate()
    old = _Feed(gate, ssrc=0x1111)
    old.send(SPS)
    old.picture(IDR)
    new = _Feed(gate, ssrc=0x2222)
    new.now = old.now + 5

    new.picture(SLICE)  # not at a key frame: still waiting
    new.send(SPS)
    new.picture(IDR)

    assert new.out[0] == SPS and gate.ssrc == 0x2222


def test_report_has_what_tells_loss_from_a_poor_source():
    feed = _Feed(VideoGate())
    for _ in range(4):
        feed.send(_stap(SPS, PPS))
        feed.picture(IDR)
        for _ in range(11):
            feed.picture(SLICE)
            feed.now += 0.08
    report = feed.gate.report(feed.now)

    assert (report["width"], report["height"], report["profile"], report["fields"]) == (320, 240, "baseline", False)
    assert report["key_frames"] == 4 and report["key_frame_interval_s"] > 0.9
    assert report["fps"] > 5 and report["kbps"] > 0
    assert report["sequence_gaps"] == 0 and report["dropped_until_key_frame"] == 0
    assert report["forwarded"] == report["packets"]


# -------------------------------------------------------------------- relay
class _Writer:
    def __init__(self) -> None:
        self.frames: list[bytes] = []
        self.transport = None

    def write(self, data: bytes) -> None:
        self.frames.append(data[16:])  # past the interleaving and the RTP header

    def close(self) -> None:
        return None

    def get_extra_info(self, name: str):
        return ("127.0.0.1", 1)


class _Episode:
    target = "SB900001"
    call = None

    class task:  # noqa: N801
        @staticmethod
        def done() -> bool:
            return False


async def _never(target=None):
    raise AssertionError("no call in this test")


def _relay_with(*clients: _Client) -> RtspRelay:
    relay = RtspRelay(_never, targets=("SB900001",))
    relay._episode = _Episode()
    relay._generation = 1
    for client in clients:
        client.playing = True
        relay._clients.add(client)
    return relay


def _video(payload: bytes, sequence: int = 1) -> RtpPacket:
    return RtpPacket(True, 99, sequence, 3000, 7, payload)


@pytest.mark.parametrize("first_packets", [[SPS, PPS], [_stap(SPS, PPS)]])
def test_a_viewer_who_joins_late_starts_at_a_key_frame_with_the_parameters(first_packets):
    early, late = _Client(_Writer(), "a"), _Client(_Writer(), "b")
    relay = _relay_with(early)
    for payload in [*first_packets, IDR, SLICE]:
        relay._remember_parameter_sets("SB900001", _video(payload))
        relay._fan_out(_video(payload))

    late.playing = True
    relay._clients.add(late)  # joins in the middle of the group
    relay._fan_out(_video(SLICE))
    relay._fan_out(_video(SLICE))
    assert late.writer.frames == [] and relay.waiting_for_key == 2

    relay._fan_out(_video(IDR))  # the panel sends the parameters only now and then
    relay._fan_out(_video(SLICE))

    assert late.writer.frames == [SPS, PPS, IDR, SLICE]
    assert early.writer.frames[-3:] == [SLICE, IDR, SLICE]  # the early one got everything, once


def test_parameter_sets_are_not_sent_twice():
    late = _Client(_Writer(), "b")
    relay = _relay_with()
    relay._sps["SB900001"], relay._pps["SB900001"] = SPS, PPS
    late.playing = True
    relay._clients.add(late)

    relay._fan_out(_video(_stap(SPS, PPS, IDR)))

    assert late.writer.frames == [_stap(SPS, PPS, IDR)]


def test_a_new_call_starts_every_viewer_at_a_key_frame_again():
    viewer = _Client(_Writer(), "a")
    relay = _relay_with(viewer)
    relay._fan_out(_video(IDR))
    relay._generation = 2  # the call was placed again

    relay._fan_out(_video(SLICE))
    relay._fan_out(_video(IDR))

    assert viewer.writer.frames == [IDR, IDR]
