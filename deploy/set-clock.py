#!/usr/bin/python3 -I
"""Moves the computer's clock by some seconds, for gpsd Manager. Installed by deploy/install.sh.

Runs as root, so it does nothing else and checks what it is given. It gets the correction and not the
time, or the time it takes to start would be missing.
"""
import re
import subprocess
import sys
import time

EARLIEST, LATEST = 1798416000, 4102444800  # 2026-12-28 and 2100-01-01


def main(args):
    if len(args) != 1 or not re.fullmatch(r"[+-][0-9]{1,10}(\.[0-9]{1,6})?", args[0], re.ASCII):
        return "One argument: the seconds to add, as +1.5 or -1.5"
    new = time.clock_gettime(time.CLOCK_REALTIME) + float(args[0])
    if not EARLIEST <= new < LATEST:
        return "The new time would be before 2026-12-28 or after 2099"
    time.clock_settime(time.CLOCK_REALTIME, time.clock_gettime(time.CLOCK_REALTIME) + float(args[0]))
    try:  # also the battery clock, if there is one
        subprocess.run(["/usr/sbin/hwclock", "--systohc", "--utc"], capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
