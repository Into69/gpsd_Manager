import pytest

import detect
from mcode_converter import NMEAGenerator
from test_position import SAMPLE

NMEA = NMEAGenerator.gga({"lat": 45.1, "lon": -76.2, "alt": 61.1}).encode()
UBX = b"\xb5\x62\x05\x01\x02\x00\x06\x01\x0f\x38"  # UBX-ACK-ACK
GPS_PRINT = b"[GPS TIME] week=2451 tow=142107 gps_sec=1\r\n"


@pytest.mark.parametrize("data, expected", [
    (SAMPLE, "mcode"), (GPS_PRINT, "gps_print"), (NMEA, "nmea"), (UBX, "ublox"),
    (NMEA + UBX, "ublox"), (b"\x00\x81" + UBX[:1] + UBX, "ublox"),
    (NMEA[:-6] + b"00\r\n", None),  # wrong checksum
    (NMEA[:-1].rstrip(), None),  # line not complete
    (UBX[:-1] + b"\x00", None), (b"", None), (b"login: \r\n", None), (b"\xff\x00\x12\x80" * 50, None),
])
def test_classify(data, expected):
    assert detect.classify(data) == expected


class Port:
    """Stands in for serial.Serial: sends `data` at `speed`, noise at others, or waits for the command."""

    def __init__(self, port, baudrate, **_):
        self.data = self.devices[port]
        if isinstance(self.data, Exception):
            raise self.data
        self.speed, self.data, self.needs_command = self.data
        self.baudrate, self.in_waiting, self.awake = baudrate, 0, not self.needs_command

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def write(self, data):
        self.written.append(data)
        self.awake = True

    def read(self, _):
        detect.time.sleep(0.01)
        if not self.awake:
            return b""
        return self.data if self.baudrate == self.speed else b"\x80\xfe"


@pytest.fixture
def ports(monkeypatch):
    monkeypatch.setattr(detect.serial, "Serial", Port)
    monkeypatch.setattr(detect, "LISTEN_S", 0.05)
    Port.devices, Port.written = {}, []
    return Port


def test_finds_the_speed(ports):
    ports.devices = {"a": (57600, NMEA, False)}
    assert detect.probe("a")["baudrate"] == 57600


def test_writes_only_when_asked(ports):
    ports.devices = {"a": (9600, SAMPLE, True), "b": PermissionError("denied")}
    first, second = detect.probe_all(["a", "b"])
    assert first["silent"] and first["format"] is None and second["error"] == "denied"
    assert ports.written == []
    assert detect.probe("a", ask=True)["format"] == "mcode"
    assert ports.written == [detect.ASK_COMMAND]


def test_ports_in_use_are_left_alone(gm, ports, monkeypatch):
    gm.gpsd.devices = ["/dev/ttyUSB7"]
    names = ["/dev/ttyACM0", "/dev/ttyUSB1", "/dev/ttyUSB7", "/dev/ttyS0", "/dev/ttyUSB2"]
    monkeypatch.setattr(gm.GpsdManager, "discover_devices",
                        lambda self: [{"path": p, "description": ""} for p in names])
    ports.devices = {"/dev/ttyACM0": (9600, NMEA, False), "/dev/ttyUSB1": (9600, SAMPLE, False)}
    converters = gm.boot()
    converters.start("/dev/ttyUSB2")
    monkeypatch.setattr(gm, "converter_manager", converters)
    result = gm.find_receivers()
    assert result["suggested"] == "/dev/ttyUSB1"
    assert {r["path"]: r["format"] or r["in_use"] for r in result["receivers"]} == {
        "/dev/ttyACM0": "nmea", "/dev/ttyUSB1": "mcode", "/dev/ttyUSB7": "gpsd", "/dev/ttyUSB2": "the converter"}
    assert gm.find_receivers("/dev/ttyUSB7")["success"] is False
