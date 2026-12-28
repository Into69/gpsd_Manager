"""Convert MCODE serial GPS data to NMEA format for gpsd consumption."""

import json
import math
import os
import platform
import re
import serial
import socket
import sys
import time
from collections import deque
from datetime import datetime

from gps_time import GpsClock, parse_utc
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
    """

    PART = re.compile(r"\$(MCODE|MCODESETTINGS)(\d+)/(\d+),([^$]*)$")

    def __init__(self):
        super().__init__()
        self._parts: dict[str, list[str]] = {}
        self._settings: dict = {}  # of the set being received

    def feed_line(self, line: str) -> dict | None:
        match = self.PART.search(line)
        if not match:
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
        return self._parse_position(fields, settings)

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
            "alt": _number(fields, 2) if has_fix else None,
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
        fix = count(r'Fix:(\d+)')  # 0=Acquiring, 1=2D fix, 2=3D fix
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
        geoid = "0,M" if altitude else ","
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


class MCODEConverter:
    """Main converter: reads GPS data from serial, outputs NMEA."""

    TCP_PORT = 2948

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
        self.course = CourseEstimator()
        self.lines = LineBuffer()
        self.tcp_server = None
        self.tcp_clients = []
        self.serial_data_lines = []  # Buffer of all serial data lines (max 1000)

    def run(self):
        """Main loop: read from serial or manual position, convert, output."""
        if self.manual_position:
            self._run_manual_mode()
        else:
            self._run_serial_mode()

    def _run_manual_mode(self):
        """Output NMEA from manually set position via TCP."""
        self._start_tcp_server()
        try:
            self.running = True
            print(f"MCODE converter: manual position mode, TCP server on port {self.TCP_PORT}", file=sys.stderr)
            while self.running:
                try:
                    self._publish("manual position", self.manual_position, self.clock.computer_time())
                    time.sleep(1)
                except Exception as e:
                    print(f"Manual mode error: {e}", file=sys.stderr)
                    time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        finally:
            self.running = False
            self._stop_tcp_server()

    def _run_serial_mode(self):
        """Read from serial port and output NMEA via TCP."""
        try:
            ser = serial.Serial(self.port, self.baudrate, timeout=1)
        except serial.SerialException as e:
            print(f"Failed to open {self.port}: {e}", file=sys.stderr)
            return

        # Send enable/disable commands to the device
        try:
            if self.parser_type == "gps_print":
                enable_cmd = "gps print enable\r\n"
                disable_cmd = "mcode atak disable\r\n"
            else:
                enable_cmd = "mcode atak enable\r\n"
                disable_cmd = "gps print disable\r\n"

            # Send disable command first to ensure clean state
            ser.write(disable_cmd.encode("utf-8"))
            ser.flush()
            print(f"Sent disable command: {disable_cmd.strip()}", file=sys.stderr)
            time.sleep(0.2)

            # Then send enable command
            ser.write(enable_cmd.encode("utf-8"))
            ser.flush()
            print(f"Sent enable command: {enable_cmd.strip()}", file=sys.stderr)
            time.sleep(0.5)
        except Exception as e:
            print(f"Warning: Failed to send setup commands: {e}", file=sys.stderr)

        # Start TCP server
        self._start_tcp_server()

        try:
            self.running = True
            print(f"MCODE converter: reading from {self.port}, streaming NMEA via TCP port {self.TCP_PORT}", file=sys.stderr)

            while self.running:
                try:
                    if ser.in_waiting:
                        self._receive(ser.read(ser.in_waiting))
                    else:
                        time.sleep(0.01)
                except Exception as e:
                    print(f"Conversion error: {e}", file=sys.stderr)
                    time.sleep(0.1)
        except KeyboardInterrupt:
            pass
        finally:
            self.running = False
            ser.close()
            self._stop_tcp_server()

    def _open_output(self):
        """Open output stream (file-based for simplicity)."""
        if not self.output_path:
            return sys.stdout

        print(f"Opening output file: {self.output_path}", file=sys.stderr)
        try:
            f = open(self.output_path, "w", buffering=1)
            # Set world-readable permissions on Linux
            if not self.is_windows:
                try:
                    os.chmod(self.output_path, 0o666)
                except OSError:
                    pass
            return f
        except Exception as e:
            print(f"Failed to open output: {e}", file=sys.stderr)
            return sys.stdout

    def _receive(self, data: bytes):
        """Handle whatever arrived; only complete lines count."""
        for line in self.lines.feed(data):
            self._add_serial_line(line)
            parsed = self.parser.feed_line(line)
            if parsed:
                parsed["course"] = self.course.update(time.monotonic(), parsed["lat"], parsed["lon"],
                                                      parsed.get("h_accuracy_m"))
                self._publish(line, parsed, self._receiver_time(parsed))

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
        """Write debug info to JSON file."""
        try:
            debug_info = {
                "timestamp": datetime.now().isoformat(),
                "raw_mcode": raw_line,
                "parsed_fields": parsed,
                "time": time_info,
                "nmea_gga": nmea_gga.strip(),
                "nmea_rmc": nmea_rmc.strip(),
                "serial_data_buffer": self.serial_data_lines[-100:],  # Include last 100 lines for performance
            }
            # Write to temp file first, then atomically rename to avoid partial reads
            temp_file = str(self.debug_file) + ".tmp"
            with open(temp_file, "w") as f:
                json.dump(debug_info, f, indent=2)
            os.replace(temp_file, self.debug_file)
        except Exception:
            pass  # Silently ignore debug write errors

    def _start_tcp_server(self):
        """Start TCP server to accept GPSD connections."""
        try:
            self.tcp_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.tcp_server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.tcp_server.bind(('127.0.0.1', self.TCP_PORT))
            self.tcp_server.listen(5)
            self.tcp_server.settimeout(0.1)  # Non-blocking with timeout
            print(f"TCP server listening on port {self.TCP_PORT}", file=sys.stderr)
        except Exception as e:
            print(f"Failed to start TCP server: {e}", file=sys.stderr)

    def _stop_tcp_server(self):
        """Stop TCP server and close all connections."""
        for client in self.tcp_clients:
            try:
                client.close()
            except OSError:
                pass
        self.tcp_clients.clear()
        if self.tcp_server:
            try:
                self.tcp_server.close()
            except OSError:
                pass

    def _accept_clients(self):
        """Accept any new client connections."""
        if not self.tcp_server:
            return
        try:
            while True:
                client, addr = self.tcp_server.accept()
                client.settimeout(None)
                self.tcp_clients.append(client)
                print(f"Client connected from {addr}: {len(self.tcp_clients)} total clients", file=sys.stderr)
        except socket.timeout:
            pass
        except Exception as e:
            print(f"Error accepting client: {e}", file=sys.stderr)

    def _send_to_clients(self, data: str):
        """Send data to all connected TCP clients."""
        if not self.tcp_server:
            return

        # Accept any new connections first
        self._accept_clients()

        # Send data to all connected clients
        dead_clients = []
        data_bytes = data.encode('utf-8')
        for i, client in enumerate(self.tcp_clients):
            try:
                client.sendall(data_bytes)
            except (BrokenPipeError, OSError) as e:
                dead_clients.append(i)
                print(f"Client {i} disconnected", file=sys.stderr)

        # Remove dead clients
        for i in reversed(dead_clients):
            try:
                self.tcp_clients[i].close()
            except OSError:
                pass
            self.tcp_clients.pop(i)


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

    args = parser.parse_args()

    manual_pos = None
    if args.manual_position:
        try:
            manual_pos = json.loads(args.manual_position)
        except json.JSONDecodeError as e:
            print(f"Invalid manual position JSON: {e}", file=sys.stderr)
            sys.exit(1)

    converter = MCODEConverter(args.port, args.baudrate, None, args.mode, manual_pos, args.parser)
    converter.run()
