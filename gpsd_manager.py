"""GPSD Manager - FastAPI web application for managing a local gpsd instance."""

import asyncio
import glob
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from gps_time import describe, network_time_synced, parse_utc
from storage import debug_file, read_json

IS_WINDOWS = platform.system() == "Windows"
IS_LINUX = platform.system() == "Linux"

# Setup logging to file in same directory as this script
log_file = str(Path(__file__).parent / "gpsd_manager.log")
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(log_file),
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

@dataclass
class GpsdStatus:
    installed: bool = False
    running: bool = False
    pid: int | None = None
    version: str | None = None
    devices: list[str] = field(default_factory=list)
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
    MANUAL_POSITION_FILE = str(Path(tempfile.gettempdir()) / "manual_gps_position.json")

    def __init__(self):
        self.errors: list[str] = []
        self.options: dict = {k: dict(v) for k, v in self.GPSD_DEFAULT_OPTIONS.items()}
        self.manual_position: dict | None = None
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
        try:
            config_path = Path(self.MANUAL_POSITION_FILE)
            if config_path.exists():
                data = json.loads(config_path.read_text())
                self.manual_position = data
        except Exception:
            pass

    def _save_manual_position(self, position: dict | None):
        """Save manual GPS position."""
        try:
            if position is None:
                Path(self.MANUAL_POSITION_FILE).unlink(missing_ok=True)
            else:
                Path(self.MANUAL_POSITION_FILE).write_text(json.dumps(position, indent=2))
            self.manual_position = position
        except Exception:
            pass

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

        result = self._run(["systemctl", "is-active", self.GPSD_SYSTEMD_SERVICE])
        status.running = result.returncode == 0 and result.stdout.strip() == "active"

        if status.running:
            result = self._run(["systemctl", "show", self.GPSD_SYSTEMD_SERVICE, "--property=MainPID"])
            if result.returncode == 0:
                match = re.search(r"MainPID=(\d+)", result.stdout)
                if match and match.group(1) != "0":
                    status.pid = int(match.group(1))

        status.devices = self._get_active_devices()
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
        return sorted(devices)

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

        proc = subprocess.run(
            ["sudo", "tee", self.GPSD_CONF_PATH],
            input=content, capture_output=True, text=True, timeout=5,
        )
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

