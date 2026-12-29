"""UTC from the GPS time of week.

MCODE messages have the second of the GPS week but not which week it is. The receiver's GPS Print
messages have the week, one too high (measured in August and December 2026). Without them it follows from
a reference time that must be less than about 6 days old. A computer without a clock battery that
was off for longer and has no network then gets a date that is off by whole weeks; `week_source` tells.
"""

import math
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from storage import IS_WINDOWS, config_dir, read_json, write_json

GPS_EPOCH_UNIX = 315964800  # 1980-01-06 00:00:00 UTC
SECONDS_PER_WEEK = 604800
# GPS time does not count leap seconds and so runs ahead of UTC. Unchanged since 2017-01-01;
# if a new one is announced (IERS Bulletin C), change it here.
GPS_UTC_LEAP_SECONDS = 18
PROGRAM_EPOCH_UNIX = 1798416000  # 2026-12-28: this program did not exist before
FIRST_WEEK, WEEK_SPAN = 2451, 1024  # the receiver's own week must be within 1024 weeks (20 years) of that date
WEEK_ERROR = 1  # the receiver's week minus the true one, until network time has shown another value
LEARN_SETS = 10  # this many sets in a row must show it
CHANGE_SETS = 3  # a week that contradicts the earlier ones must come this often
REFERENCE_SLACK_S = 12 * 3600  # the reference itself may be this much ahead
SAVE_INTERVAL_S = 600
CHRONY_REFID = b"GPS"  # as in deploy/chrony-gps.conf
STUCK_AFTER_S = 2.5  # one set arrives per second: a time of week older than this has stopped


def gps_to_unix(week: int, tow: float) -> float:
    return GPS_EPOCH_UNIX + week * SECONDS_PER_WEEK + tow - GPS_UTC_LEAP_SECONDS


def resolve_week(tow: float, reference: float) -> float:
    """Unix time of the first moment with this time of week not earlier than reference - 12 h."""
    first = gps_to_unix(0, tow)
    return first + SECONDS_PER_WEEK * math.ceil((reference - REFERENCE_SLACK_S - first) / SECONDS_PER_WEEK)


def week_near(tow: float, unix: float) -> float:
    """Unix time of the moment with this time of week that is nearest to `unix`."""
    first = gps_to_unix(0, tow)
    return first + SECONDS_PER_WEEK * round((unix - first) / SECONDS_PER_WEEK)


def valid_tow(tow) -> bool:
    return isinstance(tow, (int, float)) and 0 <= tow < SECONDS_PER_WEEK


def to_utc(unix: float) -> datetime:
    return datetime.fromtimestamp(round(unix, 2), tz=timezone.utc)


def network_time_synced() -> bool | None:
    """Whether the computer's clock follows network time. None if that cannot be found out."""
    cmd = ["w32tm", "/query", "/status"] if IS_WINDOWS else \
        ["timedatectl", "show", "-p", "NTPSynchronized", "--value"]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    if IS_WINDOWS:  # first line, in any language: "Leap Indicator: 0(...)", 3 means not synchronised
        first = r.stdout.strip().splitlines()[:1]
        value = first[0].rpartition(b":")[2].strip()[:1] if first else b""
        return value != b"3" if value.isdigit() else None
    return r.stdout.strip() == b"yes" and not _chrony_follows_gps()


