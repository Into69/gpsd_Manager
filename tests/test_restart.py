import json
import socket
import threading
import time

import pytest

import mcode_converter
from mcode_converter import MCODEConverter

POSITION = {"lat": 45.1, "lon": -76.2, "alt": 61.1, "speed_ms": 0}
CONVERTER = "tcp://127.0.0.1:2948"


def wait_for(condition, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.02)
    return False


# --- Settings ---

def test_receiver_is_started_again_after_a_reboot(gm):
    first = gm.boot()
    first.parser_type = "gps_print"
    assert first.start("COM7", 38400)[0]
    first.shutdown()

    second = gm.boot()
    assert (second.serial_port, second.baudrate, second.parser_type) == ("COM7", 38400, "gps_print")
    second.start_supervisor()
    assert wait_for(second.is_running)
    second.shutdown()
    assert second.spawned == ["serial"]


def test_switched_off_stays_off(gm):
    first = gm.boot()
    first.start("COM7")
    first.stop()
    second = gm.boot()
    second.start_supervisor()
    time.sleep(0.2)
    second.shutdown()
    assert not hasattr(second, "spawned")


def test_manual_position_after_a_reboot(gm):
    gm.boot().set_manual_position(POSITION)
    second = gm.boot()
    assert gm.manager.manual_position == POSITION
    assert second.wanted_mode() == "manual"


def test_settings_from_the_temp_folder_are_taken_over_once(gm, tmp_path):
    old = tmp_path / "temp"
    (old / "mcode_converter_config.json").write_text(json.dumps({"serial_port": "COM9", "enabled": True}))
    (old / "manual_gps_position.json").write_text(json.dumps(POSITION))
    (old / "mcode_debug.json").write_text(json.dumps({"raw_mcode": "$MCODE2/2,9"}))  # it was running
    converters = gm.boot()
    assert converters.serial_port == "COM9" and converters.wanted_mode() == "serial"
    assert gm.manager.manual_position == POSITION
    converters.clear_manual_position()
    gm.boot()
    assert gm.manager.manual_position is None


def test_damaged_settings(gm, tmp_path):
    (tmp_path / "converter.json").write_text('{"serial_po')
    (tmp_path / "manual_position.json").write_text('{"lat": "north"}')
    assert gm.boot().wanted_mode() is None
    assert gm.manager.manual_position is None


# --- Keeping it running ---

def test_converter_is_restarted_when_it_ends(gm):
    converters = gm.boot()
    converters.start("COM7")
    converters.start_supervisor()
    converters.process.ended = True
    assert wait_for(lambda: len(converters.spawned) == 2)
    converters.shutdown()
    assert converters.serial_wanted


@pytest.mark.parametrize("clients, state, restarts", [
    (1, "active", 0),    # already receiving
    (0, "active", 1),    # does not connect again by itself
    (0, "failed", 1),    # started before the converter and ended
    (0, "inactive", 0),  # stopped by the user
])
def test_gpsd_is_restarted_only_when_needed(gm, clients, state, restarts):
    gm.gpsd.devices, gm.gpsd.state = [CONVERTER], state
    converters = gm.boot()
    converters.converter_state = {"clients": clients}
    converters._gpsd_check_at = 0.0
    converters._check_gpsd_connected()
    converters._check_gpsd_connected()  # not again at once
    assert gm.gpsd.restarts == restarts


def test_no_gpsd_restart_if_nothing_changes(gm):
    gm.gpsd.devices = [CONVERTER]
    gm.boot().start("COM7")
    assert gm.gpsd.restarts == 0


# --- Manual position ---

def test_manual_position_and_back(gm):
    converters = gm.boot()
    converters.start("COM7")
    assert gm.gpsd.devices == ["/dev/ttyUSB7", CONVERTER]
    assert converters.set_manual_position(POSITION)[0]
    assert converters.process_mode == "manual"
    assert gm.gpsd.devices == [CONVERTER]
    converters.set_manual_position({**POSITION, "lat": 46.0})  # changed while it runs
    assert converters.spawned == ["serial", "manual", "manual"]

    converters = gm.boot()  # even after a restart
    converters._spawn("manual")
    assert converters.clear_manual_position()[0]
    assert converters.process_mode == "serial"
    assert sorted(gm.gpsd.devices) == sorted(["/dev/ttyUSB7", CONVERTER])
    assert gm.gpsd.restarts == 3  # one for each change


