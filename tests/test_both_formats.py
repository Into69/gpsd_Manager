"""MCODE and GPS Print together. The numbers are invented, the format is the receiver's."""

import json

import pytest

import mcode_converter
from detect import _listen
from gps_time import SECONDS_PER_WEEK
from test_time import DAY, TOW, TRUE, fields

WEEK = 2452  # as the receiver sends it, one too high


def second(tow, week=WEEK, hae=61.1, level=95.7):
    text = f"$MCODE1/1,45.1,-76.2,{hae},0,2.9,{tow},5,0.02\r\n"
    if week is not None:
        text += (f"[GPS TIME] week={week} tow={tow}.000 gps_sec= lo=0xD0814FB0 hi=0x00000E00\r\n"
                 f"ZED Alt: {level}  Lat: 45.10000  Lon: -76.20000  HDOP: 0.71  Fix:1  SV:12\r\n")
    return text.encode()


def test_mcode_is_completed(make_converter):
    converter = make_converter(unix=0, synced=False)
    converter.clock.week_wait_s = 6
    converter._receive(second(TOW))
    gga, rmc = map(fields, converter.sent)
    assert (gga[1], gga[9], rmc[9]) == ("", "", "")  # neither is known yet
    assert gga[2] and gga[6] == "1"  # but the position is
    converter._receive(second(TOW + 1))
    gga, rmc = map(fields, converter.sent[2:])
    assert rmc[9] + rmc[1] == "281226152810.00"
    assert gga[8:13] == ["0.71", "95.7", "M", "-34.6", "M"]
    assert len(converter.sent) == 4  # GPS Print does not make sets of its own


def test_height_follows_only_the_same_second(make_converter):
    converter = make_converter()
    converter._receive(second(TOW) + second(TOW + 1).split(b"\r\n")[0] + b"\r\n")
    converter._receive(second(TOW + 5, level=300).split(b"\r\n", 1)[1])  # belongs to no MCODE set
    converter._receive(second(TOW + 6))
    assert fields(converter.sent[-2])[9] == "95.7"


def test_old_extras_are_not_repeated(make_converter):
    converter = make_converter()
    converter._receive(second(TOW) + second(TOW + 10, week=None))
    assert fields(converter.sent[-2])[8] == ""  # HDOP
    assert fields(converter.sent[-2])[9] == "95.7"  # the geoid stays where it is


def test_turn_of_the_week(make_converter):
    converter = make_converter(unix=0, synced=False)
    last = SECONDS_PER_WEEK - 1
    converter._receive(second(last) + second(0, WEEK + 1) + second(1, WEEK + 1))
    times = [fields(s)[9] + fields(s)[1] for s in converter.sent[1::2]]
    assert times[1:] == ["020127235942.00", "020127235943.00"]


def test_date_after_months_without_power(make_clock):
    clock, _ = make_clock(0)
    info = clock.resolve(TOW, WEEK + 30)
    assert info["utc"].startswith("2027-07-26T15:28:09") and info["trusted"]


def test_single_wrong_week_is_ignored(make_clock):
    clock, fake = make_clock(0)
    weeks = [WEEK, WEEK, WEEK + 8, None, WEEK]
    got = []
    for i, week in enumerate(weeks):
        got.append(clock.resolve(TOW + i, week)["utc"])
        fake.advance(1)
    assert got == [f"2026-12-28T15:28:{9 + i:02d}Z" for i in range(5)]


def test_wait_for_the_week_ends(make_clock):
    clock, fake = make_clock(TRUE)
    clock.week_wait_s = 6
    assert clock.resolve(TOW)["utc"] is None
    fake.advance(7)
    assert clock.resolve(TOW + 7)["week_source"] == "last known"


def test_other_firmware_is_learned_from_network_time(make_clock):
    clock, fake = make_clock(TRUE, synced=True)
    for i in range(12):
        assert clock.resolve(TOW + i, WEEK - 1)["week_source"] == "network"
        fake.advance(1)
    assert json.loads(clock.state_file.read_text())["week_error"] == 0
    later = make_clock(0)[0]  # after a restart without a network
    assert later.resolve(TOW + DAY, WEEK - 1)["utc"].startswith("2026-12-29T15:28:09")


def test_a_few_wrong_weeks_teach_nothing(make_clock):
    clock, fake = make_clock(TRUE, synced=True)
    for i in range(30):
        clock.resolve(TOW + i, WEEK - (i % 5 == 0))
        fake.advance(1)
    assert clock.week_error == 1


class Port:
    def __init__(self):
        self.written = []

    def write(self, data):
        self.written.append(data)

    def flush(self):
        pass

    def reset_input_buffer(self):
        pass


@pytest.fixture
def listening(make_converter, monkeypatch):
    now = [1000.0]
    fake = type("T", (), {"monotonic": staticmethod(lambda: now[0]), "time": staticmethod(lambda: TRUE),
                          "sleep": staticmethod(lambda s: None)})
    converter, port = make_converter(), Port()
    monkeypatch.setattr(mcode_converter, "time", fake)
    converter._start_listening(port)

    def run(seconds, *lines):
        for _ in range(seconds):
            now[0] += 1
            for line in lines:
                converter._note_message(line)
            converter._switch_on_missing(port)
        written, port.written = port.written, []
        return written
    return run


def test_nothing_is_sent_when_both_arrive(listening):
    assert listening(100, "$MCODE1/1,1,2", "[GPS TIME] week=2452 tow=1") == []


def test_only_the_missing_one_is_switched_on(listening):
    assert listening(5, "$MCODE1/1,1,2") == [b"gps print enable\r\n"]
    assert listening(5, "$MCODE1/1,1,2", "[GPS TIME] week=2452 tow=1") == []
    assert listening(9, "$MCODE1/1,1,2") == []  # a short gap
    assert listening(3, "$MCODE1/1,1,2") == [b"gps print enable\r\n"]


def test_flash_memory_is_spared(listening):
    """Each command makes the receiver erase a block of its flash memory."""
    assert len(listening(24 * 3600, "$MCODE1/1,1,2")) < 35


def test_search_prefers_mcode():
    class Both:
        in_waiting = 0
        parts = [second(TOW).split(b"\r\n", 1)[1], second(TOW + 1)]

        def read(self, _):
            return self.parts.pop(0) if self.parts else b""
    assert _listen(Both(), 0.2)[1] == "mcode"
