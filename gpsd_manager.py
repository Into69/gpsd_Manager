"""GPSD Manager - FastAPI web application for managing a local gpsd instance."""

import asyncio
import glob
import json
import logging
import logging.handlers
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import detect
import health
import remote_gpsd
from average import PositionAverage
from gps_time import describe, network_time_synced, parse_utc
from storage import config_dir, debug_file, read_json, take_over, write_json
from system_clock import SystemClock
from terminal import LINE_ENDS, SerialTerminal, check_command

__version__ = "1.5.0"  # shown in the title bar: raise it with every release

IS_WINDOWS = platform.system() == "Windows"
IS_LINUX = platform.system() == "Linux"

# Setup logging to file in same directory as this script
log_file = str(Path(__file__).parent / "gpsd_manager.log")
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        # delay: on Windows a file that a second process also has open cannot be renamed
        logging.handlers.RotatingFileHandler(log_file, maxBytes=1_000_000, backupCount=1, delay=True),
        logging.StreamHandler(sys.stderr)
    ]
)
logger = logging.getLogger(__name__)
# Suppress debug messages from watchfiles (file monitor) and asyncio
logging.getLogger('watchfiles').setLevel(logging.WARNING)
logging.getLogger('asyncio').setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# Core gpsd management
# ---------------------------------------------------------------------------

# What the API accepts as a device: anything else could add settings or options for gpsd, which runs as root
DEVICE_NAME = re.compile(r"(/dev/|(tcp|udp|gpsd|ntrip|dgpsip|nmea2000)://)[A-Za-z0-9_\[][A-Za-z0-9._:/@#=+~%\[\]-]*", re.ASCII)


def check_devices(devices) -> str | None:
    """What is wrong with a list of devices for gpsd, or None."""
    if not isinstance(devices, list):
        return "Devices must be a list"
    for device in devices:
        if not isinstance(device, str) or not DEVICE_NAME.fullmatch(device) or ".." in device:
            return f"Not a valid device: {str(device)[:100]!r}"
        if device.startswith(remote_gpsd.SCHEME) and (problem := remote_gpsd.check_source(device)):
            return problem
    return None


@dataclass
class GpsdStatus:
    installed: bool = False
    running: bool = False
    pid: int | None = None
    version: str | None = None
    devices: list[str] = field(default_factory=list)
    configured: list[str] = field(default_factory=list)
    servers: list[dict] = field(default_factory=list)  # other gpsd servers that it reads from
    errors: list[str] = field(default_factory=list)
    options: dict = field(default_factory=dict)
    has_permissions: bool = False
    gpsd_path: str | None = None


