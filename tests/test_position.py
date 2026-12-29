import json
import math

import pytest

from mcode_converter import CourseEstimator, MCodeParser, NMEAGenerator

SAMPLE = (b"$MCODESETTINGS1/2,18T UR 12345 67890,3,2.95700,0,0,0,1,14,33,24\r\n"
          b"$MCODESETTINGS2/2,,14,1\r\n"
          b"$MCODE1/2,45.10000000,-76.20000000,61.114,0,2.957,142107,5,0.02\r\n"
          b"$MCODE2/2,9\r\n")
LINES = SAMPLE.decode().split("\r\n")[:-1]


def fields(sentence):
    return sentence.split("*")[0].split(",")


def debug(converter):
    with open(converter.debug_file) as f:
        return json.load(f)


def test_sample(make_converter):
    converter = make_converter()
    converter._receive(SAMPLE)
    gga, rmc = map(fields, converter.sent)
    assert gga == ["$GPGGA", "152809.00", "4506.000000", "N", "07612.000000", "W", "1", "14", "",
                   "", "", "", "", "", ""]  # the height above sea level is not known from MCODE alone
    assert rmc == ["$GPRMC", "152809.00", "A", "4506.000000", "N", "07612.000000", "W", "", "",
                   "281226", "", ""]
    parsed = debug(converter)["parsed_fields"]
    assert parsed["h_accuracy_m"] == 2.957
    assert (parsed["alt"], parsed["alt_hae"]) == (None, 61.114)
    assert parsed["mgrs"] == "18T UR 12345 67890"
    assert parsed["raw_fields"] == {"MCODE 3": "0", "MCODE 6": "5", "MCODE 7": "0.029",
                                    "MCODESETTINGS 1": "3", "MCODESETTINGS 8": "33", "MCODESETTINGS 9": "24"}


def test_received_in_two_pieces_cut_anywhere(make_converter):
    whole = make_converter()
    whole._receive(SAMPLE)
    for cut in range(len(SAMPLE) + 1):
        converter = make_converter()
        converter._receive(SAMPLE[:cut])
        converter._receive(SAMPLE[cut:])
        assert converter.sent == whole.sent, cut
        assert converter.serial_data_lines == LINES, cut


def test_received_byte_by_byte(make_converter):
    converter = make_converter()
    for byte in SAMPLE:
        converter._receive(bytes([byte]))
    assert len(converter.sent) == 2


def test_two_sets_in_one_read(make_converter):
    converter = make_converter()
    converter._receive(SAMPLE + SAMPLE.replace(b"142107", b"142108"))
    assert [fields(s)[1] for s in converter.sent] == ["152809.00"] * 2 + ["152810.00"] * 2


@pytest.mark.parametrize("length", range(8, 53))
def test_message_cut_into_parts_anywhere(length):
    """Where the receiver cuts depends on the length of the numbers."""
    message = "45.10000000,-76.20000000,61.114,0,2.957,142107,5,0.077"
    parts = [message[i:i + length] for i in range(0, len(message), length)]
    parser, result = MCodeParser(), None
    for i, part in enumerate(parts, 1):
        assert result is None
        result = parser.feed_line(f"$MCODE{i}/{len(parts)},{part}")
    assert (result["lat"], result["lon"], result["tow"]) == (45.1, -76.2, 142107)
    assert result["raw_fields"]["MCODE 7"] == "0.077"


def test_settings_cut_at_a_space():
    parser = MCodeParser()
    parser.feed_line("$MCODESETTINGS1/2,18T UR ")
    parser.feed_line("$MCODESETTINGS2/2,12345 67890,3,2.9,0,0,0,1,14,33,24,14,1")
    assert parser.feed("".join(line + "\n" for line in LINES[2:]))["mgrs"] == "18T UR 12345 67890"


def test_parts_of_different_sets_are_not_joined():
    parser = MCodeParser()
    assert parser.feed_line("$MCODE2/2,7") is None  # its first part was missed
    assert parser.feed_line(LINES[2]) is None
    assert parser.feed_line(LINES[2].replace("142107", "142108")) is None  # part 2 was lost
    assert parser.feed_line(LINES[3])["tow"] == 142108
    assert parser.feed_line(LINES[3]) is None


def test_values_of_an_earlier_set_are_not_repeated(make_converter):
    converter = make_converter()
    converter._receive(SAMPLE)
    converter._receive("\r\n".join(LINES[2:] + [""]).encode())  # the settings were lost
    assert fields(converter.sent[2])[7] == ""


