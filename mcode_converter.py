"""Convert MCODE serial GPS data to NMEA format for gpsd consumption."""

import json
import math
import os
import platform
import queue
import re
import select
import serial
import socket
import statistics
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from gps_time import SECONDS_PER_WEEK, GpsClock, parse_utc
from storage import debug_file


class LineBuffer:
    """Collects received bytes and hands out complete lines only."""

    MAX_BYTES = 4096  # no line is this long: noise without any line end

    def __init__(self):
        self._rest = b""

    def feed(self, data: bytes) -> list[str]:
        *lines, self._rest = re.split(rb"[\r\n]", self._rest + data)
        if len(self._rest) > self.MAX_BYTES:
            self._rest = b""
        return [line.decode("utf-8", errors="replace") for line in lines if line.strip()]


def _number(fields: list[str], index: int) -> float | None:
    """A field as a finite number, or None if it is missing, empty or something else."""
    try:
        value = float(fields[index])
    except (IndexError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _count(fields: list[str], index: int) -> int | None:
    value = _number(fields, index)
    return int(value) if value is not None and value >= 0 else None


def _position(lat: float | None, lon: float | None) -> tuple[float | None, float | None]:
    """The position, or None twice. Receivers without a fix send 0, 0."""
    if lat is None or lon is None or abs(lat) > 90 or abs(lon) > 180 or (lat == 0 and lon == 0):
        return None, None
    return lat, lon


class Parser:
    """Turns complete lines into sets of data. Unknown values are None."""

    def __init__(self):
        self._lines = LineBuffer()

    def feed_line(self, line: str) -> dict | None:
        """Take one complete line and return the set that it completes, if any."""
        raise NotImplementedError

    def feed(self, data: str) -> dict | None:
        """Take any piece of text and return the last set completed by it, if any."""
        result = None
        for line in self._lines.feed(data.encode("utf-8")):
            result = self.feed_line(line) or result
        return result


class MCodeParser(Parser):
    """Parse MCODE sentences.

    The receiver cuts one long message after 63 characters, even inside a number, so the parts are
    joined with nothing in between before they are split at the commas. README.md lists the fields.

    The receiver's GPS Print messages, if they arrive as well, add what MCODE lacks: the week, the HDOP and
    the height above sea level. They follow the MCODE set of the same second, so they count for the next one.
    """

    EXTRA_MAX_AGE_S = 3
    MAX_GEOID_M = 120  # it is between -107 and 86 m everywhere

    PART = re.compile(r"\$(MCODE|MCODESETTINGS)(\d+)/(\d+),([^$]*)$")

    def __init__(self):
        super().__init__()
        self._parts: dict[str, list[str]] = {}
        self._settings: dict = {}  # of the set being received
        self._print = GPSPrintParser()
        self._extra: dict = {}  # the latest GPS Print set
        self._last: dict = {}  # the latest MCODE set
        self._geoid: deque[float] = deque(maxlen=15)  # ellipsoid height minus height above sea level, m

    def feed_line(self, line: str) -> dict | None:
        match = self.PART.search(line)
        if not match:
            self._extra = self._print.feed_line(line) or self._extra
            self._compare_heights()
            return None
        kind, number, total = match.group(1), int(match.group(2)), int(match.group(3))
        parts = self._parts.pop(kind, [])
        if number == 1:
            parts = []
        elif number != len(parts) + 1:
            return None  # a part is missing: wait for the next set
        parts.append(match.group(4))
        if number < total:
            self._parts[kind] = parts
            return None

        fields = "".join(parts).split(",")
        if kind == "MCODESETTINGS":
            self._settings = self._parse_settings(fields)
            return None
        settings, self._settings = self._settings, {}
        result = self._parse_position(fields, settings)
        self._last = result or {}
        return result and self._complete(result)

    def _compare_heights(self):
        """MCODE has the height above the ellipsoid, GPS Print the one above sea level."""
        height, level = self._last.get("alt_hae"), self._extra.get("alt")
        if height is None or level is None or self._last["tow"] != self._extra["tow"]:
            return
        self._last = {}  # each set once
        if abs(height - level) <= self.MAX_GEOID_M:
            self._geoid.append(height - level)

    def _complete(self, data: dict) -> dict:
        """Add what is known from the GPS Print messages."""
        if self._geoid and data["alt_hae"] is not None:
            separation = statistics.median(self._geoid)
            data.update(geoid_sep=round(separation, 2), alt=round(data["alt_hae"] - separation, 3))
        tow, extra_tow = data["tow"], self._extra.get("tow")
        if tow is None or extra_tow is None:
            return data
        half = SECONDS_PER_WEEK / 2
        age = (tow - extra_tow + half) % SECONDS_PER_WEEK - half
        if abs(age) > self.EXTRA_MAX_AGE_S:
            return data
        week = self._extra["week"]
        if tow - extra_tow < -half:  # a new week has begun since
            week += 1
        elif tow - extra_tow > half:
            week -= 1
        data.update(week=week, fix_quality=self._extra["fix_quality"],
                    hdop=self._extra["hdop"] if data["has_fix"] else None)
        return data

    @staticmethod
    def _parse_settings(fields: list[str]) -> dict:
        return {
            "mgrs": fields[0].strip() or None,
            "satellites_used": _count(fields, 7),
            "raw_fields": {f"MCODESETTINGS {i}": fields[i] for i in (1, 8, 9) if i < len(fields)},
        }

    @staticmethod
    def _parse_position(fields: list[str], settings: dict) -> dict | None:
        if len(fields) < 4:
            return None
        lat, lon = _position(_number(fields, 0), _number(fields, 1))
        has_fix = lat is not None
        return {
            "lat": lat,
            "lon": lon,
            "alt": None,  # above sea level, once it is known how far that is from the ellipsoid here
            "alt_hae": _number(fields, 2) if has_fix else None,
            "has_fix": has_fix,
            "h_accuracy_m": _number(fields, 4) if has_fix else None,
            "speed_ms": None,  # probably field 7, not confirmed
            "tow": _number(fields, 5),  # GPS time of week, s
            "mgrs": settings.get("mgrs") if has_fix else None,
            "satellites_used": settings.get("satellites_used"),
            # Meaning not confirmed: shown as received, used for nothing
            "raw_fields": {**{f"MCODE {i}": fields[i] for i in (3, 6, 7) if i < len(fields)},
                           **settings.get("raw_fields", {})},
        }


class GPSPrintParser(Parser):
    """Parse GPS print format data."""

    def __init__(self):
        super().__init__()
        self.gps_time_data = {}

    def feed_line(self, line: str) -> dict | None:
        line = line.strip()
        if line.startswith('[GPS TIME]'):
            match = re.search(r'week=(\d+)\s+tow=([\d.]+)', line)
            tow = _number([match.group(2)], 0) if match else None
            self.gps_time_data = {'week': int(match.group(1)), 'tow': tow} if match else {}
            return None
        if not line.startswith('ZED Alt:') or not self.gps_time_data:
            return None

        def value(pattern: str) -> float | None:
            match = re.search(pattern, line)
            return _number([match.group(1)], 0) if match else None

        def count(pattern: str) -> int | None:
            number = value(pattern)
            return None if number is None else int(number)

        alt, hdop = value(r'ZED Alt:\s+([-\d.]+)'), value(r'HDOP:\s+([\d.]+)')
        lat, lon = _position(value(r'Lat:\s+([-\d.]+)'), value(r'Lon:\s+([-\d.]+)'))
        fix = count(r'Fix:(\d+)')  # 0 none, 1 GPS, 2 corrected GPS, probably as in NMEA
        has_fix = lat is not None and fix != 0
        return {
            "lat": lat if has_fix else None,
            "lon": lon if has_fix else None,
            "alt": alt if has_fix else None,
            "has_fix": has_fix,
            "speed_ms": None,  # Not provided in this format
            "week": self.gps_time_data.get('week'),
            "tow": self.gps_time_data.get('tow'),
            "hdop": hdop if has_fix else None,
            "fix_quality": fix,
            "satellites_used": count(r'SV:(\d+)'),
        }


class CourseEstimator:
    """Course over ground from successive positions, None unless clearly moving.

    The distance covered within the last seconds must be well above what the position wanders by
    itself while standing still.
    """

    WINDOW_S = 10.0
    MIN_DISTANCE_M = 10.0
    ACCURACY_FACTOR = 3.0
    UNKNOWN_ACCURACY_M = 10.0
    EARTH_RADIUS_M = 6371000.0

    def __init__(self):
        self._track: deque[tuple[float, float, float]] = deque()

    def update(self, now: float, lat: float | None, lon: float | None, accuracy_m: float | None) -> float | None:
        """Add a position, `now` in seconds, and return the course in degrees."""
        if lat is None or lon is None:
            self._track.clear()
            return None
        while self._track and now - self._track[0][0] > self.WINDOW_S:
            self._track.popleft()
        self._track.append((now, lat, lon))

        accuracy = self.UNKNOWN_ACCURACY_M if accuracy_m is None else accuracy_m
        needed = max(self.MIN_DISTANCE_M, self.ACCURACY_FACTOR * accuracy)
        for _, old_lat, old_lon in reversed(self._track):  # the latest one far enough away
            north = math.radians(lat - old_lat) * self.EARTH_RADIUS_M
            east = (math.radians((lon - old_lon + 180) % 360 - 180) * self.EARTH_RADIUS_M
                    * math.cos(math.radians(lat)))
            if math.hypot(north, east) >= needed:
                return round(math.degrees(math.atan2(east, north)) % 360, 1) % 360
        return None


class NMEAGenerator:
    """Generate standard NMEA sentences. What is not known stays empty."""

    @staticmethod
    def _sentence(body: str) -> str:
        """Add the start, the checksum and the line end."""
        checksum = 0
        for char in body:
            checksum ^= ord(char)
        return f"${body}*{checksum:02X}\r\n"

    @staticmethod
    def _time(utc: datetime | None) -> str:
        """hhmmss.ss, or empty: an unknown time is never replaced by the computer's clock."""
        return f"{utc:%H%M%S}.{utc.microsecond // 10000:02d}" if utc else ""

    @staticmethod
    def _angle(degrees: float | None, positive: str, negative: str, digits: int) -> str:
        """Decimal degrees as "ddmm.mmmmmm,N"."""
        if degrees is None:
            return ","
        # Rounded once, before it is split up, so that 60.000000 minutes cannot appear
        whole, micro_minutes = divmod(round(abs(degrees) * 60_000_000), 60_000_000)
        minutes, fraction = divmod(micro_minutes, 1_000_000)
        direction = negative if degrees < 0 else positive
        return f"{whole:0{digits}d}{minutes:02d}.{fraction:06d},{direction}"

    @classmethod
    def _position(cls, data: dict) -> tuple[bool, str]:
        """Whether there is a fix, and the four position fields."""
        lat, lon = data.get("lat"), data.get("lon")
        if lat is None or lon is None or not data.get("has_fix", True):
            lat = lon = None
        return lat is not None, f"{cls._angle(lat, 'N', 'S', 2)},{cls._angle(lon, 'E', 'W', 3)}"

    @staticmethod
    def _optional(value: float | None, spec: str) -> str:
        return "" if value is None else format(value, spec)

    @classmethod
    def gga(cls, data: dict, timestamp: datetime | None = None) -> str:
        """Generate $GPGGA sentence (position fix). The timestamp is UTC."""
        fix, position = cls._position(data)
        satellites = cls._optional(data.get("satellites_used"), "02d")
        hdop = cls._optional(data.get("hdop"), ".2f")
        altitude = cls._optional(data.get("alt") if fix else None, ".1f")
        separation = cls._optional(data.get("geoid_sep") if altitude else None, ".1f")
        geoid = f"{separation},{'M' if separation else ''}"
        return cls._sentence(f"GPGGA,{cls._time(timestamp)},{position},{int(fix)},{satellites},{hdop},"
                             f"{altitude},{'M' if altitude else ''},{geoid},,")

    @classmethod
    def rmc(cls, data: dict, timestamp: datetime | None = None) -> str:
        """Generate $GPRMC sentence (position, speed, course). The timestamp is UTC."""
        fix, position = cls._position(data)
        speed = data.get("speed_ms") if fix else None
        speed_knots = "" if speed is None else f"{speed * 1.94384:.2f}"
        course = cls._optional(data.get("course") if fix else None, ".1f")
        date = f"{timestamp:%d%m%y}" if timestamp else ""
        return cls._sentence(f"GPRMC,{cls._time(timestamp)},{'A' if fix else 'V'},{position},"
                             f"{speed_knots},{course},{date},,")


class NoSets(OSError):
    """The port works, but nothing arrives."""


class UnrecognisedData(NoSets):
    """The receiver sends something, but no complete sets."""


class MCODEConverter:
    """Main converter: reads GPS data from serial, outputs NMEA."""

    TCP_PORT = 2948
    # The receiver saves every switching command in its flash memory, which wears out: send few of them
    COMMANDS = {"mcode": b"mcode atak enable\r\n", "gps_print": b"gps print enable\r\n"}
    FIRST_LOOK_S = 2.5  # a message that has not come this long after opening the port is switched off
    MISSING_S = 10  # and one that came before, after this
    RESEND_S, RESEND_MAX_S = 10, 3600  # if a command does not help: pauses that double
    WEEK_WAIT_S = 6
    NO_DATA_TIMEOUT_S = 10  # the receiver sends a set every second: open the port again after this
    FILE_TRIES = 5  # one failed write can be another program reading the file (Windows)
    CHRONY_GPS = Path("/etc/chrony/gpsd-manager.conf")  # exists while chrony uses gpsd's time
    MAX_PAUSE_S = 30

    def __init__(self, port: str, baudrate: int = 9600, output_path: str | None = None, output_mode: str = "auto", manual_position: dict | None = None, parser_type: str = "mcode"):
        self.port = port
        self.baudrate = baudrate
        self.output_path = output_path
        self.output_mode = output_mode  # "auto", "file", "pipe", "tcp"
        self.manual_position = manual_position  # If set, output this position instead of reading serial
        self.parser_type = parser_type  # "mcode" or "gps_print"
        self.parser = MCodeParser() if parser_type == "mcode" else GPSPrintParser()
        self.running = False
        self.is_windows = platform.system() == "Windows"
        self.debug_file = str(debug_file())
        self.clock = GpsClock()
        wanted = ("mcode", "gps_print") if parser_type == "mcode" else ("gps_print",)
        self._messages = {name: {"seen": 0.0, "next": 0.0, "pause": self.RESEND_S} for name in wanted}
        self._opened_at = 0.0
        self.course = CourseEstimator()
        self.lines = LineBuffer()
        self.tcp_server = None
        self.tcp_clients = []
        self._reported = None
        self._port_open = False
        self._file_failures, self._file_error = 0, None
        self.commands: queue.SimpleQueue[str] = queue.SimpleQueue()  # for the receiver, from the terminal
        self.serial_data_lines = []  # Buffer of all serial data lines (max 1000)

    def run(self) -> int:
        """Convert until stopped. Returns the exit code."""
        try:
            self._start_tcp_server()
        except OSError as e:
            print(f"Cannot listen on port {self.TCP_PORT}: {e}", file=sys.stderr)
            return 1
        self.running = True
        try:
            if self.manual_position:
                self._run_manual_mode()
            else:
                self._run_serial_mode()
        except KeyboardInterrupt:
            pass
        finally:
            self.running = False
            self._stop_tcp_server()
        return 0

    def _report(self, state: str | None = None, error: str | None = None):
        """Tell gpsd Manager, on standard output, when something changed."""
        if state is None:
            state, error = self._reported[:2] if self._reported else ("starting", None)
        status = (state, error, len(self.tcp_clients), self._file_error, self._port_open)
        if status != self._reported:
            self._reported = status
            print(json.dumps(dict(zip(("state", "error", "clients", "file_error", "port_open"), status))), flush=True)

    def _pause(self, seconds: float):
        """Wait, but let gpsd connect meanwhile."""
        end = time.monotonic() + seconds
        while self.running and time.monotonic() < end:
            self._check_clients()
            self._send_commands(None)
            time.sleep(0.1)

    def _run_manual_mode(self):
        """Output NMEA from manually set position via TCP."""
        self._report("manual")
        while self.running:
            self._publish("manual position", self.manual_position, self._manual_time())
            self._pause(1)

    def _manual_time(self) -> dict:
        """The computer's time, but none if gpsd passes it to chrony: the clock would follow itself."""
        info = self.clock.computer_time()
        if self.CHRONY_GPS.exists():
            info.update(utc=None, local=None)
        return info

    def _run_serial_mode(self):
        """Read from the receiver. If it is missing or goes away, keep trying to open it again."""
        self._report("starting")
        if self.parser_type == "mcode":
            self.clock.week_wait_s = self.WEEK_WAIT_S
        pause = 1
        while self.running:
            ser = None
            self._got_set = False
            try:
                ser = serial.Serial(self.port, self.baudrate, timeout=0.2, write_timeout=2)
                self._port_open = True
                self._start_listening(ser)
                self._read_receiver(ser)
            except Exception as e:  # pyserial also lets termios.error and others through
                if self._got_set:
                    pause = 1
                state = "unrecognised" if isinstance(e, UnrecognisedData) else "waiting"
                if not self._reported or self._reported[0] != state:
                    print(f"Waiting for the receiver on {self.port}: {e}", file=sys.stderr)
                self._port_open = isinstance(e, NoSets)
                if not self._port_open:  # it may come back as another receiver, or without its settings
                    for message in self._messages.values():
                        message.update(next=0.0, pause=self.RESEND_S)
                self._report(state, str(e))
                if self._port_open:
                    self._keep_open(ser, pause)
            finally:
                if ser:
                    try:
                        ser.close()
                    except Exception:
                        pass
            if not self._port_open:
                self._pause(pause)
            pause = min(pause * 2, self.MAX_PAUSE_S)

    def _keep_open(self, ser, seconds: float):
        """Wait before the port is opened again, but let the user talk to the receiver meanwhile."""
        end = time.monotonic() + seconds
        try:
            while self.running and time.monotonic() < end:
                self._check_clients()
                self._send_commands(ser)
                self._switch_on_missing(ser)
                if self._receive(ser.read(ser.in_waiting or 1)):
                    return
        except Exception as e:
            self._port_open = False
            self._report("waiting", str(e))

    def _start_listening(self, ser):
        ser.reset_input_buffer()  # old lines would count as arriving now
        self.lines = LineBuffer()
        self._opened_at = time.monotonic()

    def _note_message(self, line: str):
        name = "mcode" if MCodeParser.PART.search(line) else "gps_print" if line.startswith("[GPS TIME]") else None
        if name in self._messages:
            self._messages[name].update(seen=time.monotonic(), next=0.0, pause=self.RESEND_S)

    def _switch_on_missing(self, ser):
        """Switch on the wanted messages that do not arrive. The others are left as they are."""
        for name, message in self._messages.items():
            now = time.monotonic()
            came = message["seen"] >= self._opened_at
            missing = now - (message["seen"] if came else self._opened_at)
            if missing <= (self.MISSING_S if came else self.FIRST_LOOK_S) or now < message["next"]:
                continue
            command = self.COMMANDS[name]
            ser.write(command)
            ser.flush()
            message.update(next=now + message["pause"], pause=min(message["pause"] * 2, self.RESEND_MAX_S))
            print(json.dumps({"command": command.decode().strip(), "sent": True}), flush=True)
            time.sleep(0.2)

    def _send_commands(self, ser):
        """Send what the user typed, exactly as it is. Without a port, say that it was not sent."""
        while True:
            try:
                command = self.commands.get_nowait()
            except queue.Empty:
                return
            sent = False
            try:
                if ser:
                    ser.write(command.encode())
                    sent = True
            finally:
                print(json.dumps({"command": command.rstrip("\r\n"), "sent": sent}), flush=True)

    def _read_receiver(self, ser):
        """Convert until the port fails or no sets arrive any more."""
        last_set = time.monotonic()
        other_data = False
        while self.running:
            self._send_commands(ser)
            self._switch_on_missing(ser)
            data = ser.read(ser.in_waiting or 1)
            if data and self._receive(data):
                last_set, other_data = time.monotonic(), False
                if not self._got_set:
                    print(f"Receiving from {self.port}", file=sys.stderr)
                self._got_set = True
                self._report("receiving")
            elif time.monotonic() - last_set > self.NO_DATA_TIMEOUT_S:
                if other_data:
                    raise UnrecognisedData("the receiver sends data in another format or at another speed")
                raise NoSets("no data from the receiver")
            elif data:
                other_data = True
            self._check_clients()

    def _receive(self, data: bytes) -> int:
        """Handle whatever arrived; only complete lines count. Returns the number of complete sets."""
        sets = 0
        for line in self.lines.feed(data):
            self._note_message(line)
            self._add_serial_line(line)
            print(json.dumps({"line": line, "received": round(time.time(), 2)}), flush=True)
            parsed = self.parser.feed_line(line)
            if parsed:
                parsed["course"] = self.course.update(time.monotonic(), parsed["lat"], parsed["lon"],
                                                      parsed.get("h_accuracy_m"))
                self._publish(line, parsed, self._receiver_time(parsed))
                sets += 1
        return sets

    def _receiver_time(self, parsed: dict) -> dict:
        """UTC of a set from the receiver."""
        tow = parsed.get("tow")
        if tow == 0 and not parsed["has_fix"]:
            tow = None  # all zero: a receiver that knows nothing yet, not the start of a week
        return self.clock.resolve(tow, parsed.get("week"))

    def _publish(self, raw: str, parsed: dict, time_info: dict):
        """Send one set. Both sentences carry the same time, so gpsd treats them as one fix."""
        utc = parse_utc(time_info["utc"])
        gga = NMEAGenerator.gga(parsed, utc)
        rmc = NMEAGenerator.rmc(parsed, utc)
        self._write_debug_info(raw, parsed, gga, rmc, time_info)
        self._send_to_clients(gga)
        self._send_to_clients(rmc)

    def _add_serial_line(self, line: str):
        """Keep the receiver's lines as they came (max 1000)."""
        self.serial_data_lines.append(line)
        del self.serial_data_lines[:-1000]

    def _write_debug_info(self, raw_line: str, parsed: dict, nmea_gga: str, nmea_rmc: str, time_info: dict):
        """Give a set to gpsd Manager, on standard output, and to other programs, in a JSON file."""
        debug_info = {
            "timestamp": datetime.now().isoformat(),
            "raw_mcode": raw_line,
            "parsed_fields": parsed,
            "time": time_info,
            "nmea_gga": nmea_gga.strip(),
            "nmea_rmc": nmea_rmc.strip(),
        }
        print(json.dumps({"data": debug_info}), flush=True)
        try:
            debug_info["serial_data_buffer"] = self.serial_data_lines[-100:]  # Include last 100 lines for performance
            # Write to temp file first, then atomically rename to avoid partial reads
            temp_file = str(self.debug_file) + ".tmp"
            with open(temp_file, "w") as f:
                json.dump(debug_info, f, indent=2)
            os.replace(temp_file, self.debug_file)
            self._file_failures, self._file_error = 0, None
        except OSError as e:
            self._file_failures += 1
            if self._file_failures == self.FILE_TRIES:
                self._file_error = str(e)
                print(f"Cannot write {self.debug_file}: {e}", file=sys.stderr)

    def _start_tcp_server(self):
        """Start TCP server to accept GPSD connections. Raises OSError if the port is taken."""
        self.tcp_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # On Windows SO_REUSEADDR would let two converters use the port at the same time
        option = socket.SO_EXCLUSIVEADDRUSE if self.is_windows else socket.SO_REUSEADDR
        self.tcp_server.setsockopt(socket.SOL_SOCKET, option, 1)
        self.tcp_server.bind(('127.0.0.1', self.TCP_PORT))
        self.tcp_server.listen(5)
        self.tcp_server.setblocking(False)
        print(f"TCP server listening on port {self.TCP_PORT}", file=sys.stderr)

    def _stop_tcp_server(self):
        """Stop TCP server and close all connections."""
        for connection in (*self.tcp_clients, self.tcp_server):
            if connection:
                connection.close()
        self.tcp_clients.clear()

    def _check_clients(self):
        """Accept new connections and drop closed ones."""
        try:
            while True:
                client, addr = self.tcp_server.accept()
                client.settimeout(1)  # one that stops reading must not hold up the others
                self.tcp_clients.append(client)
                print(f"Client connected from {addr}: {len(self.tcp_clients)} total clients", file=sys.stderr)
        except OSError:
            pass  # nobody is waiting
        if self.tcp_clients:
            for client in select.select(self.tcp_clients, [], [], 0)[0]:
                try:
                    if not client.recv(4096):  # what gpsd sends to its receivers is ignored
                        self._drop_client(client)
                except OSError:
                    self._drop_client(client)
        self._report()

    def _drop_client(self, client):
        client.close()
        self.tcp_clients.remove(client)
        print("Client disconnected", file=sys.stderr)

    def _send_to_clients(self, data: str):
        """Send data to all connected TCP clients."""
        self._check_clients()
        for client in list(self.tcp_clients):
            try:
                client.sendall(data.encode("utf-8"))
            except OSError:
                self._drop_client(client)


def follow_parent(commands: queue.SimpleQueue):
    """Take commands for the receiver from gpsd Manager, one JSON string per line on standard input.

    End when gpsd Manager does, however that happens: its end of standard input then closes.
    """
    def wait():
        try:
            for line in sys.stdin.buffer:
                commands.put(json.loads(line))
        finally:
            os._exit(0)
    threading.Thread(target=wait, daemon=True).start()


if __name__ == "__main__":
    import argparse

    default_port = "COM3" if platform.system() == "Windows" else "/dev/ttyUSB0"

    parser = argparse.ArgumentParser(description="Convert GPS data to NMEA")
    parser.add_argument("--port", default=default_port, help=f"Serial port (default: {default_port})")
    parser.add_argument("--baudrate", type=int, default=9600, help="Baud rate (default: 9600)")
    parser.add_argument("--mode", default="tcp", choices=["tcp"],
                        help="Output mode (TCP only)")
    parser.add_argument("--parser", default="mcode", choices=["mcode", "gps_print"],
                        help="GPS data format parser (default: mcode)")
    parser.add_argument("--manual-position", help="Manual position JSON: {\"lat\": ..., \"lon\": ..., \"alt\": ..., \"speed_ms\": ...}")

    parser.add_argument("--exit-with-parent", action="store_true", help="End when standard input closes")

    args = parser.parse_args()

    manual_pos = None
    if args.manual_position:
        try:
            manual_pos = json.loads(args.manual_position)
        except json.JSONDecodeError as e:
            print(f"Invalid manual position JSON: {e}", file=sys.stderr)
            sys.exit(1)

    converter = MCODEConverter(args.port, args.baudrate, None, args.mode, manual_pos, args.parser)
    if args.exit_with_parent:
        follow_parent(converter.commands)
    sys.exit(converter.run())