class GpsdManager:
    """Manages a local gpsd instance."""

    GPSD_DEFAULT_OPTIONS = {
        "-n": {"description": "Don't wait for a client to connect before polling GPS", "enabled": False},
        "-N": {"description": "Run in foreground (don't daemonize)", "enabled": False},
        "-G": {"description": "Listen on all interfaces, not just localhost", "enabled": False},
        "-b": {"description": "Read-only mode (no device writes)", "enabled": False},
    }

    GPSD_CONF_PATH = "/etc/default/gpsd"
    GPSD_SYSTEMD_SERVICE = "gpsd"
    MANUAL_POSITION_FILE = config_dir() / "manual_position.json"
    OLD_POSITION_NAME = "manual_gps_position.json"  # in the temp folder, until December 2026

    def __init__(self):
        self.errors: list[str] = []
        self.options: dict = {k: dict(v) for k, v in self.GPSD_DEFAULT_OPTIONS.items()}
        self.manual_position: dict | None = None
        self._config_lock = threading.Lock()  # the API runs in several threads
        self._load_config()
        self._load_manual_position()

    def _run(self, cmd: list[str], check: bool = False, timeout: int = 10) -> subprocess.CompletedProcess:
        """Run a shell command and return the result."""
        try:
            return subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout, check=check,
            )
        except subprocess.TimeoutExpired:
            self.errors.append(f"Command timed out: {' '.join(cmd)}")
            return subprocess.CompletedProcess(cmd, returncode=-1, stdout="", stderr="Timeout")
        except subprocess.CalledProcessError as e:
            self.errors.append(f"Command failed: {' '.join(cmd)}: {e.stderr}")
            return subprocess.CompletedProcess(cmd, returncode=e.returncode, stdout=e.stdout, stderr=e.stderr)
        except FileNotFoundError:
            self.errors.append(f"Command not found: {cmd[0]}")
            return subprocess.CompletedProcess(cmd, returncode=-1, stdout="", stderr=f"{cmd[0]} not found")

    def _expand_flags(self, args: list[str]) -> set[str]:
        """Expand combined flags like '-Gn' into individual flags {'-G', '-n'}."""
        expanded = set()
        for arg in args:
            if arg.startswith("-") and len(arg) > 2 and not arg.startswith("--"):
                for char in arg[1:]:
                    expanded.add(f"-{char}")
            else:
                expanded.add(arg)
        return expanded

    def _apply_flags(self, flags: set[str]):
        """Reset all options then enable only those present in flags."""
        for flag in self.options:
            self.options[flag]["enabled"] = flag in flags

    def _load_config(self):
        """Load saved options from /etc/default/gpsd if it exists."""
        conf = Path(self.GPSD_CONF_PATH)
        if not conf.exists():
            return
        try:
            content = conf.read_text()
            match = re.search(r'GPSD_OPTIONS="([^"]*)"', content)
            if match:
                flags = self._expand_flags(match.group(1).split())
                self._apply_flags(flags)
        except OSError:
            pass

    def _load_manual_position(self):
        """Load saved manual GPS position."""
        take_over(self.MANUAL_POSITION_FILE, self.OLD_POSITION_NAME)
        position = read_json(self.MANUAL_POSITION_FILE)
        self.manual_position = clean_position(position) if check_position(position) is None else None

    def save_manual_position(self, position: dict | None) -> tuple[bool, str]:
        """Save manual GPS position, None for none."""
        try:
            write_json(self.MANUAL_POSITION_FILE, position)
        except OSError as e:
            return False, f"Position not saved: {e}"
        self.manual_position = position
        return True, "Position saved"

    def service_state(self) -> str:
        """As systemd says: active, inactive (stopped), failed (ended by itself) and others."""
        return self._run(["systemctl", "is-active", self.GPSD_SYSTEMD_SERVICE]).stdout.strip()

    def is_active(self) -> bool:
        """Whether the gpsd service runs."""
        return self.service_state() == "active"

    def sync_options_from_running(self):
        """Read the running gpsd process's command line and sync options to match."""
        # Try to get PID from systemd
        result = self._run(["systemctl", "show", self.GPSD_SYSTEMD_SERVICE, "--property=MainPID"])
        if result.returncode != 0:
            return
        match = re.search(r"MainPID=(\d+)", result.stdout)
        if not match or match.group(1) == "0":
            return

        pid = match.group(1)
        cmdline_path = Path(f"/proc/{pid}/cmdline")
        if not cmdline_path.exists():
            return

        try:
            raw = cmdline_path.read_bytes()
            args = raw.decode("utf-8", errors="replace").split("\x00")
        except OSError:
            return

        self._apply_flags(self._expand_flags(args))

    def get_configured_devices(self) -> list[str]:
        """Return the device paths currently set in /etc/default/gpsd."""
        conf = Path(self.GPSD_CONF_PATH)
        if not conf.exists():
            return []
        try:
            content = conf.read_text()
            match = re.search(r'DEVICES="([^"]*)"', content)
            if match and match.group(1).strip():
                return match.group(1).strip().split()
        except OSError:
            pass
        return []

    def check_installed(self) -> tuple[bool, str | None, str | None]:
        """Check if gpsd is installed and return (installed, version, path)."""
        gpsd_path = shutil.which("gpsd")
        if not gpsd_path:
            return False, None, None

        result = self._run(["gpsd", "-V"])
        version = None
        if result.returncode == 0:
            match = re.search(r"(\d+\.\d+)", result.stdout)
            if match:
                version = match.group(1)
        return True, version, gpsd_path

    def check_permissions(self) -> tuple[bool, list[str]]:
        """Check if we have permissions to manage gpsd."""
        issues = []

        uid = os.getuid()
        if uid != 0:
            result = self._run(["sudo", "-n", "systemctl", "status", self.GPSD_SYSTEMD_SERVICE])
            if result.returncode != 0 and "password" in result.stderr.lower():
                issues.append("Not running as root and passwordless sudo not available for systemctl")

        return len(issues) == 0, issues

    def get_status(self) -> GpsdStatus:
        """Get the full status of gpsd."""
        status = GpsdStatus()
        self.errors.clear()

        status.installed, status.version, status.gpsd_path = self.check_installed()
        if not status.installed:
            self.errors.append("gpsd is not installed. Install with: sudo apt install gpsd gpsd-clients")
            status.errors = list(self.errors)
            return status

        status.has_permissions, perm_issues = self.check_permissions()
        if perm_issues:
            self.errors.extend(perm_issues)

        status.running = self.is_active()

        if status.running:
            result = self._run(["systemctl", "show", self.GPSD_SYSTEMD_SERVICE, "--property=MainPID"])
            if result.returncode == 0:
                match = re.search(r"MainPID=(\d+)", result.stdout)
                if match and match.group(1) != "0":
                    status.pid = int(match.group(1))

        status.devices = self._get_active_devices()
        status.configured = self.get_configured_devices()
        status.options = self.options
        status.errors = list(self.errors)
        return status

    def _get_active_devices(self) -> list[str]:
        """Query gpsd for currently active devices."""
        result = self._run(["gpspipe", "-w", "-n", "5"], timeout=5)
        devices = set()
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                try:
                    data = json.loads(line)
                    if data.get("class") == "DEVICES":
                        for dev in data.get("devices", []):
                            path = dev.get("path")
                            if path:
                                devices.add(path)
                    elif data.get("class") == "DEVICE":
                        path = data.get("path")
                        if path:
                            devices.add(path)
                except json.JSONDecodeError:
                    continue
        # Named as configured, which may be with or without the device on another server
        names = {remote_gpsd.split_device(path)[0]: path for path in self.get_configured_devices()}
        return sorted({names.get(source, source) for source in (remote_gpsd.split_device(path)[0] for path in devices)})

    def discover_devices(self) -> list[dict]:
        """Discover available serial/USB GPS devices on the system."""
        if IS_WINDOWS:
            return self._discover_devices_windows()
        else:
            return self._discover_devices_linux()

    def _discover_devices_windows(self) -> list[dict]:
        """Discover COM ports on Windows."""
        devices = []
        try:
            import winreg
            # Check HKEY_LOCAL_MACHINE\HARDWARE\DEVICEMAP\SERIALCOMM
            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM")
            i = 0
            while True:
                try:
                    name, port, _ = winreg.EnumValue(key, i)
                    devices.append({
                        "path": port,
                        "type": "serial",
                        "description": name.replace("\\", " "),
                    })
                    i += 1
                except OSError:
                    break
            winreg.CloseKey(key)
        except Exception:
            pass

        # Also check common COM ports
        for i in range(1, 9):
            com_port = f"COM{i}"
            if not any(d["path"] == com_port for d in devices):
                try:
                    # Try to open it to see if it exists
                    import serial
                    ser = serial.Serial(com_port, timeout=0.1)
                    ser.close()
                    devices.append({
                        "path": com_port,
                        "type": "serial",
                        "description": "Serial Port",
                    })
                except Exception:
                    pass

        return sorted(devices, key=lambda d: d["path"])

    def _discover_devices_linux(self) -> list[dict]:
        """Discover serial devices on Linux."""
        devices = []
        serial_paths = ["/dev/ttyUSB*", "/dev/ttyACM*", "/dev/ttyS*", "/dev/ttyAMA*", "/dev/gps*", "/dev/pps*"]

        for pattern in serial_paths:
            for path in sorted(glob.glob(pattern)):
                info = {"path": path, "type": "serial", "description": ""}
                result = self._run(["udevadm", "info", "--name", path, "--query=property"])
                if result.returncode == 0:
                    props = {}
                    for line in result.stdout.splitlines():
                        if "=" in line:
                            k, v = line.split("=", 1)
                            props[k] = v
                    vendor = props.get("ID_VENDOR", "")
                    model = props.get("ID_MODEL", "")
                    if vendor or model:
                        info["description"] = f"{vendor} {model}".strip()
                devices.append(info)

        return devices

    # See gpsd JSON protocol docs (TPV.status field)
    _STATUS_MAP = {
        1: "Normal", 2: "DGPS", 3: "RTK Fixed", 4: "RTK Float",
        5: "DR", 6: "GNSS+DR", 7: "Time only", 8: "Simulated", 9: "P(Y)",
    }

    # gpsd gnssid -> human name (NMEA 0183 v4.10 / u-blox)
    _GNSS_NAMES = {
        0: "GPS", 1: "SBAS", 2: "Galileo", 3: "BeiDou",
        4: "IMES", 5: "QZSS", 6: "GLONASS", 7: "NavIC",
    }

    @classmethod
    def _parse_tpv(cls, data: dict, result: dict):
        mode = data.get("mode", 0)
        result["fix"] = {0: "Unknown", 1: "No fix", 2: "2D fix", 3: "3D fix"}.get(mode, "Unknown")
        status = data.get("status")
        result["status"] = cls._STATUS_MAP.get(status) if status else None
        result["lat"] = data.get("lat")
        result["lon"] = data.get("lon")
        result["alt"] = data.get("altHAE", data.get("alt"))
        result["alt_msl"] = data.get("altMSL")
        result["geoid_sep"] = data.get("geoidSep")
        result["speed"] = data.get("speed")
        result["track"] = data.get("track")
        result["magtrack"] = data.get("magtrack")
        result["magvar"] = data.get("magvar")
        result["climb"] = data.get("climb")
        result["time"] = data.get("time")
        for k in ("epx", "epy", "epv", "eps", "ept", "epd", "epc"):
            result[k] = data.get(k)

    @classmethod
    def _aggregate_sky(cls, sky_list: list[dict], result: dict):
        """Combine one or more SKY messages (gpsd emits one per talker)."""
        # Take the most recently-seen value for each DOP
        for sky in sky_list:
            for dop in ("hdop", "pdop", "vdop", "tdop", "gdop"):
                if sky.get(dop) is not None:
                    result[dop] = sky[dop]

        # Dedupe satellites across messages by (gnssid, PRN)
        merged: dict = {}
        for sky in sky_list:
            for s in sky.get("satellites", []):
                key = (s.get("gnssid"), s.get("PRN"))
                merged[key] = s
        sats = list(merged.values())

        if sats:
            result["satellites_visible"] = len(sats)
            result["satellites_used"] = sum(1 for s in sats if s.get("used"))
        else:
            # Fall back to summed nSat/uSat if the device didn't include
            # a satellites array (e.g., GGA-only NMEA)
            result["satellites_visible"] = sum(s.get("nSat", 0) for s in sky_list) or None
            result["satellites_used"] = sum(s.get("uSat", 0) for s in sky_list) or None

        snr_values = [s["ss"] for s in sats if s.get("ss") is not None and s["ss"] > 0]
        if snr_values:
            result["snr_min"] = min(snr_values)
            result["snr_max"] = max(snr_values)
            result["snr_avg"] = round(sum(snr_values) / len(snr_values), 1)

        constellations: dict = {}
        sat_list = []
        for s in sats:
            name = cls._GNSS_NAMES.get(s.get("gnssid"), "Other")
            c = constellations.setdefault(name, {"used": 0, "visible": 0})
            c["visible"] += 1
            if s.get("used"):
                c["used"] += 1
            sat_list.append({
                "prn": s.get("PRN"),
                "gnss": name,
                "elev": s.get("el"),
                "az": s.get("az"),
                "ss": s.get("ss"),
                "used": bool(s.get("used")),
            })
        result["constellations"] = constellations
        result["satellites"] = sorted(sat_list, key=lambda x: (x["gnss"], x["prn"] or 0))

    _RECEIVER_RESET_PRESETS = {
        "hot": "HOTBOOT",
        "warm": "WARMBOOT",
        "cold": "COLDBOOT",
    }

    def restart_receiver(self, mode: str) -> tuple[bool, str]:
        """Send a hot/warm/cold reset to a u-blox receiver via ubxtool."""
        preset = self._RECEIVER_RESET_PRESETS.get(mode)
        if not preset:
            return False, f"Unknown restart mode: {mode}"
        if not shutil.which("ubxtool"):
            return False, "ubxtool not found (install gpsd-clients)"

        result = self._run(["ubxtool", "-p", preset], timeout=10)
        if result.returncode != 0:
            err = result.stderr.strip() or result.stdout.strip() or "failed"
            return False, f"ubxtool -p {preset} failed: {err}"
        return True, f"{mode.capitalize()} restart sent. Receiver re-acquiring satellites."

    def enable_satellite_reporting(self) -> tuple[bool, str]:
        """Enable the standard NMEA set on a u-blox device and persist to flash.

        `ubxtool -e NMEA` turns on the standard set (GGA, GSA, GSV, RMC, VTG)
        in RAM. `ubxtool -p SAVE` then writes the config to BBR/flash so it
        survives a power cycle.
        """
        if not shutil.which("ubxtool"):
            return False, "ubxtool not found (install gpsd-clients)"

        result = self._run(["ubxtool", "-e", "NMEA"], timeout=10)
        if result.returncode != 0:
            err = result.stderr.strip() or result.stdout.strip() or "failed"
            return False, f"ubxtool -e NMEA failed: {err}"

        save = self._run(["ubxtool", "-p", "SAVE"], timeout=10)
        if save.returncode != 0:
            return True, "Enabled NMEA (GGA/GSA/GSV/RMC/VTG), but failed to persist — will reset on power cycle."
        return True, "Enabled NMEA (GGA/GSA/GSV/RMC/VTG) and saved to receiver flash."

    def get_logs(self, lines: int = 100) -> str:
        """Get recent gpsd log entries from journald."""
        result = self._run(["journalctl", "-u", self.GPSD_SYSTEMD_SERVICE, "-n", str(lines), "--no-pager"])
        if result.returncode == 0:
            return result.stdout
        return f"Could not retrieve logs: {result.stderr}"

    def restart(self) -> tuple[bool, str]:
        """Restart the gpsd service and reload config."""
        result = self._run(["sudo", "systemctl", "restart", self.GPSD_SYSTEMD_SERVICE], timeout=15)
        if result.returncode == 0:
            self._load_config()
            return True, "gpsd restarted successfully"
        return False, f"Failed to restart gpsd: {result.stderr}"

    def stop(self) -> tuple[bool, str]:
        """Stop the gpsd service."""
        result = self._run(["sudo", "systemctl", "stop", self.GPSD_SYSTEMD_SERVICE], timeout=15)
        if result.returncode == 0:
            return True, "gpsd stopped successfully"
        return False, f"Failed to stop gpsd: {result.stderr}"

    def start(self) -> tuple[bool, str]:
        """Start the gpsd service."""
        result = self._run(["sudo", "systemctl", "start", self.GPSD_SYSTEMD_SERVICE], timeout=15)
        if result.returncode == 0:
            return True, "gpsd started successfully"
        return False, f"Failed to start gpsd: {result.stderr}"

    def set_option(self, flag: str, enabled: bool) -> tuple[bool, str]:
        """Enable or disable a gpsd option and update the config file."""
        if flag not in self.options:
            return False, f"Unknown option: {flag}"

        self.options[flag]["enabled"] = enabled
        success, msg = self._write_config()
        if not success:
            return False, msg
        return True, f"Option {flag} {'enabled' if enabled else 'disabled'}. Restart gpsd to apply."

    def set_devices(self, device_paths: list[str]) -> tuple[bool, str]:
        """Set the GPS device paths in the gpsd config."""
        success, msg = self._write_config(devices=device_paths)
        if not success:
            return False, msg
        return True, f"Devices updated: {', '.join(device_paths) or '(none)'}. Restart gpsd to apply."

    def _write_config(self, devices: list[str] | None = None) -> tuple[bool, str]:
        """Write the current options and devices to /etc/default/gpsd."""
        with self._config_lock:
            return self._write_config_locked(devices)

    def _write_config_locked(self, devices: list[str] | None) -> tuple[bool, str]:
        # Also for names that were in the file already: nothing may end the quotes or start an option
        for device in devices or []:
            if not re.fullmatch(r"[!#%-&(-\[\]-_a-~]+", device) or device.startswith("-"):
                return False, f"Not a valid device: {device[:100]!r}"

        conf = Path(self.GPSD_CONF_PATH)

        active_flags = [f for f, v in self.options.items() if v["enabled"]]
        options_list = list(active_flags)

        try:
            if conf.exists():
                content = conf.read_text()
            else:
                content = '# Default settings for gpsd\nSTART_DAEMON="true"\nGPSD_OPTIONS=""\nDEVICES=""\nUSBAUTO="true"\n'
        except OSError:
            content = '# Default settings for gpsd\nSTART_DAEMON="true"\nGPSD_OPTIONS=""\nDEVICES=""\nUSBAUTO="true"\n'

        # All devices (file and network) go in DEVICES line
        # GPSD_OPTIONS is only for flags like -n, -G, etc.
        all_devices = devices if devices is not None else []
        options_str = " ".join(options_list)

        if re.search(r'GPSD_OPTIONS=', content):
            content = re.sub(r'GPSD_OPTIONS="[^"]*"', f'GPSD_OPTIONS="{options_str}"', content)
        else:
            content += f'\nGPSD_OPTIONS="{options_str}"\n'

        if devices is not None:
            devices_str = " ".join(all_devices)
            if re.search(r'DEVICES=', content):
                content = re.sub(r'DEVICES="[^"]*"', f'DEVICES="{devices_str}"', content)
            else:
                content += f'\nDEVICES="{devices_str}"\n'

        try:
            proc = subprocess.run(
                ["sudo", "tee", self.GPSD_CONF_PATH],
                input=content, capture_output=True, text=True, timeout=5,
            )
        except subprocess.TimeoutExpired:
            return False, "sudo did not answer, it probably waits for a password. deploy/install.sh sets this up."
        except OSError as e:
            return False, f"Failed to write config: {e}"
        if proc.returncode != 0:
            return False, f"Failed to write config: {proc.stderr}"

        # Verify the file was written correctly
        try:
            written_content = proc.stdout
            if "tcp://" in written_content or "udp://" in written_content:
                return True, f"Config updated with network device(s)"
            elif devices:
                return True, f"Config updated: {', '.join(devices)}"
            else:
                return True, "Config updated"
        except Exception:
            return True, "Config updated"

    def get_config(self) -> dict:
        """Read and return the current /etc/default/gpsd config."""
        conf = Path(self.GPSD_CONF_PATH)
        result = {}
        if not conf.exists():
            return {"exists": False}

        try:
            content = conf.read_text()
            result["exists"] = True
            result["raw"] = content

            for key in ["START_DAEMON", "GPSD_OPTIONS", "DEVICES", "USBAUTO"]:
                match = re.search(rf'{key}="([^"]*)"', content)
                if match:
                    result[key.lower()] = match.group(1)
        except OSError as e:
            result["exists"] = False
            result["error"] = str(e)
        return result


