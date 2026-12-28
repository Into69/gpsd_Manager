import asyncio
import json

import pytest

GOOD = ["/dev/ttyUSB0", "/dev/serial/by-id/usb-Maker_GPS+GLONASS_#1:2=3-if00", "tcp://127.0.0.1:2948",
        "udp://[::1]:5000", "gpsd://example.org:2947", "ntrip://user:pass@example.org:2101/MOUNT"]
BAD = ['/dev/ttyUSB0"\nLD_PRELOAD="/tmp/x.so', "/dev/ttyUSB0 -F /tmp/s", "/dev/ttyUSB0\n", "/dev/a\rb", "/dev/$HOME",
       "/dev/`id`", "/dev/a\\b", "/dev/a'b", "-F", "/dev/../tmp/x", "/tmp/x", "file:///etc/passwd", "", "/dev/", None, 5]


@pytest.fixture
def written(gm, monkeypatch, tmp_path):
    """The real writing of the configuration, up to sudo tee."""
    conf = tmp_path / "gpsd.conf"
    conf.write_text('GPSD_OPTIONS="-n"\nDEVICES=""\n')
    monkeypatch.setattr(gm.GpsdManager, "GPSD_CONF_PATH", str(conf))
    monkeypatch.setattr(gm.GpsdManager, "set_devices", lambda self, d: self._write_config(devices=d))
    result = []

    def run(cmd, input, **_):
        result.append(input)
        return type("R", (), {"returncode": 0, "stdout": input, "stderr": ""})
    gm.boot()
    monkeypatch.setattr(gm.subprocess, "run", run)
    return result


def post(gm, devices):
    class Request:
        async def json(self):
            return json.loads(json.dumps({"devices": devices}))
    return asyncio.run(gm.api_set_devices(Request()))


def test_valid_devices(gm, written):
    assert post(gm, GOOD)["success"]
    assert written == [f'GPSD_OPTIONS="-n"\nDEVICES="{" ".join(GOOD)}"\n']
    assert post(gm, [])["success"]


@pytest.mark.parametrize("device", BAD)
def test_invalid_devices(gm, written, device):
    assert post(gm, ["/dev/ttyUSB0", device])["success"] is False
    assert written == []


@pytest.mark.parametrize("devices", ["/dev/ttyUSB0", {"a": 1}, None])
def test_not_a_list(gm, written, devices):
    assert post(gm, devices)["success"] is False
    assert written == []


@pytest.mark.parametrize("device", [d for d in BAD[:9] if d])
def test_writing_checks_too(gm, written, device):
    """Whatever way a name comes in."""
    assert gm.manager._write_config(devices=[device])[0] is False
    assert written == []


def test_only_known_options(gm, written):
    assert gm.manager.set_option('-n" X="', True)[0] is False
    assert written == []