class MCODEConverterManager:
    """Manage MCODE to NMEA converter subprocess."""

    CONFIG_FILE = str(Path(tempfile.gettempdir()) / "mcode_converter_config.json")

    def __init__(self):
        self.process: subprocess.Popen | None = None
        self.device_path: str | None = None
        self.errors: list[str] = []
        self.last_mcode_raw: str | None = None
        self.last_mcode_parsed: dict | None = None
        self.last_nmea_gga: str | None = None
        self.last_nmea_rmc: str | None = None
        self.serial_port: str = "/dev/ttyUSB0"
        self.baudrate: int = 9600
        self.parser_type: str = "mcode"
        self.add_to_gpsd_on_start: bool = False
        self._setup_output_path()
        self._load_config()

    def _load_config(self):
        """Load saved converter configuration."""
        try:
            config_path = Path(self.CONFIG_FILE)
            if config_path.exists():
                data = json.loads(config_path.read_text())
                self.serial_port = data.get("serial_port", self.serial_port)
                self.baudrate = data.get("baudrate", self.baudrate)
                self.parser_type = data.get("parser_type", self.parser_type)
                self.add_to_gpsd_on_start = data.get("add_to_gpsd_on_start", False)
        except Exception:
            pass

    def _save_config(self):
        """Save converter configuration."""
        try:
            config = {
                "serial_port": self.serial_port,
                "baudrate": self.baudrate,
                "parser_type": self.parser_type,
                "add_to_gpsd_on_start": self.add_to_gpsd_on_start,
                "enabled": self.process is not None and self.process.poll() is None,
            }
            Path(self.CONFIG_FILE).write_text(json.dumps(config, indent=2))
        except Exception:
            pass

    def _setup_output_path(self):
        """Setup TCP output (no file-based output due to permission issues)."""
        # All modes now use TCP for GPSD communication
        self.output_path = "tcp://127.0.0.1:2948"
        self.output_mode = "tcp"

    def _log_converter_output(self, stderr_pipe):
        """Read and log converter subprocess stderr output."""
        try:
            for line in iter(stderr_pipe.readline, ''):
                if line:
                    logger.info(f"[Converter] {line.rstrip()}")
        except Exception as e:
            logger.error(f"Error reading converter output: {e}")


    def start(self, serial_port: str, baudrate: int = 9600) -> tuple[bool, str]:
        """Start the MCODE converter."""
        # Ensure any existing converter is fully stopped before starting new one
        if self.process is not None:
            running = self.process.poll() is None
            if running:
                logger.info(f"Stopping existing converter process (PID {self.process.pid})")
                self.stop()
                # Wait up to 2 seconds for it to terminate
                for i in range(20):
                    time.sleep(0.1)
                    if self.process.poll() is not None:
                        break
                else:
                    # If still running, force kill
                    logger.warning("Converter didn't stop gracefully, force killing")
                    try:
                        self.process.kill()
                        self.process.wait(timeout=1)
                    except Exception as e:
                        logger.error(f"Error force-killing converter: {e}")
            self.process = None
            self.device_path = None

        self.errors.clear()

        # Store configuration
        self.serial_port = serial_port
        self.baudrate = baudrate
        self._save_config()

        try:
            converter_script = Path(__file__).parent / "mcode_converter.py"
            python_exe = sys.executable  # Use the same Python that's running this app
            cmd = [
                python_exe, str(converter_script),
                "--port", serial_port,
                "--baudrate", str(baudrate),
                "--mode", "tcp",
                "--parser", self.parser_type,
            ]

            logger.info(f"Starting converter: {' '.join(cmd)}")

            self.process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

            self.device_path = "tcp://127.0.0.1:2948"
            logger.info(f"Converter process started with PID {self.process.pid}")

            # Give it a moment to start
            time.sleep(0.5)

            # Give it a bit longer to ensure it's really running
            time.sleep(1)

            # Check if process died
            if self.process.poll() is not None:
                # Process has exited - try to get error message
                try:
                    stdout_data, stderr_data = self.process.communicate(timeout=1)
                    error_msg = stderr_data.strip() if stderr_data else "Unknown error"
                    logger.error(f"Converter process died. stderr: {error_msg}")
                    if stdout_data:
                        logger.error(f"stdout: {stdout_data}")
                except subprocess.TimeoutExpired:
                    error_msg = "Process startup timeout"
                    logger.error(error_msg)
                self.process = None
                return False, f"Converter failed to start: {error_msg}"

            logger.info(f"Converter running on port 2948 for {self.parser_type} format")

            # Start thread to read converter stderr and log it
            if self.process and self.process.stderr:
                stderr_thread = threading.Thread(
                    target=self._log_converter_output,
                    args=(self.process.stderr,),
                    daemon=True
                )
                stderr_thread.start()

            # Auto-add to GPSD on Linux
            if IS_LINUX:
                ok, msg = self.add_to_gpsd_config()
                if ok:
                    return True, f"Custom GPS converter started on TCP port 2948 and added to GPSD. {msg}"
                else:
                    return True, f"Custom GPS converter started but couldn't add to GPSD: {msg}. Converter running on TCP 2948."

            return True, f"Custom GPS converter started on TCP port 2948. Serial port: {serial_port}"

        except Exception as e:
            self.errors.append(str(e))
            self.process = None
            return False, f"Failed to start converter: {e}"

    def start_manual_position(self, position: dict) -> tuple[bool, str]:
        """Start the MCODE converter in manual position mode (TCP server)."""
        if self.process is not None:
            return False, "Converter already running"

        self.errors.clear()

        try:
            converter_script = Path(__file__).parent / "mcode_converter.py"
            python_exe = sys.executable
            manual_pos_json = json.dumps(position)
            cmd = [
                python_exe, str(converter_script),
                "--port", "MANUAL",
                "--mode", "tcp",
                "--manual-position", manual_pos_json,
            ]

            self.process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

            self.device_path = "tcp://127.0.0.1:2948"

            # Give it a moment to start
            time.sleep(0.5)

            # Check if process died
            if self.process.poll() is not None:
                # Process has exited - try to get error message
                try:
                    _, stderr = self.process.communicate(timeout=1)
                    error_msg = stderr.strip() if stderr else "Unknown error"
                except subprocess.TimeoutExpired:
                    error_msg = "Process startup timeout"
                self.process = None
                return False, f"Manual position converter failed to start: {error_msg}"

            # Auto-add to GPSD on Linux
            if IS_LINUX:
                ok, msg = self.add_to_gpsd_config()
                if ok:
                    return True, f"Manual position converter started on TCP port 2948. GPSD configured: {msg}"
                else:
                    return False, f"Converter started but GPSD config failed: {msg}. Converter running on TCP 2948 but GPSD may not be listening to it."

            return True, f"Manual position converter started on TCP port 2948"

        except Exception as e:
            self.errors.append(str(e))
            self.process = None
            return False, f"Failed to start manual position converter: {e}"

    def stop(self) -> tuple[bool, str]:
        """Stop the MCODE converter."""
        if self.process is None:
            return False, "Converter not running"

        try:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()

            # Note: Keep self.process reference so start() can detect stale processes
            self.device_path = None
            return True, "MCODE converter stopped"
        except Exception as e:
            self.errors.append(str(e))
            return False, f"Error stopping converter: {e}"

    def get_status(self) -> dict:
        """Get converter status."""
        running = self.process is not None and self.process.poll() is None
        device_in_config = False
        debug_info = None
        fifo_info = None

        if running:
            device_in_config = self._is_device_in_gpsd_config()
            debug_info = self._read_debug_info()

        # Get FIFO permissions and info for diagnostics
        if not IS_WINDOWS:
            fifo_info = self._get_fifo_info()

        return {
            "running": running,
            "output_path": self.device_path if running else None,
            "output_mode": self.output_mode,
            "platform": "Windows" if IS_WINDOWS else "Linux",
            "fifo_info": fifo_info,
            "device_in_config": device_in_config,
            "debug": debug_info,
            "errors": self.errors[-5:],
        }

    def _get_fifo_info(self) -> dict:
        """Get FIFO path and permission information for diagnostics."""
        info = {"path": self.output_path, "exists": False, "permissions": None}

        if Path(self.output_path).exists():
            info["exists"] = True
            try:
                stat_info = os.stat(self.output_path)
                mode = stat_info.st_mode & 0o777
                info["permissions"] = f"0o{mode:03o}"
            except OSError:
                info["permissions"] = "unknown (permission denied)"

        return info

    def _read_debug_info(self) -> dict | None:
        """Read last debug info from converter."""
        return read_json(debug_file())

    def _is_device_in_gpsd_config(self) -> bool:
        """Check if converter output device is in gpsd config."""
        if not self.device_path or not IS_LINUX:
            return False
        try:
            conf = Path("/etc/default/gpsd")
            if not conf.exists():
                return False
            content = conf.read_text()
            return self.device_path in content
        except OSError:
            return False

    def add_to_gpsd_config(self) -> tuple[bool, str]:
        """Add converter device to gpsd config and restart gpsd."""
        if not self.device_path:
            return False, "Converter not running"

        if IS_WINDOWS:
            return False, "gpsd service control not available on Windows"

        if not IS_LINUX:
            return False, "Only supported on Linux"

        try:
            # Wait a moment to ensure converter is ready
            time.sleep(1)

            # For file-based devices, verify they exist. For TCP, skip check.
            if not self.device_path.startswith("tcp://"):
                if not Path(self.device_path).exists():
                    return False, f"Device not created yet: {self.device_path}. Try again in a moment."

            # Get current devices and remove any old converter devices
            current_devices = manager.get_configured_devices()

            # Remove any previous MCODE converter file or TCP devices
            current_devices = [d for d in current_devices if not (
                d == "/tmp/mcode_nmea.txt" or
                d == self.output_path or
                d.startswith("tcp://127.0.0.1:2948") or
                d.startswith("udp://127.0.0.1")
            )]

            # Add the current device if not already present
            if self.device_path not in current_devices:
                current_devices.append(self.device_path)


            # Write config
            ok, msg = manager.set_devices(current_devices)
            if not ok:
                return False, f"Failed to update config: {msg}"

            # Wait before restart
            time.sleep(0.5)

            # Restart gpsd
            ok, msg = manager.restart()
            if not ok:
                return False, f"Config updated but failed to restart gpsd: {msg}"

            # Save that user added to GPSD
            self.add_to_gpsd_on_start = True
            self._save_config()

            return True, f"Converter device added to gpsd and service restarted. Monitor logs with: sudo journalctl -u gpsd -f"
        except Exception as e:
            self.errors.append(str(e))
            return False, f"Error: {e}"


