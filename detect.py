"""Find out what kind of receiver is on a serial port, by listening to it."""

import re
import time
from concurrent.futures import ThreadPoolExecutor

import serial

from mcode_converter import LineBuffer

FORMATS = {  # in the order in which they are suggested
    "mcode": {"label": "MCODE", "use": "converter"},
    "gps_print": {"label": "GPS Print", "use": "converter"},
    "ublox": {"label": "u-blox (UBX)", "use": "gpsd"},
    "nmea": {"label": "NMEA", "use": "gpsd"},
}
BAUDRATES = (9600, 38400, 115200, 57600, 4800, 19200)
LISTEN_S = 2.5  # receivers send at least once a second
ASK_COMMAND = b"mcode atak enable\r\n"


def _is_nmea(line: str) -> bool:
    match = re.search(r"\$([A-Z]{2,5}[A-Z0-9]*,[^*$]*)\*([0-9A-Fa-f]{2})\s*$", line)
    if not match:
        return False
    checksum = 0
    for char in match.group(1):
        checksum ^= ord(char)
    return checksum == int(match.group(2), 16)


def _has_ubx(data: bytes) -> bool:
    """Whether there is a complete UBX message with a valid checksum."""
    start = data.find(b"\xb5\x62")
    while start >= 0:
        end = start + 6 + int.from_bytes(data[start + 4:start + 6], "little")
        a = b = 0
        for byte in data[start + 2:end]:
            a = (a + byte) & 255
            b = (b + a) & 255
        if data[end:end + 2] == bytes((a, b)):
            return True
        start = data.find(b"\xb5\x62", start + 1)
    return False


def classify(data: bytes) -> str | None:
    """The format of received data, None if it is not recognised (yet)."""
    lines = LineBuffer().feed(data)
    if any(re.search(r"\$MCODE(SETTINGS)?\d+/\d+,", line) for line in lines):
        return "mcode"
    if any("[GPS TIME]" in line or "ZED Alt:" in line for line in lines):
        return "gps_print"
    if _has_ubx(data):
        return "ublox"
    return "nmea" if any(map(_is_nmea, lines)) else None


def _listen(ser, seconds: float) -> tuple[bytes, str | None]:
    data, found, end = b"", None, time.monotonic() + seconds
    while time.monotonic() < end:
        new = ser.read(ser.in_waiting or 1)
        if new:
            data = (data + new)[-8192:]
            found = classify(data) or found
            if found and found != "gps_print":  # MCODE may come from the same receiver, and has more
                break
    return data, found


def probe(port: str, ask: bool = False) -> dict:
    """Listen on a port. Writes to it only if `ask`: then a silent MCODE receiver is switched on."""
    result = {"path": port, "format": None, "baudrate": None, "silent": False, "error": None}
    try:
        for baudrate in BAUDRATES:
            with serial.Serial(port, baudrate, timeout=0.2, write_timeout=2) as ser:
                data, found = _listen(ser, LISTEN_S)
                if ask and not data:
                    ser.write(ASK_COMMAND)
                    data, found = _listen(ser, LISTEN_S)
            if found:
                return {**result, "format": found, "baudrate": baudrate}
            if not data:  # silent at one speed is silent at all of them
                return {**result, "silent": True}
        return result
    except Exception as e:  # pyserial also lets termios.error and others through
        return {**result, "error": str(e)}


def probe_all(ports: list[str]) -> list[dict]:
    if not ports:
        return []
    with ThreadPoolExecutor(max_workers=min(len(ports), 16)) as pool:
        return list(pool.map(probe, ports))