def _chrony_follows_gps() -> bool:
    """Whether chrony takes the time from gpsd: then the clock proves nothing about the GPS week."""
    try:
        r = subprocess.run(["chronyc", "-c", "tracking"], capture_output=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and r.stdout.split(b",")[1:2] == [CHRONY_REFID]


class GpsClock:
    """Turns the receiver's time of week into UTC and remembers the last good time."""

    SYNC_CHECK_INTERVAL_S = 30

    def __init__(self, state_file: Path | None = None, clock=time.time, monotonic=time.monotonic,
                 synced=network_time_synced):
        self.state_file = state_file or config_dir() / "last_time.json"
        self._clock, self._monotonic, self._synced = clock, monotonic, synced
        self._sync_state, self._sync_checked = None, None
        saved = read_json(self.state_file)
        saved = saved if isinstance(saved, dict) else {}
        self.good = saved.get("unix") if isinstance(saved.get("unix"), (int, float)) else None  # last trusted time
        self.week_error = saved.get("week_error") if saved.get("week_error") in (-1, 0, 1) else WEEK_ERROR
        self._error_seen, self._error_count = None, 0
        self.week_wait_s = 0.0  # no time for this long at the start, if the receiver's week may still come
        self._first_set: float | None = None
        self._receiver_base: float | None = None  # Unix minus monotonic time, by the receiver's week
        self._contradictions = 0
        self._session = None  # last time of this run, trusted or not, so that weeks count on
        self._saved_at = None
        self._tow, self._tow_since = None, 0.0

    def network_synced(self) -> bool | None:
        now = self._monotonic()
        if self._sync_checked is None or now - self._sync_checked >= self.SYNC_CHECK_INTERVAL_S:
            self._sync_state, self._sync_checked = self._synced(), now
        return self._sync_state

    def _stuck(self, tow) -> bool:
        now = self._monotonic()
        if tow != self._tow:
            self._tow, self._tow_since = tow, now
        return now - self._tow_since > STUCK_AFTER_S

    def resolve(self, tow, week: int | None = None) -> dict:
        """Describe the moment of this time of week. "utc" is None if there is no valid time.

        `week` is the receiver's, as received.
        """
        clock = self._clock()
        synced = self.network_synced()
        info = {"source": None, "utc": None, "local": None, "week_source": None, "trusted": False,
                "network_synced": synced, "clock_minus_gps_s": None}
        if not valid_tow(tow) or self._stuck(tow):
            return info

        now = self._monotonic()
        if self._first_set is None:
            self._first_set = now
        if synced:
            unix, week_source, trusted = resolve_week(tow, clock), "network", True
            self._learn_week_error(week, tow, unix)
            self._receiver_base = None
        elif (by_receiver := self._by_receiver(tow, week, now)) is not None:
            unix, week_source, trusted = by_receiver, "receiver", True
        elif now - self._first_set < self.week_wait_s:
            return info  # rather no time for some seconds than a wrong date
        else:
            known = [t for t in (clock, self.good, self._session, PROGRAM_EPOCH_UNIX) if t is not None]
            unix, week_source = resolve_week(tow, max(known)), "last known"
            # Remember it only if the last good time leads to the same week. Otherwise a computer
            # clock that is ahead by years would be remembered for good.
            trusted = self.good is not None and unix == resolve_week(tow, self.good)

        self._session = unix
        if trusted:
            self._remember(unix)
        info.update(describe(unix, "receiver"), week_source=week_source, trusted=trusted,
                    clock_minus_gps_s=round(clock - unix, 2))
        return info

    def _by_receiver(self, tow: float, week: int | None, now: float) -> float | None:
        """Unix time by the receiver's week, also while single sets come without it. None if it never came."""
        base = self._receiver_base
        if week is not None and FIRST_WEEK <= week - self.week_error < FIRST_WEEK + WEEK_SPAN:
            unix = gps_to_unix(week - self.week_error, tow)
            if unix >= PROGRAM_EPOCH_UNIX - REFERENCE_SLACK_S:
                if base is None or abs(unix - now - base) < SECONDS_PER_WEEK / 2:
                    self._contradictions = 0
                    self._receiver_base = unix - now
                    return unix
                self._contradictions += 1
                if self._contradictions >= CHANGE_SETS:
                    self._contradictions = 0
                    self._receiver_base = unix - now
                    return unix
        return None if base is None else week_near(tow, now + base)

    def _learn_week_error(self, week: int | None, tow: float, unix: float):
        """Compare the receiver's week with network time: other firmware may count differently."""
        if week is None or not 0 <= week < 100_000:
            return
        error = week - round((unix - gps_to_unix(0, tow)) / SECONDS_PER_WEEK)
        self._error_count = self._error_count + 1 if error == self._error_seen else 1
        self._error_seen = error
        if self._error_count >= LEARN_SETS and error in (-1, 0, 1) and error != self.week_error:
            self.week_error = error
            self._saved_at = None  # save it with this set

    def _remember(self, unix: float):
        self.good = unix
        now = self._monotonic()
        if self._saved_at is not None and now - self._saved_at < SAVE_INTERVAL_S:
            return
        self._saved_at = now
        try:
            write_json(self.state_file, {"unix": unix, "utc": to_utc(unix).isoformat(),
                                         "week_error": self.week_error})
        except OSError:
            pass  # tried again after the next interval

    def computer_time(self) -> dict:
        """The computer's own clock, labelled as such, for a position entered by hand."""
        return {**describe(self._clock(), "computer clock"), "week_source": None, "trusted": False,
                "network_synced": self.network_synced(), "clock_minus_gps_s": None}


def describe(unix: float, source: str) -> dict:
    utc = to_utc(unix)
    return {"source": source, "utc": utc.isoformat().replace("+00:00", "Z"),
            "local": utc.astimezone().isoformat()}


def parse_utc(text: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")) if text else None
    except ValueError:
        return None