# ---------------------------------------------------------------------------
# MCODE converter management
# ---------------------------------------------------------------------------

CONVERTER_DEVICE = "tcp://127.0.0.1:2948"


def stable_port_name(port: str) -> str:
    """The /dev/serial/by-id/ name of a port: ttyACM0 can be ttyACM1 after the next start."""
    try:
        for link in sorted(Path("/dev/serial/by-id").iterdir()):
            if os.path.realpath(link) == os.path.realpath(port):
                return str(link)
    except OSError:
        pass
    return port


def check_position(position) -> str | None:
    """What is wrong with a position entered by hand, or None."""
    limits = {"lat": 90, "lon": 180, "alt": 100000}
    if not isinstance(position, dict):
        return "Position missing"
    for key, limit in limits.items():
        value = position.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not abs(value) <= limit:
            return f"Invalid value for {key}"
    speed = position.get("speed_ms", 0)
    if isinstance(speed, bool) or not isinstance(speed, (int, float)) or not 0 <= speed <= 10000:
        return "Invalid value for speed_ms"
    return None


def clean_position(position: dict) -> dict:
    """Only what belongs to a manual position. Anything else would reach the converter unchecked."""
    return {"speed_ms": 0, **{k: position[k] for k in ("lat", "lon", "alt", "speed_ms") if k in position}}


