import importlib.util
import json
import socket
import struct
import threading
import time
from pathlib import Path

import pytest

import system_clock
from system_clock import SystemClock, ask_ntp
from test_restart import wait_for

UNIX = 1798471689.0


class FakeNtp:
    """Answers one question on this computer, `error` seconds off."""

    def __init__(self, error=0.0, first=0x24, stratum=2, nonce=None):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]

        def answer():
            question, sender = self.sock.recvfrom(100)
            t = time.time() + error + 2208988800
            stamp = struct.pack("!II", int(t) & 0xFFFFFFFF, int(t % 1 * 2 ** 32))
            self.sock.sendto(bytes([first, stratum]) + bytes(22) + (nonce or question[40:48]) + stamp * 2, sender)
            self.sock.close()
        threading.Thread(target=answer, daemon=True).start()


@pytest.mark.parametrize("error", [0, 195.0, 12 * 365 * 86400.0])  # the last one is after 2036
def test_ntp_answer(error):
    result = ask_ntp("127.0.0.1", FakeNtp(error).port)
    assert result["base"] + time.monotonic() - time.time() == pytest.approx(error, abs=0.1)
    assert result["uncertainty_s"] < 0.5


@pytest.mark.parametrize("wrong", [{"first": 0xE4}, {"stratum": 0}, {"nonce": bytes(8)}, {"first": 0x23}])
def test_ntp_answers_that_do_not_count(wrong):
    with pytest.raises(OSError):
        ask_ntp("127.0.0.1", FakeNtp(**wrong).port)


@pytest.fixture
def make(monkeypatch, tmp_path):
    """A clock 195 s behind, on a pretended Linux. What the helper is given is collected in .given."""
    monkeypatch.setattr(system_clock, "IS_WINDOWS", False)
    monkeypatch.setattr(SystemClock, "CONFIG_FILE", tmp_path / "clock.json")
    monkeypatch.setattr(SystemClock, "can_set", staticmethod(lambda: True))
    monkeypatch.setattr(SystemClock, "_find_service", staticmethod(lambda: None))

    def build(ntp=True):
        now = {"mono": 1000.0, "system": UNIX - 195}

        def ask(server):
            if not ntp:
                raise OSError("no network")
            return {"base": UNIX - 1000, "uncertainty_s": 0.01}
        made = SystemClock(lambda: now["system"], lambda: now["mono"], ask)
        made.now, made.given, made.fails = now, [], False

        def run(cmd, **_):
            made.given.append(cmd)
            if not made.fails:
                now["system"] += float(cmd[-1])
            return type("R", (), {"returncode": int(made.fails), "stderr": "denied"})
        monkeypatch.setattr(system_clock.subprocess, "run", run)

        def pass_time(seconds):
            now["mono"] += seconds
            now["system"] += seconds
        made.pass_time = pass_time

        def gps(delays, trusted=True):
            for delay in delays:
                made.pass_time(1)
                made.add_gps(UNIX - 1000 + now["mono"] - delay, trusted, converter=True)
        made.gps = gps
        return made
    return build


def test_set_from_ntp(make):
    clock = make()
    assert clock.set_from("ntp")[0]
    assert clock.given == [["sudo", "-n", system_clock.HELPER, "+195.000000"]]
    assert clock.status()["ntp"]["minus_system_s"] == 0


def test_set_from_gps_uses_the_fastest_set(make):
    clock = make(ntp=False)
    clock.gps([0.9, 0.2, 0.5])
    assert clock.status()["gps"]["minus_system_s"] == pytest.approx(195)
    assert clock.set_from("gps")[0]
    assert float(clock.given[0][-1]) == pytest.approx(195)


def test_when_the_gps_is_not_used(make):
    clock = make()
    assert not clock.set_from("gps")[0]  # nothing received
    clock.gps([0.2] * 5, trusted=False)
    assert "weeks" in clock.set_from("gps")[1]
    clock.gps([0.2] * 5)
    clock.pass_time(6)
    assert not clock.set_from("gps")[0]  # too old
    assert clock.given == []


def test_another_service_sets_the_clock(make, monkeypatch):
    clock = make()
    monkeypatch.setattr(SystemClock, "_find_service", staticmethod(lambda: "network"))
    assert "already" in clock.set_from("ntp")[1] and clock.given == []


@pytest.mark.parametrize("automatic, ntp, expected", [
    ("off", True, None), ("ntp", True, "ntp"), ("ntp", False, None), ("gps", True, "gps"),
    ("ntp or gps", True, "ntp"), ("ntp or gps", False, "gps")])
def test_automatic(make, automatic, ntp, expected):
    clock = make(ntp)
    assert clock.configure("ntp.example", automatic)[0]
    clock.gps([0.2] * 3)
    clock.check_ntp()
    clock.set_if_needed()
    assert (clock.last_set or {}).get("source") == expected
    clock.set_if_needed()  # right now
    assert len(clock.given) == (expected is not None)


def test_failure_is_told_and_not_repeated_at_once(make):
    clock = make()
    clock.configure("ntp.example", "ntp")
    clock.check_ntp()
    clock.fails = True
    for _ in range(3):
        clock.set_if_needed()
    assert len(clock.given) == 1 and "denied" in clock.status()["error"]


def test_settings(make):
    clock = make()
    for server in ("", "-x", "a b", "a;b", None, "x" * 254):
        assert not clock.configure(server, "off")[0]
    assert not clock.configure("a.example", "sometimes")[0]
    assert clock.configure("a.example", "gps")[0]
    assert (make().server, make().automatic) == ("a.example", "gps")


def test_receiver_time_reaches_the_clock(gm, monkeypatch):
    monkeypatch.setattr(gm, "system_clock", SystemClock())
    converters = gm.boot()
    converters.start("COM7")
    now = time.time()

    def data(source, unix):
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(unix))
        return json.dumps({"data": {"parsed_fields": {}, "time": {"source": source, "utc": stamp, "trusted": True}}})
    converters.process.stdout = [data("computer clock", now)] * 5
    converters._read_state(converters.process, threading.Event())
    assert gm.system_clock.status()["gps"]["unix"] is None  # the clock must not follow itself
    converters.process.stdout = [data("receiver", now)] * 5
    converters._read_state(converters.process, threading.Event())
    assert gm.system_clock.status()["gps"]["minus_system_s"] == pytest.approx(0, abs=1.5)


def test_runs_in_the_background(make):
    clock = make()
    clock.configure("ntp.example", "ntp")
    clock.start()
    assert wait_for(lambda: clock.status()["ntp"]["unix"])
    clock.stop()


# --- The program that runs as root ---

@pytest.fixture
def helper(monkeypatch):
    path = Path(__file__).parent.parent / "deploy" / "set-clock.py"
    spec = importlib.util.spec_from_file_location("set_clock", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.got = []
    module.time = type("T", (), {"CLOCK_REALTIME": 0, "clock_gettime": staticmethod(lambda _: UNIX),
                                 "clock_settime": staticmethod(lambda _, t: module.got.append(t))})
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: None)
    return module


def test_helper(helper):
    assert helper.main(["+195.250000"]) is None and helper.got == [UNIX + 195.25]


@pytest.mark.parametrize("args", [[], ["5"], ["+1", "+1"], ["+1;id"], ["+nan"], ["+1e9"], ["+1\n"], ["-99999999"],
                                  ["+9999999999"], ["--help"], ["+\u0661"]])
def test_helper_refuses(helper, args):
    assert helper.main(args) and helper.got == []
