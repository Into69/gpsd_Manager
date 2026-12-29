import asyncio
import io
import json
import time

import pytest
from starlette.requests import Request

import terminal
from test_restart import wait_for


class FakeSerial:
    """A receiver that answers every line, and ends its prompt without a line end."""

    opened = []

    def __init__(self, port, baudrate, **_):
        self.port, self.waiting, self.written, self.closed, self.lost = port, b"", b"", False, False
        FakeSerial.opened.append(self)

    @property
    def in_waiting(self):
        return len(self.waiting)

    def read(self, count):
        if self.lost:
            raise OSError("unplugged")
        data, self.waiting = self.waiting[:count], self.waiting[count:]
        if not data:
            time.sleep(0.01)
        return data

    def write(self, data):
        self.written += data
        self.waiting += b"OK " + data.strip() + b"\r\n> "

    def close(self):
        self.closed = True


@pytest.fixture
def setup(gm, monkeypatch):
    FakeSerial.opened = []
    monkeypatch.setattr(terminal.serial, "Serial", FakeSerial)
    monkeypatch.setattr(terminal.SerialTerminal, "PARTIAL_S", 0.05)
    monkeypatch.setattr(gm, "serial_terminal", terminal.SerialTerminal())
    monkeypatch.setattr(gm, "converter_manager", gm.boot())
    monkeypatch.setattr(gm.manager, "discover_devices", lambda: [
        {"path": "/dev/ttyACM0", "description": ""}, {"path": "/dev/ttyUSB7", "description": ""}])
    yield gm
    gm.serial_terminal.close()


def texts(gm, kind):
    return [e["text"] for e in gm.serial_terminal.entries()[0] if e["kind"] == kind]


def test_command_and_answer(setup):
    assert setup.connect_terminal("/dev/ttyACM0", 9600)[0]
    assert FakeSerial.opened[0].written == b""  # nothing is sent by itself
    assert setup.send_to_terminal("version", "cr")[0]
    assert FakeSerial.opened[0].written == b"version\r"
    assert wait_for(lambda: texts(setup, "received") == ["OK version", "> "])
    assert texts(setup, "sent") == ["version"]


def test_only_new_entries(setup):
    setup.serial_terminal.add("received", "a")
    setup.serial_terminal.add("received", "b")
    entries, last = setup.serial_terminal.entries(1)
    assert [e["text"] for e in entries] == ["b"] and last == 2
    assert len(setup.serial_terminal.entries(99)[0]) == 2  # from before a restart


@pytest.mark.parametrize("port, reason", [
    ("/dev/ttyUSB7", "in use by gpsd"), ("/etc/passwd", "Choose"), (None, "Choose"), ("", "Choose")])
def test_refused_ports(setup, port, reason):
    ok, message = setup.connect_terminal(port, 9600)
    assert not ok and reason in message and not FakeSerial.opened


@pytest.mark.parametrize("text, line_end", [
    ("a\nb", "crlf"), ("\x00", "crlf"), (None, "crlf"), ("x" * 1001, "crlf"), ("a", "?"), ("", "none")])
def test_refused_commands(setup, text, line_end):
    setup.connect_terminal("/dev/ttyACM0", 9600)
    assert not setup.send_to_terminal(text, line_end)[0]
    assert FakeSerial.opened[0].written == b""


def test_unplugged_and_not_looked_at(setup):
    setup.connect_terminal("/dev/ttyACM0", 9600)
    FakeSerial.opened[0].lost = True
    assert wait_for(lambda: not setup.serial_terminal.is_open())
    assert FakeSerial.opened[0].closed and "unplugged" in texts(setup, "info")[-1]

    assert setup.connect_terminal("/dev/ttyACM0", 9600)[0]
    setup.serial_terminal._looked_at -= 1000
    assert wait_for(lambda: not setup.serial_terminal.is_open())
    assert FakeSerial.opened[1].closed


def test_port_is_not_searched_while_in_the_terminal(setup):
    setup.connect_terminal("/dev/ttyACM0", 9600)
    assert "the terminal" in setup.ports_in_use().values()


def test_through_the_converter(setup):
    setup.converter_manager.start("/dev/ttyACM0")
    assert not setup.connect_terminal("/dev/ttyACM0", 9600)[0]
    process = setup.converter_manager.process
    process.stdin = io.StringIO()
    assert setup.send_to_terminal("gps status", "crlf")[0]
    assert json.loads(process.stdin.getvalue()) == "gps status\r\n"
    process.stdout = [json.dumps(m) + "\n" for m in (
        {"command": "gps status", "sent": True}, {"line": "all well", "received": 5.0}, {"command": "x", "sent": False})]
    setup.converter_manager._read_state(process, setup.threading.Event())
    assert texts(setup, "sent") == ["gps status"] and texts(setup, "received") == ["all well"]
    assert "Not sent" in texts(setup, "info")[0]


def test_converter_sends_or_says_that_it_did_not(make_converter, capsys):
    converter, port = make_converter(), FakeSerial("x", 9600)
    converter.commands.put("version\r\n")
    converter._send_commands(port)
    converter.commands.put("version\r\n")
    converter._send_commands(None)
    assert port.written == b"version\r\n"
    assert [json.loads(line)["sent"] for line in capsys.readouterr().out.splitlines()] == [True, False]


def test_other_websites_cannot_send(setup):
    setup.connect_terminal("/dev/ttyACM0", 9600)

    def send(content_type):
        async def receive():
            return {"type": "http.request", "body": b'{"text": "reset"}', "more_body": False}
        scope = {"type": "http", "method": "POST", "path": "/", "headers": [(b"content-type", content_type)]}
        return asyncio.run(setup.api_terminal_send(Request(scope, receive)))["success"]

    assert not send(b"text/plain")
    assert FakeSerial.opened[0].written == b""
    assert send(b"application/json")


@pytest.mark.parametrize("noise", [b"", b"something else\r\n"])
def test_commands_reach_a_receiver_without_position_messages(make_converter, monkeypatch, capsys, noise):
    """The converter tries again after longer and longer pauses. The port must be usable in them."""
    class Receiver(FakeSerial):
        def reset_input_buffer(self):
            self.waiting = noise

        def flush(self):
            pass

        def write(self, data):
            self.written += data

    import mcode_converter
    FakeSerial.opened = []
    monkeypatch.setattr(mcode_converter.serial, "Serial", Receiver)
    converter = make_converter()
    converter._check_clients = converter._report  # no server
    converter.NO_DATA_TIMEOUT_S = 0.05
    monkeypatch.setattr(converter, "_enable_receiver", lambda ser: ser.reset_input_buffer())
    converter.running = True
    import threading
    thread = threading.Thread(target=converter._run_serial_mode)
    thread.start()
    try:
        assert wait_for(lambda: converter._reported and converter._reported[0] in ("waiting", "unrecognised"))
        assert converter._reported[-1]  # the port is open
        converter.commands.put("version\r\n")
        assert wait_for(lambda: FakeSerial.opened[0].written == b"version\r\n", 0.8)  # within the first pause
    finally:
        converter.running = False
        thread.join(3)
    assert '"sent": false' not in capsys.readouterr().out
