"""Faults found by the review of version 1.0.1."""

import time

import pytest

from average import PositionAverage
from test_restart import POSITION, wait_for


@pytest.mark.parametrize("week", [10_000_000, 10 ** 400, 2452 + 1024])
def test_impossible_week(make_converter, week):
    converter = make_converter("gps_print", synced=False)
    converter._receive(f"[GPS TIME] week={week} tow=142107 gps_sec=1\n"
                       "ZED Alt: 61.1 Lat: 45.1 Lon: -76.2 HDOP: 0.9 Fix:2 SV:12\n".encode())
    rmc = converter.sent[1].split(",")
    assert (rmc[1], rmc[9]) == ("152809.00", "281226")


@pytest.fixture
def failing(gm, monkeypatch):
    """A converter manager whose gpsd restarts fail `failing.left` times."""
    restart = gm.GpsdManager.restart
    converters = gm.boot()
    converters.left = 1
    converters.tried = 0

    def flaky(self):
        converters.tried += 1
        if converters.left:
            converters.left -= 1
            return False, "temporary"
        return restart(self)

    monkeypatch.setattr(gm.GpsdManager, "restart", flaky)
    monkeypatch.setattr(type(converters), "SETUP_PAUSE_S", 0.01)
    return converters


def test_gpsd_setup_is_retried(gm, failing):
    gm.gpsd.state = "failed"
    assert failing.start("COM7")[0] is False
    failing.start_supervisor()
    assert wait_for(lambda: gm.gpsd.restarts == 1)
    failing.shutdown()
    assert not failing._gpsd_setup_due and failing.errors == []


def test_writing_the_configuration_is_retried(gm, monkeypatch):
    set_devices, calls = gm.GpsdManager.set_devices, []

    def flaky(self, devices):
        calls.append(devices)
        return set_devices(self, devices) if len(calls) > 1 else (False, "temporary")

    monkeypatch.setattr(gm.GpsdManager, "set_devices", flaky)
    converters = gm.boot()
    monkeypatch.setattr(converters, "SETUP_PAUSE_S", 0.01)
    assert converters.start("COM7")[0] is False
    converters.start_supervisor()
    assert wait_for(lambda: gm.gpsd.restarts == 1)
    converters.shutdown()
    assert "tcp://127.0.0.1:2948" in gm.gpsd.devices


def test_gpsd_setup_is_given_up_in_the_end(gm, failing):
    gm.gpsd.state, failing.left = "failed", 100
    failing.start("COM7")
    for _ in range(20):
        if failing._gpsd_setup_due:
            failing._finish_gpsd_setup()
    assert failing.tried == failing.SETUP_TRIES


def test_stopping_gpsd_ends_the_retries(gm, failing, monkeypatch):
    gm.gpsd.state = "failed"
    monkeypatch.setattr(gm, "converter_manager", failing)
    monkeypatch.setattr(gm.GpsdManager, "stop", lambda self: (True, ""))
    failing.start("COM7")
    assert failing._gpsd_setup_due
    gm.api_stop()
    assert not failing._gpsd_setup_due


def test_average_without_gps_time(gm, monkeypatch):
    monkeypatch.setattr(gm, "position_average", PositionAverage())
    gm.position_average.start(1)
    for _ in range(2):
        gm.gps_stream.receiver.receive({"parsed_fields": {"has_fix": True, **POSITION}, "time": {"utc": None}})
        gm.sample_position()
        gm.sample_position()  # the same set
        time.sleep(0.05)  # longer than a step of the Windows clock
    assert gm.position_average.status()["count"] == 2
