import json
from datetime import datetime, timezone

import pytest

from gps_time import (GPS_UTC_LEAP_SECONDS, PROGRAM_EPOCH_UNIX, SECONDS_PER_WEEK, gps_to_unix,
                      resolve_week)

TOW = 142107
TRUE = datetime(2026, 12, 28, 15, 28, 9, tzinfo=timezone.utc).timestamp()
HOUR, DAY, YEAR = 3600, 86400, 365 * 86400


def test_example_from_the_receiver():
    assert gps_to_unix(2451, TOW) == TRUE


@pytest.mark.parametrize("error", [-6 * DAY, -10 * HOUR, 0, 10 * HOUR])
def test_week_from_a_reference_that_is_off(error):
    assert resolve_week(TOW, TRUE + error) == TRUE


def test_turn_of_the_week():
    start = gps_to_unix(2452, 0)
    assert resolve_week(SECONDS_PER_WEEK - 1, start) == start - 1
    assert resolve_week(0, start - 1) == start
    assert start == datetime(2027, 1, 3, tzinfo=timezone.utc).timestamp() - GPS_UTC_LEAP_SECONDS


def test_network_time_settles_the_week(make_clock):
    clock, _ = make_clock(TRUE + 0.2, synced=True)
    info = clock.resolve(TOW)
    assert info["utc"] == "2026-12-28T15:28:09Z"
    assert (info["week_source"], info["trusted"]) == ("network", True)
    assert info["clock_minus_gps_s"] == pytest.approx(0.2)


@pytest.mark.parametrize("error", [-20 * YEAR, -5 * HOUR, 5 * HOUR])
def test_wrong_computer_clock_without_network(make_clock, error):
    make_clock(TRUE - DAY, synced=True)[0].resolve(TOW - DAY)  # yesterday, with network
    info = make_clock(TRUE + error)[0].resolve(TOW)
    assert info["utc"] == "2026-12-28T15:28:09Z"
    assert (info["week_source"], info["trusted"]) == ("last known", True)
    assert info["clock_minus_gps_s"] == error


def test_first_start_without_any_reference(make_clock):
    clock, _ = make_clock(0)
    info = clock.resolve(TOW)
    assert info["utc"] == "2026-12-28T15:28:09Z"
    assert info["trusted"] is False
    assert not clock.state_file.exists()


def test_clock_years_ahead_is_not_remembered(make_clock):
    make_clock(TRUE, synced=True)[0].resolve(TOW)
    assert make_clock(TRUE + 10 * YEAR)[0].resolve(TOW + 5)["trusted"] is False
    # Later the clock is right again: the good time from before still counts.
    assert make_clock(0)[0].resolve(TOW + 60)["utc"] == "2026-12-28T15:29:09Z"


def test_weeks_count_on_while_running_without_network(make_clock):
    clock, fake = make_clock(0)
    expected, tow = TRUE, TOW
    for _ in range(20 * 4):  # 20 days, a set every 6 hours
        assert datetime.fromisoformat(clock.resolve(tow)["utc"]).timestamp() == expected
        fake.advance(6 * HOUR)
        expected += 6 * HOUR
        tow = (tow + 6 * HOUR) % SECONDS_PER_WEEK


def test_receiver_week_wins_and_leap_seconds_count(make_clock):
    info = make_clock(0)[0].resolve(TOW + 0.25, week=2451)
    assert info["utc"].startswith("2026-12-28T15:28:09.25")
    assert info["week_source"] == "receiver"


def test_impossible_receiver_week_is_ignored(make_clock):
    info = make_clock(TRUE, synced=True)[0].resolve(TOW, week=403)  # 2451 after a 1024-week rollover
    assert (info["utc"], info["week_source"]) == ("2026-12-28T15:28:09Z", "network")


@pytest.mark.parametrize("tow", [None, -1, SECONDS_PER_WEEK, float("nan")])
def test_no_valid_time_of_week(make_clock, tow):
    info = make_clock(TRUE, synced=True)[0].resolve(tow)
    assert info["utc"] is None and info["week_source"] is None


