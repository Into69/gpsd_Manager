"""Another gpsd server as the source. The messages are those of gpsd 3.22 and 3.25."""

import json
import socket
import threading

import pytest

from health import summarise
from remote_gpsd import RemoteWatch, ask, check_source, parse_address, split_device
from test_health import converter, gps

SOURCE = "gpsd://192.0.2.10:2947"
VERSION = {"class": "VERSION", "release": "3.25"}
DEVICES = {"class": "DEVICES", "devices": [{"class": "DEVICE", "path": "/dev/ttyACM0"}]}


def test_names():
    assert split_device(SOURCE + "#tcp://127.0.0.1:2948") == (SOURCE, "tcp://127.0.0.1:2948")
    assert split_device("/dev/ttyUSB0") == ("/dev/ttyUSB0", None)
    assert parse_address(SOURCE + "#/dev/ttyACM0") == ("192.0.2.10", 2947)
    assert parse_address("gpsd://jetson") == ("jetson", 2947)
    assert parse_address("gpsd://[2001:db8::1]:3000") == ("2001:db8::1", 3000)
    for wrong in ("gpsd://", "gpsd://a:0", "gpsd://a:99999", "gpsd://a b", "tcp://a:1", "gpsd://-a"):
        assert parse_address(wrong) is None


def test_not_itself(gm):
    assert "itself" in check_source("gpsd://localhost:2947")
    assert "itself" in check_source("gpsd://127.0.0.1")
    assert check_source("gpsd://127.0.0.1:3000") is None and check_source(SOURCE) is None
    assert gm.check_devices([SOURCE, "/dev/ttyUSB0"]) is None
    assert gm.check_devices(["gpsd://localhost"])


def serve(*messages, close=False):
    server = socket.create_server(("127.0.0.1", 0))

    def run():
        client = server.accept()[0]
        client.sendall(b"".join(m if isinstance(m, bytes) else json.dumps(m).encode() + b"\r\n" for m in messages))
        if not close:
            threading.Event().wait(2)
        client.close()
    threading.Thread(target=run, daemon=True).start()
    return f"gpsd://127.0.0.1:{server.getsockname()[1]}"


@pytest.mark.parametrize("messages, answers, data, fix", [
    ([VERSION, DEVICES, {"class": "TPV", "mode": 3}], True, True, True),
    ([VERSION, DEVICES, {"class": "TPV", "mode": 1}], True, True, False),
    ([VERSION, DEVICES], True, False, False),
    ([b"SSH-2.0-x\r\n[1]\n"], False, False, False),
    ([], False, False, False)])
def test_asking_a_server(messages, answers, data, fix):
    result = ask(serve(*messages), 0.4)
    assert (result["answers"], result["data"], result["fix"]) == (answers, data, fix)
    assert bool(result["error"]) is not answers
    assert result["devices"] == (["/dev/ttyACM0"] if DEVICES in messages else [])


def test_server_that_is_not_there():
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    assert ask(f"gpsd://127.0.0.1:{port}", 3)["error"]


@pytest.fixture
def watch():
    class World:
        now, seen, state, restarts = 1000.0, None, "active", 0
        answer = {"answers": True, "data": True, "error": None}
        asked = 0
    w = World()

    def restart():
        w.restarts += 1
        return True, ""

    def asking(_):
        w.asked += 1
        return w.answer
    w.watch = RemoteWatch(lambda: ["/dev/ttyUSB0", SOURCE], lambda _: w.seen, lambda: w.state, restart, asking, lambda: w.now)

    def run(seconds):
        for _ in range(seconds // 5):
            w.now += 5
            w.watch.check()
        return w.watch.states()[0]["state"]
    w.run = run
    return w


def test_nothing_happens_while_data_arrive(watch):
    for _ in range(20):
        watch.seen = watch.now
        assert watch.run(5) == "receiving"
    assert (watch.asked, watch.restarts) == (0, 0)


@pytest.mark.parametrize("state", ["active", "failed"])
def test_connected_again_once_the_server_is_back(watch, state):
    watch.state, watch.answer = state, {"answers": False, "data": False, "error": "refused"}
    assert watch.run(600) == "unreachable" and watch.restarts == 0
    watch.answer = {"answers": True, "data": True, "error": None}
    assert watch.run(5) == "connecting" and watch.restarts == 1
    watch.seen = watch.now + 5
    assert watch.run(5) == "receiving" and watch.restarts == 1


def test_restarts_become_rare(watch):
    watch.run(3600)
    assert 5 < watch.restarts < 18


def test_not_restarted_without_need(watch):
    watch.answer = {"answers": True, "data": False, "error": None}
    assert watch.run(60) == "silent" and watch.restarts == 0
    watch.answer, watch.state = {"answers": True, "data": True, "error": None}, "inactive"  # stopped by the user
    assert watch.run(60) == "stopped" and watch.restarts == 0


def test_messages_of_gpsd(gm):
    stream = gm.gps_stream
    stream._handle_message({"class": "TPV", "device": SOURCE + "#/dev/ttyACM0", "mode": 3, "lat": 45.1, "lon": -76.2})
    snapshot = stream.snapshot()
    assert (snapshot["source"], snapshot["server_device"]) == (SOURCE, "/dev/ttyACM0")
    assert SOURCE in stream.source_seen


def test_active_device_is_named_as_configured(gm, monkeypatch):
    out = "\n".join(json.dumps({"class": "DEVICES", "devices": [{"path": p}]}) for p in (SOURCE, SOURCE + "#/dev/ttyACM0"))
    manager = gm.GpsdManager()
    monkeypatch.setattr(manager, "_run", lambda *a, **k: type("R", (), {"returncode": 0, "stdout": out}))
    for configured in (SOURCE, SOURCE + "#/dev/ttyACM0"):
        monkeypatch.setattr(manager, "get_configured_devices", lambda: [configured])
        assert manager._get_active_devices() == [configured]


@pytest.mark.parametrize("device, trusted", [("/dev/ttyACM0", True), ("tcp://127.0.0.1:2948", False)])
def test_time_of_a_converter_elsewhere_is_not_trusted(gm, monkeypatch, device, trusted):
    got = []
    monkeypatch.setattr(gm.system_clock, "add_gps", lambda unix, trusted, converter: got.append(trusted))
    gm.gps_stream._handle_message({"class": "TPV", "device": f"{SOURCE}#{device}", "mode": 3, "time": "2026-12-29T12:00:00Z"})
    assert got == [trusted]


@pytest.mark.parametrize("state, gpsd, words", [
    ("unreachable", "failed", "cannot be reached"), ("silent", "active", "receiver there"), ("connecting", "active", "again")])
def test_health(state, gpsd, words):
    off = converter(wanted=None, running=False, state="stopped")
    nothing = gps(fix_age_s=None, data_age_s=None)
    message = summarise(off, nothing, gpsd, None, [{"source": SOURCE, "state": state, "error": "x"}])["message"]
    assert words in message and "192.0.2.10" in message