class MCODEConverterManager:
    """Runs the converter as a subprocess and keeps it running for as long as the user wants it."""

    CONFIG_FILE = config_dir() / "converter.json"
    OLD_CONFIG_NAME = "mcode_converter_config.json"  # in the temp folder, until December 2026
    MAX_PAUSE_S = 30
    GPSD_CONNECT_S = 3  # gpsd gets this long to connect by itself
    GPSD_RETRY_S = 15  # longer than systemd's limit of 5 starts in 10 s
    GPSD_TRIES = 3
    SETUP_PAUSE_S, SETUP_TRIES = 5, 7  # setting up gpsd: again after 5, 10, 20 ... s, for about 5 minutes
    GPSD_DATA_S = 8  # gpsd must pass on the converter's data within this time
    OLD_RAN_S = 120  # an old version that wrote data this recently was running until the update
    RAW_KEEP_S = 600
    RAW_MAX_LINES = 20000

    def __init__(self):
        self.process: subprocess.Popen | None = None
        self.process_mode: str | None = None  # "serial" or "manual"
        self.converter_state: dict = {}  # what the converter last reported
        self.raw_lines: deque[tuple[float, float, str]] = deque()  # monotonic and Unix time of arrival, line
        self.errors: list[str] = []
        self.save_error: str | None = None
        self.serial_port: str | None = None  # until the user has chosen one
        self.baudrate: int = 9600
        self.parser_type: str = "mcode"
        self.add_to_gpsd_on_start: bool = False
        # What the user wants, whether or not it runs at the moment. The manual position goes first.
        self.serial_wanted: bool = False
        self.manual_wanted: bool = False
        self.other_devices: list[str] | None = None  # gpsd's devices, set aside for a manual position
        self.output_path = CONVERTER_DEVICE
        self.output_mode = "tcp"
        self._lock = threading.RLock()  # held while starting and stopping
        self._command_lock = threading.Lock()
        self._closing = threading.Event()
        self._supervisor: threading.Thread | None = None
        self._gpsd_check_at: float | None = None
        self._gpsd_tries = 0
        self._gpsd_setup_due = False  # the user's request was not finished: gpsd is not set up yet
        self._gpsd_setup_failures, self._gpsd_setup_at = 0, 0.0
        self._data_since: float | None = None  # when this converter's first set arrived
        self._load_config()

    # --- Settings ---

    def _load_config(self):
        """Load saved converter configuration."""
        take_over(self.CONFIG_FILE, self.OLD_CONFIG_NAME, self._convert_old_config)
        data = read_json(self.CONFIG_FILE)
        if not isinstance(data, dict):
            return
        self.serial_port = data.get("serial_port", self.serial_port)
        self.baudrate = data.get("baudrate", self.baudrate)
        self.parser_type = data.get("parser_type", self.parser_type)
        self.add_to_gpsd_on_start = data.get("add_to_gpsd_on_start", False)
        self.serial_wanted = data.get("enabled", False)
        self.manual_wanted = data.get("manual_enabled", False)
        self.other_devices = data.get("other_devices")

    def _convert_old_config(self, data):
        """Older versions did not save reliably what ran. The data they wrote last tells."""
        if not isinstance(data, dict):
            return {}
        try:
            ran = abs(time.time() - debug_file().stat().st_mtime) < self.OLD_RAN_S
        except OSError:
            ran = False
        last = read_json(debug_file()) if ran else None
        manual = isinstance(last, dict) and last.get("raw_mcode") == "manual position"
        return {**data, "enabled": ran and not manual, "manual_enabled": manual}

    def _save_config(self):
        """Save converter configuration."""
        try:
            write_json(self.CONFIG_FILE, {
                "serial_port": self.serial_port,
                "baudrate": self.baudrate,
                "parser_type": self.parser_type,
                "add_to_gpsd_on_start": self.add_to_gpsd_on_start,
                "enabled": self.serial_wanted,
                "manual_enabled": self.manual_wanted,
                "other_devices": self.other_devices,
            })
            self.save_error = None
        except OSError as e:
            self.save_error = f"Settings not saved, they will be lost at the next start: {e}"
            logger.error(self.save_error)

    def _reply(self, ok: bool, message: str) -> tuple[bool, str]:
        """The answer to the user, who must also learn that the settings were not saved."""
        return (False, f"{message}. {self.save_error}") if self.save_error else (ok, message)

    def _error(self, message: str):
        logger.error(message)
        self.errors.append(message)
        del self.errors[:-5]

    def wanted_mode(self) -> str | None:
        if self.manual_wanted and manager.manual_position:
            return "manual"
        return "serial" if self.serial_wanted and self.serial_port else None

    # --- Process ---

    def is_running(self) -> bool:
        process = self.process
        return process is not None and process.poll() is None

    def _spawn(self, mode: str) -> tuple[bool, str]:
        """Start the converter process and wait until it listens for gpsd."""
        stable = stable_port_name(self.serial_port) if self.serial_port else None
        if stable != self.serial_port:  # from older settings, or saved while it was unplugged
            self.serial_port = stable
            self._save_config()
        if mode == "serial":
            serial_terminal.close("Disconnected, as the converter uses the port now")
        cmd = [sys.executable, str(Path(__file__).parent / "mcode_converter.py"), "--exit-with-parent"]
        if mode == "manual":
            cmd += ["--port", "MANUAL", "--manual-position", json.dumps(manager.manual_position)]
        else:
            cmd += ["--port", self.serial_port, "--baudrate", str(self.baudrate), "--parser", self.parser_type]
        logger.info(f"Starting converter ({mode})")
        try:
            process = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        except OSError as e:
            self._error(f"Failed to start converter: {e}")
            return False, self.errors[-1]

        self.process, self.process_mode, self.converter_state = process, mode, {}
        self._data_since = None
        ready, last_lines = threading.Event(), deque(maxlen=1)
        threading.Thread(target=self._read_state, args=(process, ready), daemon=True).start()
        log_thread = threading.Thread(target=self._log_converter_output, args=(process, last_lines), daemon=True)
        log_thread.start()

        ready.wait(10)  # also set when the process ends
        if process.poll() is not None or not self.converter_state:
            self._terminate()
            log_thread.join(1)
            self._error(f"Converter failed to start: {last_lines[0] if last_lines else 'no answer'}")
            return False, self.errors[-1]
        self.errors.clear()
        return True, "Converter started"

    def _read_state(self, process: subprocess.Popen, ready: threading.Event):
        """Follow the state that the converter reports on its standard output."""
        for line in process.stdout:
            try:
                state = json.loads(line)
            except ValueError:
                continue
            if "line" in state:
                self._keep_raw_line(state["received"], state["line"])
                serial_terminal.add("received", state["line"], state["received"])
            elif "command" in state:
                if state["sent"]:
                    serial_terminal.add("sent", state["command"])
                else:
                    serial_terminal.add("info", f"Not sent, the receiver is not connected: {state['command']}")
            elif process is not self.process:
                continue
            elif "data" in state:
                gps_stream.receiver.receive(state["data"])
                info = state["data"].get("time") or {}
                utc = parse_utc(info.get("utc"))
                if utc and info.get("source") == "receiver":  # not the computer's own clock
                    system_clock.add_gps(utc.timestamp(), bool(info.get("trusted")), converter=True)
                self._data_since = self._data_since or time.monotonic()
            else:
                self.converter_state = state
                ready.set()
        ready.set()

    def _keep_raw_line(self, received: float, line: str):
        now = time.monotonic()
        self.raw_lines.append((now, received, line))
        while now - self.raw_lines[0][0] > self.RAW_KEEP_S or len(self.raw_lines) > self.RAW_MAX_LINES:
            self.raw_lines.popleft()

    def reads_receiver(self) -> bool:
        """Whether the serial port belongs to the converter, also while it starts again."""
        return self.wanted_mode() == "serial"

    def send_command(self, text: str) -> tuple[bool, str]:
        """Pass text on to the receiver. The converter reports whether it was sent."""
        process = self.process
        if self.process_mode != "serial" or not self.is_running():
            return False, "The converter is not running at the moment"
        try:
            with self._command_lock:
                process.stdin.write(json.dumps(text) + "\n")
                process.stdin.flush()
        except (OSError, ValueError) as e:
            return False, f"Not sent: {e}"
        return True, "Passed to the converter"

    def raw_data(self) -> str:
        """The receiver's lines of the last minutes, each after the computer's time of its arrival."""
        return "".join(f"{datetime.fromtimestamp(received, timezone.utc):%Y-%m-%dT%H:%M:%S.%f}"[:-4] + f"Z {line}\n"
                       for _, received, line in list(self.raw_lines))

    def line_age_s(self) -> float | None:
        """Seconds since the receiver's last line."""
        lines = self.raw_lines
        return time.monotonic() - lines[-1][0] if lines else None

    def _log_converter_output(self, process: subprocess.Popen, last_lines: deque):
        """Read and log converter subprocess stderr output."""
        for line in process.stderr:
            last_lines.append(line.rstrip())
            logger.info(f"[Converter] {line.rstrip()}")

    def _terminate(self):
        process, self.process, self.process_mode, self.converter_state = self.process, None, None, {}
        self._gpsd_check_at = None
        gps_stream.receiver.clear()
        if process is None:
            return
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    # --- Keeping it running ---

    def start_supervisor(self):
        """Start what the user wanted last time, in the background, and restart it if it ends."""
        self._closing.clear()
        self._supervisor = threading.Thread(target=self._supervise, daemon=True)
        self._supervisor.start()

    def shutdown(self):
        """Stop the converter without forgetting that the user wants it."""
        self._closing.set()
        if self._supervisor:
            self._supervisor.join(15)
        with self._lock:
            self._terminate()

    def _supervise(self):
        pause, next_try, running_since = 1, 0.0, None
        while not self._closing.is_set():
            try:
                with self._lock:
                    now = time.monotonic()
                    mode = self.wanted_mode()
                    if self.is_running():
                        running_since = running_since or now
                        if now - running_since > 60:
                            pause = 1
                        if self._gpsd_setup_due and now >= self._gpsd_setup_at:
                            self._finish_gpsd_setup()
                        self._check_gpsd_connected()
                    elif mode and now >= next_try:
                        if self.process is not None:
                            logger.warning("Converter ended, starting it again")
                        running_since = None
                        ok, _ = self._spawn(mode)
                        next_try, pause = time.monotonic() + pause, min(pause * 2, self.MAX_PAUSE_S)
                        if ok and self._gpsd_setup_due:
                            self._finish_gpsd_setup()
                        elif ok:
                            self._expect_gpsd()
            except Exception:
                logger.exception("Converter supervision failed, going on")
            self._closing.wait(1)

    def _gpsd_passes_data(self) -> bool:
        """Whether gpsd has reported data of the converter that runs now."""
        return self._data_since is not None and gps_stream.converter_seen_at > self._data_since

    def _finish_gpsd_setup(self) -> tuple[bool, str]:
        """Set gpsd up for the converter. If that fails, the supervisor tries again."""
        self._gpsd_setup_due = False
        if not IS_LINUX:
            return True, ""
        ok, msg = self.add_to_gpsd_config()
        if ok:
            self.errors.clear()
            return ok, msg
        self._error(f"gpsd does not use the converter: {msg}")
        self._gpsd_setup_failures += 1
        if self._gpsd_setup_failures < self.SETUP_TRIES:
            self._gpsd_setup_due = True
            self._gpsd_setup_at = time.monotonic() + self.SETUP_PAUSE_S * 2 ** (self._gpsd_setup_failures - 1)
        return ok, msg

    def cancel_gpsd_setup(self):
        """The user has stopped gpsd: do not start it again."""
        self._gpsd_setup_due = False

    def _expect_gpsd(self):
        self._gpsd_check_at, self._gpsd_tries = time.monotonic() + self.GPSD_CONNECT_S, 0

    def _check_gpsd_connected(self):
        """Restart gpsd if it has not connected to a new converter by itself.

        gpsd (measured with 3.20 and 3.22) ends if it starts before the converter listens, as it may at boot,
        and does not connect again after the converter was restarted.
        """
        if self._gpsd_check_at is None or time.monotonic() < self._gpsd_check_at:
            return
        self._gpsd_check_at = None
        if not self._is_device_in_gpsd_config() or self._gpsd_passes_data():
            return
        if self.converter_state.get("clients"):  # gpsd, or another program: the data will tell
            now = time.monotonic()
            if self._data_since is None or now - self._data_since < self.GPSD_DATA_S:
                self._gpsd_check_at = now + 1
                return
        if manager.service_state() == "inactive":  # stopped on purpose
            return
        logger.info("gpsd has not connected to the converter, restarting gpsd")
        ok, msg = manager.restart()
        if not ok:
            self._error(msg)
        self._gpsd_tries += 1
        if self._gpsd_tries < self.GPSD_TRIES:
            self._gpsd_check_at = time.monotonic() + self.GPSD_RETRY_S

    # --- What the user can do ---

    def start(self, serial_port: str, baudrate: int = 9600) -> tuple[bool, str]:
        """Convert the data of the receiver on this port, from now on."""
        if not serial_port:
            return False, "Choose a serial port first"
        with self._lock:
            self._terminate()
            self.serial_port, self.baudrate = stable_port_name(serial_port), baudrate
            self.serial_wanted, self.manual_wanted = True, False
            self._save_config()
            return self._reply(*self._start_and_connect("serial"))

    def set_manual_position(self, position: dict) -> tuple[bool, str]:
        """Send this position instead of the receiver's, from now on."""
        problem = check_position(position)
        if problem:
            return False, problem
        with self._lock:
            ok, msg = manager.save_manual_position(clean_position(position))
            if not ok:
                return False, msg
            self._terminate()
            self.manual_wanted = True
            self._save_config()
            return self._reply(*self._start_and_connect("manual"))

    def clear_manual_position(self) -> tuple[bool, str]:
        """Forget the manual position and go back to what was used before it."""
        with self._lock:
            ok, msg = manager.save_manual_position(None)
            if not ok:
                return False, msg
            self.manual_wanted = False
            self._save_config()
            if self.process_mode == "manual":
                self._terminate()
            if self.serial_wanted:
                if self.is_running():
                    return self._reply(True, "Manual position cleared")
                ok, msg = self._start_and_connect("serial")
                return self._reply(ok, f"Manual position cleared, back to the receiver. {msg}")
            ok, msg = self._restore_devices()
            if not ok:
                return False, f"Manual position cleared, but gpsd's devices were not restored: {msg}"
            return self._reply(True, "Manual position cleared")

    def stop(self) -> tuple[bool, str]:
        """Stop the converter, and keep it off."""
        with self._lock:
            self.serial_wanted = self.manual_wanted = False
            self._save_config()
            self._terminate()
            self._gpsd_setup_due = False
            self.errors.clear()
            ok, msg = self._restore_devices()
            return self._reply(
                ok, "Converter stopped" if ok else f"Converter stopped, but gpsd's devices were not restored: {msg}")

    def _start_and_connect(self, mode: str) -> tuple[bool, str]:
        self._gpsd_setup_failures = 0
        ok, msg = self._spawn(mode)
        if not ok:
            self._gpsd_setup_due = True
            return False, f"{msg}. Trying again"
        ok, gpsd_msg = self._finish_gpsd_setup()
        if not ok:
            return False, f"{msg} on TCP port 2948, but gpsd does not use it: {gpsd_msg}"
        return True, f"{msg} on TCP port 2948"

    def get_status(self) -> dict:
        """Get converter status."""
        running = self.is_running()
        reported = self.converter_state if running else {}
        state = reported.get("state", "starting") if running else "stopped"
        return {
            "running": running,
            "wanted": self.wanted_mode(),
            "mode": self.process_mode if running else None,
            "state": state,  # stopped, starting, waiting (for the receiver), unrecognised, receiving, manual
            "detail": reported.get("error"),
            "gpsd_connected": bool(reported.get("clients")) and (self._data_since is None or self._gpsd_passes_data()),
            "output_path": self.output_path if running else None,
            "output_mode": self.output_mode,
            "platform": "Windows" if IS_WINDOWS else "Linux",
            "device_in_config": running and self._is_device_in_gpsd_config(),
            "debug": self._read_debug_info() if state in ("receiving", "manual") else None,
            "save_error": self.save_error,
            "file_error": reported.get("file_error"),
            "port_open": bool(reported.get("port_open")),
            "errors": self.errors[-5:],
        }

    def _read_debug_info(self) -> dict | None:
        """Read last debug info from converter."""
        data = gps_stream.receiver.current()
        return data and {**data, "serial_data_buffer": [line for _, _, line in list(self.raw_lines)[-100:]]}

    # --- gpsd's devices ---

    @staticmethod
    def _is_converter_device(device: str) -> bool:
        """Also those of older versions."""
        return (device == "/tmp/mcode_nmea.txt" or device.startswith(CONVERTER_DEVICE)
                or device.startswith("udp://127.0.0.1"))

    def _is_device_in_gpsd_config(self) -> bool:
        """Check if converter output device is in gpsd config."""
        return IS_LINUX and CONVERTER_DEVICE in manager.get_configured_devices()

    def _restore_devices(self) -> tuple[bool, str]:
        """Give gpsd back the devices that were set aside for a manual position, without the converter."""
        if self.other_devices is None or not IS_LINUX:
            return True, ""
        ok, msg = manager.set_devices(self.other_devices)
        if ok:
            self.other_devices = None
            self._save_config()
            ok, msg = manager.restart()
        if not ok:
            self._error(msg)
        return ok, msg

    def add_to_gpsd_config(self) -> tuple[bool, str]:
        """Make gpsd read from the converter. Restarts gpsd only if something changes."""
        if not IS_LINUX:
            return False, "gpsd service control is only available on Linux"
        with self._lock:
            if not self.is_running():
                return False, "Converter not running"
            self._gpsd_setup_due = False
            current = manager.get_configured_devices()
            others = [d for d in current if not self._is_converter_device(d)]
            if self.process_mode == "manual":
                # A real receiver beside it would contradict the manual position
                if self.other_devices is None:
                    self.other_devices = others
                others = []
            else:
                others += [d for d in self.other_devices or [] if d not in others]
            self.add_to_gpsd_on_start = True
            self._save_config()

            changed = sorted(others + [CONVERTER_DEVICE]) != sorted(current)
            if changed:
                ok, msg = manager.set_devices(others + [CONVERTER_DEVICE])
                if not ok:
                    return False, f"Failed to update config: {msg}"
            if self.process_mode == "serial" and self.other_devices is not None:
                self.other_devices = None
                self._save_config()
            if not changed and manager.is_active():
                self._expect_gpsd()
                return True, "gpsd already uses the converter"
            ok, msg = manager.restart()
            if not ok:
                return False, f"Config updated but failed to restart gpsd: {msg}"
            return True, "Converter added to gpsd, gpsd restarted"