def test_clearing_stops_sending(gm):
    converters = gm.boot()
    converters.set_manual_position(POSITION)
    converters.clear_manual_position()
    assert not converters.is_running()
    assert gm.gpsd.devices == ["/dev/ttyUSB7"]


@pytest.mark.parametrize("position", [{}, "x", {**POSITION, "lat": 91}, {**POSITION, "lon": None},
                                      {**POSITION, "alt": float("nan")}])
def test_invalid_manual_position(gm, position):
    converters = gm.boot()
    assert converters.set_manual_position(position)[0] is False
    assert converters.wanted_mode() is None


# --- Receiver unplugged ---

SAMPLE = b"$MCODE1/1,45.1,-76.2,61.1,0,2.9,%d,5,0.02\r\n"


class FakePort:
    """Stands in for serial.Serial. `plugged` says whether the receiver is there."""

    plugged = False
    silent = False
    commands: list = []
    tow = 142107

    def __init__(self, *args, **kwargs):
        if not self.plugged:
            raise mcode_converter.serial.SerialException("no such port")
        self.in_waiting = 0

    def reset_input_buffer(self):
        pass

    def write(self, data):
        self.commands.append(data)

    def flush(self):
        pass

    def read(self, size):
        time.sleep(0.05)
        if not self.plugged:
            raise OSError("device gone")
        if self.silent:
            return b""
        FakePort.tow += 1
        return SAMPLE % FakePort.tow

    def close(self):
        pass


@pytest.fixture
def running(make_converter, monkeypatch):
    monkeypatch.setattr(mcode_converter.serial, "Serial", FakePort)
    monkeypatch.setattr(FakePort, "plugged", False)
    monkeypatch.setattr(FakePort, "silent", False)
    monkeypatch.setattr(FakePort, "commands", [])
    monkeypatch.setattr(MCODEConverter, "TCP_PORT", 0)
    monkeypatch.setattr(MCODEConverter, "MAX_PAUSE_S", 0.2)
    monkeypatch.setattr(MCODEConverter, "NO_DATA_TIMEOUT_S", 0.3)
    monkeypatch.setattr(MCODEConverter, "FIRST_LOOK_S", 0.1)
    monkeypatch.setattr(MCODEConverter, "RESEND_S", 0.1)
    converter = make_converter()
    del converter._send_to_clients  # the real one
    thread = threading.Thread(target=converter.run)
    thread.start()
    yield converter
    converter.running = False
    thread.join(5)


def state(converter):
    return converter._reported and converter._reported[0]


def test_receiver_is_found_again(running):
    assert wait_for(lambda: state(running) == "waiting")
    client = socket.create_connection(running.tcp_server.getsockname())  # gpsd need not wait
    client.settimeout(5)
    assert wait_for(lambda: running._reported[2] == 1)

    for _ in range(2):
        FakePort.plugged = True
        assert wait_for(lambda: state(running) == "receiving")
        assert client.recv(6) == b"$GPGGA"
        FakePort.plugged = False
        assert wait_for(lambda: state(running) == "waiting")
        client.setblocking(False)
        while True:
            try:
                client.recv(65536)
            except BlockingIOError:
                break
        client.settimeout(5)
    assert b"mcode atak enable\r\n" not in FakePort.commands  # it arrived by itself
    client.close()
    assert wait_for(lambda: running._reported[2] == 0)


def test_silent_receiver_is_switched_on_again(running):
    FakePort.plugged = FakePort.silent = True
    assert wait_for(lambda: FakePort.commands.count(b"mcode atak enable\r\n") >= 2)
    assert state(running) == "waiting"


def test_nothing_is_written_while_waiting(running):
    """The modification time of the debug file is the time of arrival for krakensdr-clock."""
    import os
    assert wait_for(lambda: state(running) == "waiting")
    time.sleep(0.3)
    assert not os.path.exists(running.debug_file)