@pytest.mark.parametrize("position", ["0,0,0", "0.00000000,0.00000000,0.000", ",,", "x,y,z", "95.0,10.0,5"])
def test_no_fix(make_converter, position):
    converter = make_converter()
    converter._receive(f"$MCODE1/1,{position},0,0,142107,0,0\n".encode())
    gga, rmc = map(fields, converter.sent)
    assert gga[1:] == ["152809.00", "", "", "", "", "0"] + [""] * 8
    assert rmc[1:] == ["152809.00", "V"] + [""] * 6 + ["281226", "", ""]


def test_nothing_known_at_all(make_converter):
    converter = make_converter()
    converter._receive(b"$MCODE1/1,0,0,0,0,0,0,0,0\n")
    assert fields(converter.sent[1])[1] == ""


def test_gps_print_without_fix(make_converter):
    converter = make_converter("gps_print")
    converter._receive(b"[GPS TIME] week=2451 tow=142107 gps_sec=1\r\n"
                       b"ZED Alt: 61.1 Lat: 45.1 Lon: -76.2 HDOP: 99.9 Fix:0 SV:2\r\n")
    assert fields(converter.sent[0])[6:9] == ["0", "02", ""]
    assert fields(converter.sent[1])[2] == "V"


@pytest.mark.parametrize("degrees, expected", [
    (45.99999999999, "4600.000000,N"),
    (-0.5, "0030.000000,S"),
    (45.1234567, "4507.407402,N"),
])
def test_minutes_never_reach_sixty(degrees, expected):
    assert NMEAGenerator._angle(degrees, "N", "S", 2) == expected


def test_checksum_and_length(make_converter):
    converter = make_converter()
    converter._receive(SAMPLE)
    for sentence in converter.sent:
        body, checksum = sentence.strip()[1:].split("*")
        value = 0
        for char in body:
            value ^= ord(char)
        assert int(checksum, 16) == value
        assert len(sentence) <= 82


# --- Course ---

def travel(estimator, speed, course, seconds, accuracy=3.0, start=0, lat=45.1, lon=-76.2):
    for i in range(seconds):
        distance = speed * i / 111195
        result = estimator.update(start + i, lat + distance * math.cos(math.radians(course)),
                                  lon + distance * math.sin(math.radians(course)) / math.cos(math.radians(lat)),
                                  accuracy)
    return result


@pytest.mark.parametrize("course", [0, 45, 90, 200, 359])
def test_course_while_moving(course):
    result = travel(CourseEstimator(), 10, course, 10)
    assert abs((result - course + 180) % 360 - 180) < 0.5


def test_no_course_while_standing_still():
    estimator = CourseEstimator()
    for i in range(600):  # wanders in a circle of 3 m radius
        lat = 45.1 + 3 * math.sin(i / 20) / 111195
        lon = -76.2 + 3 * math.cos(i / 20) / 78500
        assert estimator.update(i, lat, lon, 3.0) is None


def test_course_ends_after_stopping():
    estimator = CourseEstimator()
    assert travel(estimator, 10, 90, 10) is not None
    assert travel(estimator, 0, 0, 12, start=10, lon=-76.2 + 90 / 78500) is None


def test_poor_accuracy_needs_a_longer_distance():
    assert travel(CourseEstimator(), 5, 90, 10, accuracy=24) is None


# --- Interfaces that others use ---

def test_debug_file_for_other_programs(make_converter):
    """krakensdr-clock takes the time of week from the raw lines and the file's modification time."""
    converter = make_converter()
    converter._receive(SAMPLE)
    lines = debug(converter)["serial_data_buffer"]
    assert lines == LINES
    first_part = [line for line in lines if line.startswith("$MCODE1/2")][-1].split(",")
    assert first_part[6] == "142107"


def test_api_gives_accuracy_and_no_invented_speed():
    import gpsd_manager
    stream = gpsd_manager.GpsdStream()
    stream._handle_message({"class": "TPV", "mode": 3, "speed": 0.0})
    stream.receiver.receive({"parsed_fields": {"h_accuracy_m": 2.957, "speed_ms": None}})
    snapshot = stream.snapshot()
    assert snapshot["h_accuracy_m"] == 2.957
    assert snapshot["speed"] is None
