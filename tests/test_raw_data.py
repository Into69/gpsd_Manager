import io
import json

from test_position import LINES, SAMPLE


def test_converter_passes_on_every_line(make_converter, capsys):
    converter = make_converter()
    converter._receive(SAMPLE[:50])
    converter._receive(SAMPLE[50:])
    assert [json.loads(line)["line"] for line in capsys.readouterr().out.splitlines()
            if "line" in json.loads(line)] == LINES


def test_download(gm, monkeypatch):
    converters = gm.boot()
    clock = [1000.0]
    monkeypatch.setattr(gm.time, "monotonic", lambda: clock[0])
    converters._keep_raw_line(1798471600.0, "too old")
    clock[0] += 601
    out = "".join(json.dumps(x) + "\n" for x in (
        {"line": LINES[2], "received": 1798471689.21}, {"state": "receiving", "clients": 1}))
    process = converters.process = type("P", (), {"stdout": io.StringIO(out)})()
    converters._read_state(process, gm.threading.Event())
    assert converters.raw_data() == f"2026-12-28T15:28:09.21Z {LINES[2]}\n"
    assert converters.converter_state["state"] == "receiving"