# ---------------------------------------------------------------------------
# Async gpsd stream
# ---------------------------------------------------------------------------

class ReceiverData:
    """The converter's latest set, or None once it is no longer current."""

    MAX_AGE_S = 5.0

    def __init__(self):
        self._latest: tuple[float, dict] | None = None

    def receive(self, data: dict):
        self._latest = time.monotonic(), data

    def clear(self):
        self._latest = None

    def arrival(self) -> float | None:
        """When the latest set arrived. Tells sets apart, also those without a time."""
        latest = self._latest
        return latest[0] if latest else None

    def current(self) -> dict | None:
        latest = self._latest
        return latest[1] if latest and time.monotonic() - latest[0] <= self.MAX_AGE_S else None


class GpsdStream:
    """Persistent async connection to gpsd that fans out updates to subscribers."""

    GPSD_HOST = "127.0.0.1"
    GPSD_PORT = 2947
    RECONNECT_DELAY = 2.0
    # Drop a talker's contribution if we haven't seen a SKY from it in this long.
    TALKER_STALE_S = 15.0

    def __init__(self):
        self.state: dict = self._initial_state()
        self.connected: bool = False
        self.error: str | None = None
        self.last_data_at: float = 0.0
        self.last_fix_at: float = 0.0
        self.receiver = ReceiverData()
        self.converter_seen_at: float = 0.0  # when gpsd last reported data of the converter
        self.source: str | None = None  # the device of the last position report
        self.source_seen: dict[str, float] = {}  # when gpsd last passed on data, for each source as configured
        self.devices: set[str] = set()  # that gpsd has open, also those it found by itself
        self.network_synced: bool | None = None
        self._tpv_time: dict | None = None  # time from gpsd, for receivers without the converter
        self._sky_by_talker: dict[str, tuple[float, dict]] = {}
        self._task: asyncio.Task | None = None
        self._subscribers: set[asyncio.Queue] = set()

    @staticmethod
    def _initial_state() -> dict:
        return {
            "fix": "No data", "status": None,
            "lat": None, "lon": None,
            "alt": None, "alt_msl": None, "geoid_sep": None,
            "speed": None, "track": None,
            "magtrack": None, "magvar": None,
            "climb": None, "time": None,
            "epx": None, "epy": None, "epv": None,
            "eps": None, "ept": None, "epd": None, "epc": None,
            "satellites_used": None, "satellites_visible": None,
            "hdop": None, "pdop": None, "vdop": None,
            "tdop": None, "gdop": None,
            "snr_min": None, "snr_max": None, "snr_avg": None,
            "constellations": {},
            "satellites": [],
        }

    async def start(self):
        self._task = asyncio.create_task(self._run())

    async def stop(self):
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _run(self):
        while True:
            try:
                await self._stream()
            except asyncio.CancelledError:
                raise
            except (OSError, ConnectionError) as e:
                self.connected = False
                self.error = f"gpsd connection error: {e}"
                self._sky_by_talker.clear()
                self._broadcast()
            except Exception as e:
                self.connected = False
                self.error = f"gpsd stream error: {e!r}"
                self._broadcast()
            await asyncio.sleep(self.RECONNECT_DELAY)

    async def _stream(self):
        reader, writer = await asyncio.open_connection(self.GPSD_HOST, self.GPSD_PORT)
        try:
            try:
                await asyncio.wait_for(reader.readline(), timeout=3.0)
            except asyncio.TimeoutError:
                pass

            writer.write(b'?WATCH={"enable":true,"json":true};\n')
            await writer.drain()

            self.connected = True
            self.error = None
            self._broadcast()

            while True:
                line = await reader.readline()
                if not line:
                    raise ConnectionError("gpsd closed the connection")
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                self._handle_message(data)
        finally:
            self.devices = set()
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    def _handle_message(self, data: dict):
        cls = data.get("class")
        if cls in ("TPV", "SKY") and data.get("device"):
            self.source_seen[remote_gpsd.split_device(data["device"])[0]] = time.monotonic()
        if cls == "TPV":
            self.source = data.get("device")
            GpsdManager._parse_tpv(data, self.state)
            self.last_data_at = time.monotonic()
            if data.get("device") == CONVERTER_DEVICE:
                self.converter_seen_at = self.last_data_at
            if data.get("mode", 0) >= 2:
                self.last_fix_at = self.last_data_at
            utc = parse_utc(data.get("time"))
            if utc and data.get("mode", 0) >= 2 and data.get("device") != CONVERTER_DEVICE:
                # The converter on another computer may have the week from the clock there
                trusted = remote_gpsd.split_device(data.get("device") or "")[1] != CONVERTER_DEVICE
                system_clock.add_gps(utc.timestamp(), trusted, converter=False)
            self._tpv_time = {
                **describe(utc.timestamp(), "gpsd"), "week_source": None, "trusted": None,
                "clock_minus_gps_s": round(time.time() - utc.timestamp(), 2),
            } if utc else None
            self._broadcast()
        elif cls == "DEVICES":
            self.devices = {d["path"] for d in data.get("devices", []) if d.get("path")}
        elif cls == "DEVICE" and data.get("path"):
            if data.get("activated"):  # 0 when it is closed
                self.devices.add(data["path"])
            else:
                self.devices.discard(data["path"])
        elif cls == "SKY":
            talker = data.get("talker") or "_default"
            now = time.monotonic()
            self._sky_by_talker[talker] = (now, data)
            cutoff = now - self.TALKER_STALE_S
            self._sky_by_talker = {
                k: v for k, v in self._sky_by_talker.items() if v[0] > cutoff
            }
            sky_list = [v[1] for v in self._sky_by_talker.values()]
            GpsdManager._aggregate_sky(sky_list, self.state)
            self.last_data_at = now
            self._broadcast()

    def _gps_time(self, received: dict) -> dict:
        """GPS time in UTC and local time, and how the computer's clock compares."""
        info = received.get("time") or (self._tpv_time if self.connected else None) or {
            "source": None, "utc": None, "local": None, "week_source": None, "trusted": False,
            "clock_minus_gps_s": None,
        }
        return {**info, "network_synced": self.network_synced}

    async def watch_network_time(self):
        while True:
            self.network_synced = await asyncio.to_thread(network_time_synced)
            await asyncio.sleep(30)

    def snapshot(self) -> dict:
        now = time.monotonic()
        age = (now - self.last_data_at) if self.last_data_at else None
        received = self.receiver.current() or {}
        parsed = received.get("parsed_fields")
        state = dict(self.state)
        if parsed and parsed.get("speed_ms") is None:
            state["speed"] = state["eps"] = None  # gpsd turns an unknown speed into 0
        source, server_device = remote_gpsd.split_device(self.source or "")
        return {
            "connected": self.connected,
            "source": source or None,
            "server_device": server_device,  # the device there, if the source is another gpsd server
            "error": self.error,
            "data_age_s": age,
            "fix_age_s": (now - self.last_fix_at) if self.last_fix_at else None,
            "gps_time": self._gps_time(received),
            # As the receiver states it, in metres; gpsd has no way to pass this on
            "h_accuracy_m": parsed.get("h_accuracy_m") if parsed else None,
            "receiver": parsed,
            **state,
        }

    def _broadcast(self):
        snap = self.snapshot()
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(snap)
            except asyncio.QueueFull:
                pass

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=4)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue):
        self._subscribers.discard(q)


# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------

manager = GpsdManager()
serial_terminal = SerialTerminal()
system_clock = SystemClock()
converter_manager = MCODEConverterManager()
gps_stream = GpsdStream()
position_average = PositionAverage()
remote_watch = remote_gpsd.RemoteWatch(
    lambda: manager.get_configured_devices(), lambda source: gps_stream.source_seen.get(remote_gpsd.split_device(source)[0]),
    lambda: manager.service_state(), lambda: manager.restart())
startup_report: dict = {}


def run_startup_checks() -> dict:
    """Run startup checks for gpsd installation and permissions."""
    report = {"ready": True, "issues": []}

    installed, version, gpsd_path = manager.check_installed()
    report["installed"] = installed
    report["version"] = version
    report["gpsd_path"] = gpsd_path

    if not installed:
        report["ready"] = False
        report["issues"].append("gpsd is not installed. Install with: sudo apt install gpsd gpsd-clients")
        return report

    has_perms, perm_issues = manager.check_permissions()
    report["has_permissions"] = has_perms
    if not has_perms:
        report["issues"].extend(perm_issues)

    # Sync options from the running process (if running), otherwise config is
    # already loaded from /etc/default/gpsd during __init__
    result = subprocess.run(
        ["systemctl", "is-active", manager.GPSD_SYSTEMD_SERVICE],
        capture_output=True, text=True, timeout=5,
    )
    if result.returncode == 0 and result.stdout.strip() == "active":
        manager.sync_options_from_running()

    # Include configured devices so the frontend can pre-select them
    report["configured_devices"] = manager.get_configured_devices()

    return report


_detecting = threading.Lock()


