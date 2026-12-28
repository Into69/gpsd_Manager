import pytest

from health import summarise


def converter(**changes):
    return {"wanted": "serial", "running": True, "state": "receiving", "detail": None, "errors": [],
            "device_in_config": True, **changes}


def gps(**changes):
    return {"connected": True, "data_age_s": 0.3, "fix_age_s": 0.3, "receiver": {"has_fix": True},
            "gps_time": {"utc": "2026-12-28T15:28:09Z", "trusted": True}, **changes}


NO_FIX = {"receiver": {"has_fix": False}, "fix_age_s": 90}
DIRECT = {"wanted": None, "running": False, "state": "stopped"}  # gpsd reads the receiver itself


@pytest.mark.parametrize("conv, data, state, age, status, words", [
    ({}, {}, "active", 0.5, "ok", "Everything works"),
    ({}, {}, None, 0.5, "ok", "Everything works"),  # Windows: no gpsd to check
    ({"running": False, "state": "stopped", "errors": ["port in use"]}, {}, "active", None, "error", "port in use"),
    ({"state": "waiting", "detail": "no such port"}, {}, "active", 60, "error", "cable"),
    ({"state": "waiting", "detail": "[Errno 13] Permission denied"}, {}, "active", None, "error", "dialout"),
    ({"state": "starting"}, {}, "active", None, "warning", "starting"),
    ({}, {}, "active", 8, "error", "stopped sending"),
    ({}, {"connected": False}, "failed", 0.5, "error", "gpsd is not running"),
    ({}, NO_FIX, "active", 0.5, "error", "sky"),
    ({}, {"fix_age_s": 60}, "active", 0.5, "error", "Restart"),
    ({"device_in_config": False}, {"fix_age_s": None}, "active", 0.5, "error", "Add to GPSD"),
    ({}, {"gps_time": {"utc": None, "trusted": False}}, "active", 0.5, "error", "no time"),
    ({}, {"gps_time": {"utc": "x", "trusted": False}}, "active", 0.5, "warning", "weeks"),
    ({"wanted": "manual", "state": "manual"}, {}, "active", None, "warning", "by hand"),
    (DIRECT, {"receiver": None}, "active", None, "ok", "Everything works"),
    (DIRECT, {"receiver": None, "data_age_s": 60}, "active", None, "error", "Choose a receiver"),
    (DIRECT, {"receiver": None, "fix_age_s": None}, "active", None, "error", "sky"),
])
def test_verdict(conv, data, state, age, status, words):
    result = summarise(converter(**conv), gps(**data), state, age)
    assert (result["status"], words in result["message"]) == (status, True), result


def test_api(gm):
    import gpsd_manager
    result = gpsd_manager.api_health()
    assert result["status"] == "error" and result["message"].endswith(".")
