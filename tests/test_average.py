import math
import random

import pytest

from average import PositionAverage


@pytest.fixture
def average():
    clock = [0.0]
    result = PositionAverage(monotonic=lambda: clock[0])
    result.clock = clock
    return result


def test_average_and_spread(average):
    noise = random.Random(1)
    average.start(10)
    for i in range(600):
        average.clock[0] = i
        average.add(i, 45.1 + noise.gauss(0, 2) / 111195, -76.2 + noise.gauss(0, 2) / 78500, 61 + noise.gauss(0, 3))
    result = average.status()["result"]
    assert abs(result["lat"] - 45.1) * 111195 < 0.4
    assert abs(result["lon"] + 76.2) * 78500 < 0.4
    assert abs(result["alt"] - 61) < 0.6
    assert 4 < result["spread_m"] < 6  # 95 % of a 2 m deviation in both directions: 4.9 m
    assert result["moved"] is False


def test_ends_by_itself_and_counts_a_set_once(average):
    average.start(1)
    for key in ("a", "a", "b", None):
        average.add(key, 45.1, -76.2, None)
    average.clock[0] = 61
    average.add("c", 46.0, -76.2, None)
    status = average.status()
    assert (status["running"], status["count"], status["result"]["alt"]) == (False, 2, None)


def test_across_the_180th_meridian(average):
    average.start(1)
    average.add(1, 10.0, 179.9999, 0)
    average.add(2, 10.0, -179.9999, 0)
    assert math.isclose(abs(average.status()["result"]["lon"]), 180, abs_tol=1e-6)


def test_moved_receiver(average):
    average.start(1)
    average.add(1, 45.1, -76.2, 0)
    average.add(2, 45.11, -76.2, 0)
    assert average.status()["result"]["moved"] is True


@pytest.mark.parametrize("parsed, count", [
    ({"has_fix": True, "lat": 45.1, "lon": -76.2, "alt": 61.1}, 1),
    ({"has_fix": False, "lat": None, "lon": None, "alt": None}, 0),
    ({"lat": 45.1, "lon": -76.2, "alt": 61.1}, 0),  # entered by hand
])
def test_only_the_receivers_own_positions(gm, monkeypatch, parsed, count):
    from storage import debug_file, write_json
    write_json(debug_file(), {"parsed_fields": parsed, "time": {"utc": "2026-12-28T15:28:09Z"}})
    monkeypatch.setattr(gm, "position_average", PositionAverage())
    gm.position_average.start(1)
    gm.sample_position()
    assert gm.position_average.status()["count"] == count