def ports_in_use() -> dict[str, str]:
    """The real paths of the serial ports in use, and by what."""
    in_use = {os.path.realpath(d): "gpsd" for d in [*manager.get_configured_devices(), *list(gps_stream.devices)]
              if d.startswith("/")}
    if converter_manager.process_mode == "serial" and converter_manager.is_running():
        in_use[os.path.realpath(converter_manager.serial_port)] = "the converter"
    if serial_terminal.is_open():
        in_use[os.path.realpath(serial_terminal.port)] = "the terminal"
    return in_use


def connect_terminal(port, baudrate) -> tuple[bool, str]:
    """Open a port for the terminal, if nothing else reads it."""
    if isinstance(baudrate, bool) or not isinstance(baudrate, int) or not 300 <= baudrate <= 4_000_000:
        return False, "Invalid baud rate"
    if not _detecting.acquire(blocking=False):
        return False, "Still searching for receivers, try again in a moment"
    try:
        with converter_manager._lock:  # it must not start meanwhile
            if converter_manager.reads_receiver():
                return False, "The custom GPS is enabled: the terminal uses its connection"
            serial_terminal.close()
            known = {os.path.realpath(d["path"]) for d in manager.discover_devices()}
            if not isinstance(port, str) or os.path.realpath(port) not in known:
                return False, "Choose a serial port first"
            user = ports_in_use().get(os.path.realpath(port))
            if user:
                return False, f"{port} is in use by {user}"
            return serial_terminal.open(port, baudrate)
    finally:
        _detecting.release()


def send_to_terminal(text, line_end) -> tuple[bool, str]:
    problem = check_command(text, line_end)
    if problem:
        return False, problem
    if converter_manager.reads_receiver():
        return converter_manager.send_command(text + LINE_ENDS[line_end])
    return serial_terminal.write(text, line_end)


def find_receivers(ask: str | None = None) -> dict:
    """Listen on all free serial ports, or ask the one at `ask` for MCODE."""
    if not _detecting.acquire(blocking=False):
        return {"success": False, "message": "Already searching", "receivers": [], "suggested": None}
    try:
        in_use = ports_in_use()
        ports = {}
        for device in manager.discover_devices():
            path = device["path"]
            # Built-in ports (ttyS) exist without hardware behind them, pps has no data
            if not path.startswith(("/dev/ttyS", "/dev/pps")):
                ports.setdefault(os.path.realpath(path), device)
        # Two programs reading one port would each get half of the data
        free = [device["path"] for real, device in ports.items() if real not in in_use]
        if ask is not None:
            if ask not in free:
                return {"success": False, "message": f"{ask} is missing or in use", "receivers": [], "suggested": None}
            found = [detect.probe(ask, ask=True)]
        else:
            found = detect.probe_all(free)
    finally:
        _detecting.release()

    descriptions = {device["path"]: device["description"] for device in ports.values()}
    receivers = [{**r, **detect.FORMATS.get(r["format"], {"label": None, "use": None}),
                  "description": descriptions[r["path"]], "in_use": None} for r in found]
    if ask is None:
        receivers += [{"path": ports[real]["path"], "description": ports[real]["description"], "format": None,
                       "label": None, "use": None, "in_use": user} for real, user in in_use.items() if real in ports]
    order = list(detect.FORMATS)
    known = sorted((r for r in receivers if r["format"]), key=lambda r: order.index(r["format"]))
    if known:
        message = f"Found a receiver on {known[0]['path']}: {known[0]['label']}"
    elif any(r["in_use"] for r in receivers):
        message = "No other receiver found"
    else:
        message = "No receiver recognised" if receivers else "No serial ports found"
    return {"success": True, "message": message, "receivers": receivers,
            "suggested": known[0]["path"] if known else None}


def sample_position():
    """Give the current position, from the converter or else from gpsd, to the average."""
    arrival = gps_stream.receiver.arrival()
    snapshot = gps_stream.snapshot()
    parsed = snapshot["receiver"]
    if parsed:
        if parsed.get("has_fix"):  # a position entered by hand has no such entry
            position_average.add(arrival, parsed["lat"], parsed["lon"], parsed["alt"])
    elif snapshot["connected"] and (snapshot["fix_age_s"] or 99) < 3 and snapshot["lat"] is not None \
            and converter_manager.wanted_mode() != "manual":
        # The manual position is sent as height above sea level
        alt = snapshot["alt_msl"] if snapshot["alt_msl"] is not None else snapshot["alt"]
        position_average.add(snapshot["time"] or gps_stream.last_fix_at, snapshot["lat"], snapshot["lon"], alt)


async def feed_average():
    while True:
        if position_average.running:
            try:
                sample_position()
            except Exception:
                logger.exception("Position not added to the average")
        await asyncio.sleep(0.5)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global startup_report
    converter_manager.start_supervisor()
    startup_report = await asyncio.to_thread(run_startup_checks)
    await gps_stream.start()
    network_time_task = asyncio.create_task(gps_stream.watch_network_time())
    average_task = asyncio.create_task(feed_average())
    system_clock.start()
    if IS_LINUX:
        remote_watch.start()
    yield
    network_time_task.cancel()
    average_task.cancel()
    system_clock.stop()
    remote_watch.stop()
    await gps_stream.stop()
    await asyncio.to_thread(converter_manager.shutdown)
    await asyncio.to_thread(serial_terminal.close)


app = FastAPI(title="GPSD Manager", version=__version__, lifespan=lifespan)

templates_dir = Path(__file__).parent / "web"
templates = Jinja2Templates(directory=str(templates_dir))
app.mount("/static", StaticFiles(directory=str(templates_dir)), name="static")


# --- Pages ---

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(request, "index.html", {"version": __version__})


# --- API ---
# Plain functions run in a thread. What takes time must not run in an async one, or the live page stops.

@app.get("/api/startup")
async def api_startup():
    """Return the startup check report."""
    return startup_report


@app.get("/api/status")
def api_status():
    """Get current gpsd status."""
    status = manager.get_status()
    status.servers = remote_watch.states()
    return asdict(status)


@app.get("/api/health")
def api_health():
    """Whether everything works, and if not, what to do about it."""
    return health.summarise(converter_manager.get_status(), gps_stream.snapshot(),
                            manager.service_state() if IS_LINUX else None, converter_manager.line_age_s(),
                            remote_watch.states())


@app.get("/api/gps")
async def api_gps():
    """Return the current GPS snapshot from the streaming connection."""
    return gps_stream.snapshot()


@app.websocket("/ws/gps")
async def ws_gps(websocket: WebSocket):
    """Push GPS state to the client whenever it changes."""
    await websocket.accept()
    q = gps_stream.subscribe()
    try:
        await websocket.send_json(gps_stream.snapshot())
        while True:
            snap = await q.get()
            await websocket.send_json(snap)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        gps_stream.unsubscribe(q)


@app.post("/api/gps/enable-satellite-reporting")
def api_enable_satellite_reporting():
    """Enable GSV/GSA NMEA sentences on the GPS device (u-blox) and persist."""
    ok, msg = manager.enable_satellite_reporting()
    return {"success": ok, "message": msg}


@app.post("/api/gps/restart-receiver")
async def api_restart_receiver(request: Request):
    """Send hot/warm/cold restart to a u-blox receiver."""
    body = await request.json()
    mode = body.get("mode", "hot")
    ok, msg = await asyncio.to_thread(manager.restart_receiver, mode)
    return {"success": ok, "message": msg}


@app.post("/api/start")
def api_start():
    """Start gpsd."""
    ok, msg = manager.start()
    return {"success": ok, "message": msg}


@app.post("/api/stop")
def api_stop():
    """Stop gpsd."""
    converter_manager.cancel_gpsd_setup()
    ok, msg = manager.stop()
    return {"success": ok, "message": msg}


@app.post("/api/restart")
def api_restart():
    """Restart gpsd."""
    ok, msg = manager.restart()
    return {"success": ok, "message": msg}


@app.get("/api/logs")
def api_logs(lines: int = 100):
    """Get recent gpsd logs."""
    logs = manager.get_logs(lines=lines)
    return {"logs": logs}


@app.get("/api/devices")
def api_devices():
    """Discover available GPS devices."""
    devices = manager.discover_devices()
    return {"devices": devices, "configured": manager.get_configured_devices()}


@app.post("/api/devices")
async def api_set_devices(request: Request):
    """Set the GPS device paths."""
    body = await request.json()
    paths = body.get("devices", [])
    problem = await asyncio.to_thread(check_devices, paths)
    if problem:
        return {"success": False, "message": problem}
    ok, msg = await asyncio.to_thread(manager.set_devices, paths)
    return {"success": ok, "message": msg}