# ---------------------------------------------------------------------------
# Async gpsd stream
# ---------------------------------------------------------------------------

class ReceiverData:
    """What the converter last wrote, or None once it is no longer current."""

    MAX_AGE_S = 5.0

    def __init__(self):
        self._mtime: float | None = None
        self._data: dict | None = None

    def current(self) -> dict | None:
        try:
            mtime = debug_file().stat().st_mtime
        except OSError:
            return None
        if mtime != self._mtime:
            data = read_json(debug_file())
            self._mtime, self._data = mtime, data if isinstance(data, dict) else None
        return self._data if abs(time.time() - mtime) <= self.MAX_AGE_S else None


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
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    def _handle_message(self, data: dict):
        cls = data.get("class")
        if cls == "TPV":
            GpsdManager._parse_tpv(data, self.state)
            self.last_data_at = time.monotonic()
            if data.get("mode", 0) >= 2:
                self.last_fix_at = self.last_data_at
            utc = parse_utc(data.get("time"))
            self._tpv_time = {
                **describe(utc.timestamp(), "gpsd"), "week_source": None, "trusted": None,
                "clock_minus_gps_s": round(time.time() - utc.timestamp(), 2),
            } if utc else None
            self._broadcast()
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
        return {
            "connected": self.connected,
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
converter_manager = MCODEConverterManager()
gps_stream = GpsdStream()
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


@asynccontextmanager
async def lifespan(app: FastAPI):
    global startup_report
    startup_report = run_startup_checks()
    await gps_stream.start()
    network_time_task = asyncio.create_task(gps_stream.watch_network_time())
    yield
    network_time_task.cancel()
    await gps_stream.stop()


app = FastAPI(title="GPSD Manager", lifespan=lifespan)

templates_dir = Path(__file__).parent / "web"
templates = Jinja2Templates(directory=str(templates_dir))
app.mount("/static", StaticFiles(directory=str(templates_dir)), name="static")


# --- Pages ---

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(request, "index.html")


# --- API ---

@app.get("/api/startup")
async def api_startup():
    """Return the startup check report."""
    return startup_report


@app.get("/api/status")
async def api_status():
    """Get current gpsd status."""
    status = manager.get_status()
    return asdict(status)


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
async def api_enable_satellite_reporting():
    """Enable GSV/GSA NMEA sentences on the GPS device (u-blox) and persist."""
    ok, msg = manager.enable_satellite_reporting()
    return {"success": ok, "message": msg}


@app.post("/api/gps/restart-receiver")
async def api_restart_receiver(request: Request):
    """Send hot/warm/cold restart to a u-blox receiver."""
    body = await request.json()
    mode = body.get("mode", "hot")
    ok, msg = manager.restart_receiver(mode)
    return {"success": ok, "message": msg}


@app.post("/api/start")
async def api_start():
    """Start gpsd."""
    ok, msg = manager.start()
    return {"success": ok, "message": msg}


@app.post("/api/stop")
async def api_stop():
    """Stop gpsd."""
    ok, msg = manager.stop()
    return {"success": ok, "message": msg}


@app.post("/api/restart")
async def api_restart():
    """Restart gpsd."""
    ok, msg = manager.restart()
    return {"success": ok, "message": msg}


@app.get("/api/logs")
async def api_logs(lines: int = 100):
    """Get recent gpsd logs."""
    logs = manager.get_logs(lines=lines)
    return {"logs": logs}


@app.get("/api/devices")
async def api_devices():
    """Discover available GPS devices."""
    devices = manager.discover_devices()
    return {"devices": devices}


@app.post("/api/devices")
async def api_set_devices(request: Request):
    """Set the GPS device paths."""
    body = await request.json()
    paths = body.get("devices", [])
    ok, msg = manager.set_devices(paths)
    return {"success": ok, "message": msg}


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
    ok, msg = manager.set_option(flag, enabled)
    return {"success": ok, "message": msg}


@app.post("/api/options/save")
async def api_save_options():
    """Save current options to /etc/default/gpsd."""
    ok, msg = manager._write_config()
    return {"success": ok, "message": msg if not ok else "Options saved to config. Restart gpsd to apply."}


@app.get("/api/config")
async def api_config():
    """Get the raw gpsd config file."""
    return manager.get_config()


@app.get("/api/converter/config")
async def api_converter_config():
    """Get saved MCODE converter configuration."""
    return {
        "serial_port": converter_manager.serial_port,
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
        converter_manager._save_config()
    return {"success": True, "parser_type": converter_manager.parser_type}


@app.post("/api/devices/rescan")
async def api_rescan_devices():
    """Trigger a device rescan in gpsd."""
    devices = manager.discover_devices()
    active_devices = manager._get_active_devices()
    return {
        "devices": devices,
        "active": active_devices,
    }


@app.get("/api/converter/status")
async def api_converter_status():
    """Get MCODE converter status."""
    return converter_manager.get_status()


@app.post("/api/converter/start")
async def api_converter_start(request: Request):
    """Start the MCODE converter."""
    body = await request.json()
    port = body.get("port", "/dev/ttyUSB0")
    baudrate = body.get("baudrate", 9600)
    ok, msg = converter_manager.start(port, baudrate)
    return {"success": ok, "message": msg}


@app.post("/api/converter/stop")
async def api_converter_stop():
    """Stop the MCODE converter."""
    ok, msg = converter_manager.stop()
    return {"success": ok, "message": msg}


@app.post("/api/converter/add-to-gpsd")
async def api_converter_add_to_gpsd():
    """Add converter device to gpsd config and restart."""
    ok, msg = converter_manager.add_to_gpsd_config()
    return {"success": ok, "message": msg}


@app.get("/api/gps/manual-position")
async def api_get_manual_position():
    """Get the saved manual GPS position."""
    return {"position": manager.manual_position}


@app.post("/api/gps/manual-position")
async def api_set_manual_position(request: Request):
    """Set the manual GPS position."""
    data = await request.json()
    position = data.get("position")
    manager._save_manual_position(position)

    # If position is set and converter not already running, start it
    if position and not (converter_manager.process and converter_manager.process.poll() is None):
        converter_manager.start_manual_position(position)

    return {"success": True, "position": manager.manual_position}


if __name__ == "__main__":
    import uvicorn
    host = "0.0.0.0"
    port = 8000
    print(f"GPSD Manager starting — http://{host}:{port}")
    uvicorn.run("gpsd_manager:app", host=host, port=port, reload=True, log_level="warning")
