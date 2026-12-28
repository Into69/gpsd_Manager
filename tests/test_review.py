"""Faults found by the code review of version 1.0.0."""

import json
import os
import subprocess
import time

import pytest

import mcode_converter
from test_restart import CONVERTER, POSITION, FakePort, running, state, wait_for  # noqa: F401 (fixture)


# --- Clock ---

@pytest.mark.parametrize("chrony", [True, False])
def test_manual_position_does_not_feed_chrony(make_converter, monkeypatch, tmp_path, chrony):
    conf = tmp_path / "gpsd-manager.conf"
    if chrony:
        conf.touch()
    converter = make_converter()
    monkeypatch.setattr(converter, "CHRONY_GPS", conf)
    converter._publish("manual position", POSITION, converter._manual_time())
    gga, rmc = (s.split(",") for s in converter.sent)
    assert gga[2] == "4506.000000" and rmc[2] == "A"
    assert [bool(x) for x in (gga[1], rmc[1], rmc[9])] == [not chrony] * 3


# --- gpsd ---

def test_gpsd_is_set_up_when_a_retry_succeeds(gm, monkeypatch):
    converters = gm.boot()
    spawn, tries = type(converters)._spawn, []

    def fail_once(mode):
        tries.append(mode)
        return spawn(converters, mode) if len(tries) > 1 else (False, "port in use")

    monkeypatch.setattr(converters, "_spawn", fail_once)
    assert converters.set_manual_position(POSITION)[0] is False
    assert gm.gpsd.devices == ["/dev/ttyUSB7"]
    converters.start_supervisor()
    assert wait_for(lambda: gm.gpsd.devices == [CONVERTER])
    converters.shutdown()


@pytest.mark.parametrize("data_for, seen, restarts", [
    (None, False, 0),  # no data yet: cannot tell
    (2, False, 0),     # wait a little longer
    (20, False, 1),    # only another program is connected
    (20, True, 0),
])
def test_other_program_on_the_converters_port(gm, data_for, seen, restarts):
    gm.gpsd.devices = [CONVERTER]
    converters = gm.boot()
    converters.converter_state = {"clients": 1}
    converters._data_since = None if data_for is None else time.monotonic() - data_for
    if seen:
        gm.gps_stream._handle_message({"class": "TPV", "device": CONVERTER, "mode": 1})
    converters._gpsd_check_at = 0.0
    converters._check_gpsd_connected()
    assert gm.gpsd.restarts == restarts


def test_sudo_waiting_for_a_password(gm, monkeypatch):
    def run(cmd, **_):
        raise subprocess.TimeoutExpired(cmd, 5)
    gm.boot()
    monkeypatch.setattr(gm.subprocess, "run", run)
    ok, message = gm.manager._write_config(devices=[CONVERTER])
    assert not ok and "password" in message


def test_find_receivers_leaves_gpsds_own_finds_alone(gm, monkeypatch):
    gm.gpsd.devices = []
    monkeypatch.setattr(gm, "converter_manager", gm.boot())
    monkeypatch.setattr(gm.GpsdManager, "discover_devices",
                        lambda self: [{"path": "/dev/ttyACM0", "description": ""}])
    gm.gps_stream._handle_message({"class": "DEVICES", "devices": [{"path": "/dev/ttyACM0"}]})
    assert gm.find_receivers()["receivers"][0]["in_use"] == "gpsd"
    gm.gps_stream._handle_message({"class": "DEVICE", "path": "/dev/ttyACM0", "activated": 0})
    assert gm.gps_stream.devices == set()


# --- Settings ---

@pytest.mark.parametrize("speed", ["0", None, True, -1, float("nan")])
def test_bad_speed_is_refused(gm, speed):
    assert gm.boot().set_manual_position({**POSITION, "speed_ms": speed})[0] is False


def test_only_known_values_are_kept(gm):
    converters = gm.boot()
    assert converters.set_manual_position({**POSITION, "hdop": "x", "course": "y"})[0]
    assert gm.manager.manual_position == POSITION


@pytest.mark.parametrize("age, raw, wanted", [
    (5, "manual position", "manual"),
    (5, "$MCODE2/2,9", "serial"),
    (3600, "$MCODE2/2,9", None),  # stopped long before the update
    (None, None, None),
])
def test_update_goes_on_with_what_ran(gm, tmp_path, age, raw, wanted):
    old = tmp_path / "temp"
    (old / "mcode_converter_config.json").write_text(json.dumps({"serial_port": "COM9", "enabled": True}))
    (old / "manual_gps_position.json").write_text(json.dumps(POSITION))
    if age is not None:
        debug = old / "mcode_debug.json"
        debug.write_text(json.dumps({"raw_mcode": raw}))
        os.utime(debug, (time.time() - age,) * 2)
    assert gm.boot().wanted_mode() == wanted


def test_user_learns_that_settings_were_not_saved(gm, monkeypatch):
    converters = gm.boot()

    def full(*_):
        raise OSError("disk full")
    monkeypatch.setattr(gm, "write_json", full)
    ok, message = converters.start("COM7")
    assert not ok and "started" in message and "disk full" in message
    assert converters.get_status()["save_error"]


def test_no_port_before_the_first_choice(gm, monkeypatch):
    converters = gm.boot()
    monkeypatch.setattr(gm, "converter_manager", converters)
    assert gm.api_converter_config()["serial_port"] is None
    assert converters.start("")[0] is False
    assert converters.wanted_mode() is None


# --- Converter ---

def test_receiver_that_sends_something_else(running, monkeypatch):  # noqa: F811
    monkeypatch.setattr(FakePort, "read", lambda self, size: time.sleep(0.05) or b"status: idle\r\n")
    FakePort.plugged = True
    assert wait_for(lambda: state(running) == "unrecognised")
    assert wait_for(lambda: FakePort.commands.count(b"mcode atak enable\r\n") >= 2)


def test_file_that_cannot_be_written(make_converter, monkeypatch, capsys):
    def denied(*_):
        raise PermissionError("not yours")
    monkeypatch.setattr(mcode_converter.os, "replace", denied)
    converter = make_converter()
    for i in range(5):
        converter._receive(b"$MCODE1/1,45.1,-76.2,61.1,0,2.9,%d,5,0.02\n" % (142107 + i))
        converter._report("receiving")
    out = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len([x for x in out if "data" in x]) == 5  # the page does not need the file
    assert [x["file_error"] for x in out if "state" in x] == [None, "not yours"]


@pytest.mark.parametrize("change, words", [
    ({"state": "unrecognised"}, "baud rate"), ({"file_error": "x"}, "other programs"), ({"save_error": "x"}, "restart"),
])
def test_health_tells(change, words):
    from test_health import converter, gps
    from health import summarise
    assert words in summarise(converter(**change), gps(), "active", 0.5)["message"]