@app.post("/api/servers/test")
async def api_test_server(request: Request):
    """Ask another gpsd server, {"source": "gpsd://server:port"}, what it has. Changes nothing."""
    if not _is_json(request):
        return {"success": False, "message": "Send this as application/json"}
    source = (await request.json()).get("source")
    problem = "Not a valid gpsd server" if not isinstance(source, str) else \
        await asyncio.to_thread(remote_gpsd.check_source, source)
    if problem:
        return {"success": False, "message": problem}
    answer = await asyncio.to_thread(remote_gpsd.ask, source)
    if not answer["answers"]:
        message = f"The server cannot be used: {answer['error']}"
    elif answer["fix"]:
        message = f"gpsd {answer['version']} answers and has a position"
    elif answer["data"]:
        message = f"gpsd {answer['version']} answers, but its receiver has no position yet"
    else:
        message = f"gpsd {answer['version']} answers, but has no data. Check the receiver there"
    return {"success": answer["answers"], "message": message, **answer}


@app.post("/api/receivers/detect")
async def api_find_receivers(request: Request):
    """Recognise receivers by listening. {"ask": port} also sends that port the command for MCODE."""
    ask = (await request.json()).get("ask")
    return await asyncio.to_thread(find_receivers, ask)


@app.get("/api/options")
async def api_options():
    """Get gpsd options."""
    return {"options": manager.options}


@app.post("/api/options")
async def api_set_option(request: Request):
    """Toggle a gpsd option."""
    body = await request.json()
    flag = body.get("flag")
    enabled = body.get("enabled", False)
    ok, msg = await asyncio.to_thread(manager.set_option, flag, enabled)
    return {"success": ok, "message": msg}


@app.post("/api/options/save")
def api_save_options():
    """Save current options to /etc/default/gpsd."""
    ok, msg = manager._write_config()
    return {"success": ok, "message": msg if not ok else "Options saved to config. Restart gpsd to apply."}


@app.get("/api/config")
def api_config():
    """Get the raw gpsd config file."""
    return manager.get_config()


@app.get("/api/converter/config")
def api_converter_config():
    """Get saved MCODE converter configuration."""
    return {
        "serial_port": converter_manager.serial_port,
        "serial_device": os.path.realpath(converter_manager.serial_port)
        if (converter_manager.serial_port or "").startswith("/dev/serial/") else converter_manager.serial_port,
        "baudrate": converter_manager.baudrate,
        "parser_type": converter_manager.parser_type,
        "add_to_gpsd_on_start": converter_manager.add_to_gpsd_on_start,
    }


@app.post("/api/converter/config")
async def api_set_converter_config(request: Request):
    """Update MCODE converter configuration."""
    data = await request.json()
    if "parser_type" in data:
        converter_manager.parser_type = data["parser_type"]
        await asyncio.to_thread(converter_manager._save_config)
    return {"success": True, "parser_type": converter_manager.parser_type}


@app.post("/api/devices/rescan")
def api_rescan_devices():
    """Trigger a device rescan in gpsd."""
    devices = manager.discover_devices()
    active_devices = manager._get_active_devices()
    return {
        "devices": devices,
        "active": active_devices,
    }


@app.get("/api/converter/status")
def api_converter_status():
    """Get MCODE converter status."""
    return converter_manager.get_status()


@app.get("/api/converter/raw", response_class=PlainTextResponse)
def api_converter_raw():
    """Download what the receiver sent during the last 10 minutes."""
    name = f"receiver-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.txt"
    return PlainTextResponse(converter_manager.raw_data(),
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


def _is_json(request: Request) -> bool:
    """Another website can make a browser send anything here but this type."""
    return request.headers.get("content-type", "").split(";")[0].strip().lower() == "application/json"


@app.get("/api/clock")
def api_clock():
    """The system clock, NTP and GPS time at this moment, as Unix time."""
    return system_clock.status()


@app.post("/api/clock/check")
def api_clock_check():
    """Ask the NTP server now."""
    ok, msg = system_clock.check_ntp()
    return {"success": ok, "message": msg}


@app.post("/api/clock/set")
async def api_clock_set(request: Request):
    """Set the system clock once, from {"source": "ntp"} or "gps"."""
    if not _is_json(request):
        return {"success": False, "message": "Send this as application/json"}
    ok, msg = await asyncio.to_thread(system_clock.set_from, (await request.json()).get("source"))
    return {"success": ok, "message": msg}


@app.post("/api/clock/config")
async def api_clock_config(request: Request):
    """The NTP server, and what sets the clock by itself: "off", "ntp", "gps" or "ntp or gps"."""
    if not _is_json(request):
        return {"success": False, "message": "Send this as application/json"}
    body = await request.json()
    ok, msg = await asyncio.to_thread(system_clock.configure, body.get("server"), body.get("automatic"))
    return {"success": ok, "message": msg}


@app.get("/api/terminal")
def api_terminal(after: int = 0):
    """What was sent to and received from the receiver after this id, and how it is connected."""
    if converter_manager.reads_receiver():
        status = converter_manager.get_status()
        connection = {"via": "converter", "port": converter_manager.serial_port,
                      "baudrate": converter_manager.baudrate, "ready": status["port_open"],
                      "detail": status["detail"] or (status["errors"] or [None])[-1]}
    elif serial_terminal.is_open():
        connection = {"via": "port", "port": serial_terminal.port, "baudrate": serial_terminal.baudrate, "ready": True}
    else:
        connection = {"via": None, "port": None, "baudrate": None, "ready": False}
    entries, last = serial_terminal.entries(after)
    return {**connection, "entries": entries, "last": last}


@app.post("/api/terminal/connect")
async def api_terminal_connect(request: Request):
    """Open a serial port for the terminal, while the converter does not use it."""
    if not _is_json(request):
        return {"success": False, "message": "Send this as application/json"}
    body = await request.json()
    ok, msg = await asyncio.to_thread(connect_terminal, body.get("port"), body.get("baudrate", 9600))
    return {"success": ok, "message": msg}


@app.post("/api/terminal/disconnect")
def api_terminal_disconnect():
    """Close the port that the terminal has opened."""
    serial_terminal.close()
    return {"success": True, "message": "Disconnected"}


@app.post("/api/terminal/send")
async def api_terminal_send(request: Request):
    """Send one line to the receiver."""
    if not _is_json(request):
        return {"success": False, "message": "Send this as application/json"}
    body = await request.json()
    ok, msg = await asyncio.to_thread(send_to_terminal, body.get("text"), body.get("line_end", "crlf"))
    return {"success": ok, "message": msg}


@app.post("/api/converter/start")
async def api_converter_start(request: Request):
    """Start the MCODE converter."""
    body = await request.json()
    port = body.get("port")
    baudrate = body.get("baudrate", 9600)
    ok, msg = await asyncio.to_thread(converter_manager.start, port, baudrate)
    return {"success": ok, "message": msg}


@app.post("/api/converter/stop")
def api_converter_stop():
    """Stop the MCODE converter."""
    ok, msg = converter_manager.stop()
    return {"success": ok, "message": msg}


@app.post("/api/converter/add-to-gpsd")
def api_converter_add_to_gpsd():
    """Add converter device to gpsd config and restart."""
    ok, msg = converter_manager.add_to_gpsd_config()
    return {"success": ok, "message": msg}


@app.get("/api/gps/manual-position")
async def api_get_manual_position():
    """Get the saved manual GPS position."""
    return {"position": manager.manual_position, "active": converter_manager.wanted_mode() == "manual"}


@app.post("/api/gps/manual-position")
async def api_set_manual_position(request: Request):
    """Set the manual GPS position, or clear it with null."""
    data = await request.json()
    position = data.get("position")
    if position is None:
        ok, msg = await asyncio.to_thread(converter_manager.clear_manual_position)
    else:
        ok, msg = await asyncio.to_thread(converter_manager.set_manual_position, position)
    return {"success": ok, "message": msg, "position": manager.manual_position}


@app.get("/api/gps/average")
async def api_average():
    """Progress and result of the position average."""
    return position_average.status()


@app.post("/api/gps/average")
async def api_start_average(request: Request):
    """Start averaging for some minutes, or stop with 0. What was collected by then stays."""
    minutes = (await request.json()).get("minutes")
    if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or not 0 <= minutes <= 1440:
        return {"success": False, "message": "Choose between 1 minute and 24 hours"}
    if minutes == 0:
        position_average.cancel()
        return {"success": True, "message": "Averaging stopped"}
    if converter_manager.wanted_mode() == "manual":
        return {"success": False, "message": "Clear the manual position first, to use the receiver"}
    position_average.start(minutes)
    return {"success": True, "message": "Averaging started. Keep the receiver where it is."}


if __name__ == "__main__":
    import uvicorn
    host = "0.0.0.0"
    port = 8000
    print(f"GPSD Manager starting — http://{host}:{port}")
    uvicorn.run("gpsd_manager:app", host=host, port=port, reload=True, log_level="warning")
