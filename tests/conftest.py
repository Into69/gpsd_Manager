"""Coordinates in the tests are invented."""

import os
import tempfile

# Before anything imports the program: keep it away from the real settings and data.
_home = tempfile.mkdtemp(prefix="gpsd-manager-test-")
os.environ["XDG_CONFIG_HOME"] = os.environ["APPDATA"] = os.environ["TEMP"] = _home

import pytest

from gps_time import GpsClock
from mcode_converter import MCODEConverter


class FakeTime:
    """A computer clock and a monotonic clock that only move when told to."""

    def __init__(self, unix: float):
        self.unix, self.mono = unix, 1000.0

    def advance(self, seconds: float):
        self.unix += seconds
        self.mono += seconds


@pytest.fixture
def make_clock(tmp_path):
    def make(unix: float, synced: bool | None = False):
        fake = FakeTime(unix)
        clock = GpsClock(tmp_path / "last_time.json", clock=lambda: fake.unix,
                         monotonic=lambda: fake.mono, synced=lambda: synced)
        return clock, fake
    return make


@pytest.fixture
def make_converter(tmp_path, make_clock):
    """A converter without a serial port; what it sends to gpsd is collected in .sent."""
    def make(parser_type: str = "mcode", unix: float = 1798471689.2, synced: bool | None = True):
        converter = MCODEConverter("TEST", parser_type=parser_type)
        converter.clock, converter.fake = make_clock(unix, synced)
        converter.debug_file = str(tmp_path / "mcode_debug.json")
        converter.sent = []
        converter._send_to_clients = converter.sent.append
        return converter
    return make


@pytest.fixture
def gm(monkeypatch, tmp_path):
    """gpsd_manager with its settings in tmp_path, on a pretended Linux with a pretended gpsd."""
    import logging

    import gpsd_manager
    for handler in list(logging.getLogger().handlers):
        if isinstance(handler, logging.FileHandler):
            logging.getLogger().removeHandler(handler)

    monkeypatch.setattr(gpsd_manager, "IS_LINUX", True)
    monkeypatch.setattr(gpsd_manager.GpsdManager, "MANUAL_POSITION_FILE", tmp_path / "manual_position.json")
    monkeypatch.setattr(gpsd_manager.MCODEConverterManager, "CONFIG_FILE", tmp_path / "converter.json")
    monkeypatch.setattr(gpsd_manager, "debug_file", lambda: tmp_path / "temp" / "mcode_debug.json")
    monkeypatch.setattr(gpsd_manager, "gps_stream", gpsd_manager.GpsdStream())
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "temp"))
    (tmp_path / "temp").mkdir()

    gpsd = gpsd_manager.gpsd = type("Gpsd", (), {"devices": ["/dev/ttyUSB7"], "restarts": 0, "state": "active"})()

    def set_devices(self, devices):
        gpsd.devices = list(devices)
        return True, ""

    def restart(self):
        gpsd.restarts += 1
        return True, ""

    monkeypatch.setattr(gpsd_manager.GpsdManager, "get_configured_devices", lambda self: list(gpsd.devices))
    monkeypatch.setattr(gpsd_manager.GpsdManager, "set_devices", set_devices)
    monkeypatch.setattr(gpsd_manager.GpsdManager, "restart", restart)
    monkeypatch.setattr(gpsd_manager.GpsdManager, "service_state", lambda self: gpsd.state)

    class Process:
        def __init__(self):
            self.ended = False

        def poll(self):
            return 0 if self.ended else None

        def terminate(self):
            self.ended = True

        def wait(self, timeout=None):
            return 0

    def spawn(self, mode):
        self.process, self.process_mode, self.converter_state = Process(), mode, {"state": "starting", "clients": 0}
        self.spawned = getattr(self, "spawned", []) + [mode]
        return True, "Converter started"

    monkeypatch.setattr(gpsd_manager.MCODEConverterManager, "_spawn", spawn)

    def boot():
        """What a fresh start of the program finds."""
        monkeypatch.setattr(gpsd_manager, "manager", gpsd_manager.GpsdManager())
        return gpsd_manager.MCODEConverterManager()

    gpsd_manager.boot = boot
    return gpsd_manager
