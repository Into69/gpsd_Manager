"""Compares the computer's clock with an NTP server and the GPS, and sets it if the user wants that."""

import logging
import os
import re
import socket
import struct
import subprocess
import threading
import time
from collections import deque

import gps_time
from storage import IS_WINDOWS, config_dir, read_json, write_json

logger = logging.getLogger(__name__)

NTP_EPOCH_UNIX = -2208988800  # 1900-01-01
SERVER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9.:_-]{0,252}", re.ASCII)
HELPER = "/usr/local/sbin/gpsd-manager-set-clock"
AUTOMATIC = ("off", "ntp", "gps", "ntp or gps")


def _ntp_to_unix(seconds: int, fraction: int) -> float:
    if seconds < 1 << 31:  # the counter starts again in February 2036
        seconds += 1 << 32
    return NTP_EPOCH_UNIX + seconds + fraction / (1 << 32)


def ask_ntp(server: str, port: int = 123, timeout: float = 2.0) -> dict:
    """Ask once. base: Unix minus monotonic time, uncertainty_s: half of what the answer took. Raises OSError."""
    error: OSError = OSError("no address")
    for family, kind, proto, _, address in socket.getaddrinfo(server, port, type=socket.SOCK_DGRAM)[:3]:
        try:
            with socket.socket(family, kind, proto) as sock:
                sock.settimeout(timeout)
                sock.connect(address)  # answers of others are dropped
                nonce = os.urandom(8)
                sent = time.monotonic()
                sock.send(b"\x23" + bytes(39) + nonce)
                answer = sock.recv(512)
                received = time.monotonic()
            if len(answer) < 48 or answer[24:32] != nonce or answer[0] & 7 != 4:
                raise OSError("not a valid answer")
            if answer[0] >> 6 == 3 or not 1 <= answer[1] <= 15:
                raise OSError("the server itself has no valid time")
            arrived, left = _ntp_to_unix(*struct.unpack("!II", answer[32:40])), _ntp_to_unix(*struct.unpack("!II", answer[40:48]))
            travel = max(0.0, received - sent - (left - arrived))
            return {"base": (arrived + left) / 2 - (sent + received) / 2, "uncertainty_s": travel / 2}
        except OSError as e:
            error = e
    raise error