def test_time_of_week_that_stands_still(make_clock):
    clock, fake = make_clock(TRUE, synced=True)
    assert clock.resolve(TOW)["utc"]
    fake.advance(10)
    assert clock.resolve(TOW)["utc"] is None
    assert clock.resolve(TOW + 10)["utc"]


def test_saved_every_ten_minutes(make_clock):
    clock, fake = make_clock(TRUE, synced=True)

    def saved():
        return json.loads(clock.state_file.read_text())["unix"]

    clock.resolve(TOW)
    fake.advance(300)
    clock.resolve(TOW + 300)
    assert saved() == TRUE
    fake.advance(301)
    clock.resolve(TOW + 601)
    assert saved() == TRUE + 601


def test_program_epoch():
    assert PROGRAM_EPOCH_UNIX == datetime(2026, 12, 28, tzinfo=timezone.utc).timestamp()


# --- What gpsd gets ---

SET = b"$MCODE1/2,45.10000000,-76.20000000,61.114,0,2.957,142107,5,0.02\r\n$MCODE2/2,9\r\n"


def fields(sentence):
    return sentence.split("*")[0].split(",")


def test_sentences_carry_gps_time_in_utc(make_converter):
    converter = make_converter(unix=TRUE - 5 * HOUR)  # the computer's clock is off by hours
    converter._receive(SET)
    gga, rmc = map(fields, converter.sent)
    assert gga[1] == rmc[1] == "152809.00"
    assert rmc[9] == "281226"


def test_no_time_of_week_leaves_time_empty(make_converter):
    converter = make_converter()
    converter._publish("", {"lat": 45.1, "lon": -76.2, "alt": 61.1, "speed_ms": 0}, converter.clock.resolve(None))
    gga, rmc = map(fields, converter.sent)
    assert gga[1] == rmc[1] == rmc[9] == ""


def test_gps_print_time(make_converter):
    converter = make_converter("gps_print", unix=0, synced=False)
    converter._receive(b"[GPS TIME] week=2451 tow=142107.00 gps_sec=1\n"
                       b"ZED Alt: 61.1 Lat: 45.1 Lon: -76.2 HDOP: 0.9 Fix:2 SV:12\n")
    assert fields(converter.sent[1])[9] + fields(converter.sent[1])[1] == "281226152809.00"


def test_manual_position_uses_labelled_utc(make_converter):
    converter = make_converter(unix=TRUE)
    info = converter.clock.computer_time()
    converter._publish("manual position", {"lat": 45.1, "lon": -76.2, "alt": 61.1}, info)
    assert info["source"] == "computer clock"
    assert fields(converter.sent[0])[1] == "152809.00"
    debug = json.loads(open(converter.debug_file).read())
    assert debug["time"]["source"] == "computer clock"


def test_api_reports_gps_time(monkeypatch):
    import gpsd_manager
    from storage import debug_file, write_json
    stream = gpsd_manager.GpsdStream()
    assert stream.snapshot()["gps_time"]["utc"] is None
    write_json(debug_file(), {"time": {"utc": "2026-12-28T15:28:09Z", "week_source": "last known"}})
    stream.network_synced = False
    shown = stream.snapshot()["gps_time"]
    assert (shown["utc"], shown["week_source"], shown["network_synced"]) == \
        ("2026-12-28T15:28:09Z", "last known", False)


@pytest.mark.parametrize("synced, chrony, expected", [
    (b"yes\n", b"C0000201,192.0.2.1,3,1798471689.0\n", True),
    (b"yes\n", b"47505300,GPS,1,1798471689.0\n", False),  # the clock follows this receiver
    (b"yes\n", None, True),  # no chrony
    (b"no\n", b"00000000,,0,0.0\n", False),
])
def test_network_time_is_not_gps_time(monkeypatch, synced, chrony, expected):
    import gps_time

    def run(cmd, **_):
        if cmd[0] == "timedatectl":
            return type("R", (), {"returncode": 0, "stdout": synced})
        if chrony is None:
            raise FileNotFoundError
        return type("R", (), {"returncode": 0, "stdout": chrony})

    monkeypatch.setattr(gps_time, "IS_WINDOWS", False)
    monkeypatch.setattr(gps_time.subprocess, "run", run)
    assert gps_time.network_time_synced() is expected
