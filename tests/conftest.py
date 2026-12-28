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