class SystemClock:
    CONFIG_FILE = config_dir() / "clock.json"
    NTP_EVERY_S, NTP_RETRY_S = 900, 120
    NTP_MAX_AGE_S = 3600
    GPS_DELAY_S = 0.2  # the receiver's lines arrive this late at best (measured)
    GPS_SETS, GPS_MAX_AGE_S = 3, 5
    TOLERANCE_S = 0.5  # set automatically only beyond this
    FAILED_PAUSE_S = 600

    def __init__(self, clock=time.time, monotonic=time.monotonic, ask=ask_ntp):
        self._clock, self._monotonic, self._ask = clock, monotonic, ask
        saved = read_json(self.CONFIG_FILE)
        saved = saved if isinstance(saved, dict) else {}
        server = saved.get("server")
        self.server = server if isinstance(server, str) and SERVER_NAME.fullmatch(server) else "pool.ntp.org"
        self.automatic = saved.get("automatic") if saved.get("automatic") in AUTOMATIC else "off"
        self._lock = threading.Lock()  # held while asking and setting
        self._gps_lock = threading.Lock()
        self._ntp: dict | None = None
        self._ntp_error: str | None = None
        self._ntp_next = 0.0
        self._gps: deque[tuple[float, float]] = deque(maxlen=10)  # arrival, Unix minus monotonic time
        self._gps_trusted, self._gps_converter_at = False, float("-inf")
        self.follows: str | None = None  # "network" or "gps" if a service of the system sets the clock
        self.last_set: dict | None = None
        self.error: str | None = None  # of the last automatic setting
        self._automatic_next = 0.0
        self._closing = threading.Event()
        self._thread: threading.Thread | None = None

    # --- Sources ---

    def add_gps(self, unix: float, trusted: bool, converter: bool):
        """The receiver's time in a set that has just arrived."""
        now = self._monotonic()
        with self._gps_lock:
            if converter:
                self._gps_converter_at = now
            elif now - self._gps_converter_at < self.GPS_MAX_AGE_S:
                return  # two receivers: the converter's counts
            base = unix - now
            if self._gps and (abs(base - self._gps[-1][1]) > 5 or now - self._gps[-1][0] > 60):
                self._gps.clear()
            self._gps.append((now, base))
            self._gps_trusted = trusted

    def _gps_base(self) -> float | None:
        with self._gps_lock:
            if len(self._gps) < self.GPS_SETS or self._monotonic() - self._gps[-1][0] > self.GPS_MAX_AGE_S:
                return None
            return max(base for _, base in self._gps) + self.GPS_DELAY_S  # of the set that came fastest

    def _ntp_base(self) -> float | None:
        ntp = self._ntp
        return ntp["base"] if ntp and self._monotonic() - ntp["at"] < self.NTP_MAX_AGE_S else None

    def check_ntp(self) -> tuple[bool, str]:
        with self._lock:
            return self._check_ntp()

    def _check_ntp(self) -> tuple[bool, str]:
        server = self.server
        try:
            self._ntp = {**self._ask(server), "at": self._monotonic()}
            self._ntp_error = None
            self._ntp_next = self._monotonic() + self.NTP_EVERY_S
            return True, f"{server} answered"
        except (OSError, UnicodeError) as e:
            self._ntp_error = str(e) or type(e).__name__
            self._ntp_next = self._monotonic() + self.NTP_RETRY_S
            return False, f"{server} does not answer: {self._ntp_error}"

    # --- Setting ---

    @staticmethod
    def _find_service() -> str | None:
        if gps_time.network_time_synced():
            return "network"
        return None if IS_WINDOWS else "gps" if gps_time._chrony_follows_gps() else None

    @staticmethod
    def can_set() -> bool:
        return not IS_WINDOWS and os.path.exists(HELPER)

    def set_from(self, source: str) -> tuple[bool, str]:
        """Set the computer's clock once."""
        with self._lock:
            if IS_WINDOWS:
                return False, "gpsd Manager can set the clock only on Linux"
            if not self.can_set():
                return False, "Not installed for this yet. Run: bash deploy/install.sh"
            self.follows = self._find_service()
            if self.follows:
                return False, f"Not needed: the system already sets its clock from {'the network' if self.follows == 'network' else 'the GPS'}"
            if source == "ntp":
                ok, message = self._check_ntp()
                if not ok:
                    return False, message
                base = self._ntp["base"]
            elif source == "gps":
                base = self._gps_base()
                if base is None:
                    return False, "There is no current time from the GPS"
                if not self._gps_trusted:
                    return False, "The date from the GPS may be off by whole weeks, so it is not used"
            else:
                return False, "Unknown source"
            change = base + self._monotonic() - self._clock()
            try:
                result = subprocess.run(["sudo", "-n", HELPER, f"{change:+.6f}"],
                                        capture_output=True, text=True, timeout=20)
            except (OSError, subprocess.TimeoutExpired) as e:
                return False, f"The clock was not set: {e}"
            if result.returncode:
                return False, f"The clock was not set: {result.stderr.strip() or 'unknown error'}"
            self.last_set = {"source": source, "change_s": round(change, 3), "unix": base + self._monotonic()}
            self.error = None
            logger.info(f"System clock set from {source}, changed by {change:+.3f} s")
            return True, f"System clock set from {source.upper()}, changed by {change:+.2f} s"

    def configure(self, server, automatic) -> tuple[bool, str]:
        if not isinstance(server, str) or not SERVER_NAME.fullmatch(server):
            return False, "Not a valid server name"
        if automatic not in AUTOMATIC:
            return False, "Unknown setting"
        if automatic != "off" and not self.can_set():
            return False, "gpsd Manager can set the clock only on Linux" if IS_WINDOWS \
                else "Not installed for this yet. Run: bash deploy/install.sh"
        with self._lock:
            if server != self.server:
                self._ntp, self._ntp_error, self._ntp_next = None, None, 0.0
            self.server, self.automatic, self.error, self._automatic_next = server, automatic, None, 0.0
            try:
                write_json(self.CONFIG_FILE, {"server": server, "automatic": automatic})
            except OSError as e:
                return False, f"Settings not saved, they will be lost at the next start: {e}"
        return True, "Clock settings saved"

    def set_if_needed(self):
        """What the user has chosen to happen by itself."""
        now = self._monotonic()
        if self.automatic == "off" or self.follows or now < self._automatic_next:
            return
        ntp, gps = self._ntp_base(), self._gps_base() if self._gps_trusted else None
        if self.automatic == "ntp or gps":
            source = "ntp" if ntp is not None and not self._ntp_error else "gps"
        else:
            source = self.automatic
        base = ntp if source == "ntp" else gps
        if base is None or abs(base + now - self._clock()) <= self.TOLERANCE_S:
            return
        ok, message = self.set_from(source)
        if not ok:
            self.error = message
            self._automatic_next = now + self.FAILED_PAUSE_S
            logger.error(message)

    # --- Running ---

    def start(self):
        self._closing.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._closing.set()

    def _run(self):
        service_at = 0.0
        while not self._closing.is_set():
            try:
                if self._monotonic() >= service_at:
                    self.follows = self._find_service()
                    service_at = self._monotonic() + 30
                self.set_if_needed()
                if self._monotonic() >= self._ntp_next:
                    self.check_ntp()
            except Exception:
                logger.exception("Clock not checked, going on")
            self._closing.wait(5)

    def status(self) -> dict:
        now, system = self._monotonic(), self._clock()

        def compare(base):
            return {"unix": round(base + now, 3), "minus_system_s": round(base + now - system, 3)} if base is not None \
                else {"unix": None, "minus_system_s": None}
        ntp = self._ntp
        gps_base, ntp_base = self._gps_base(), self._ntp_base()
        return {
            "system": round(system, 3),
            "ntp": {**compare(ntp_base), "server": self.server, "error": self._ntp_error,
                    "age_s": round(now - ntp["at"]) if ntp_base is not None else None,
                    "uncertainty_s": round(ntp["uncertainty_s"], 3) if ntp_base is not None else None},
            "gps": {**compare(gps_base), "trusted": self._gps_trusted if gps_base is not None else None},
            "follows": self.follows, "automatic": self.automatic, "can_set": self.can_set(),
            "last_set": self.last_set, "error": self.error,
        }
