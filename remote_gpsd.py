"""Another gpsd server as the source of the local gpsd: "gpsd://server:port".

Measured with gpsd 3.22 and 3.25: gpsd ends if that server does not answer when it starts, and does not
connect again after it was lost, nor tells anybody. So it is restarted once the server has data again.
"""

import json
import logging
import re
import socket
import threading
import time

logger = logging.getLogger(__name__)

SCHEME = "gpsd://"
DEFAULT_PORT = 2947
_ADDRESS = re.compile(r"gpsd://(?:\[([0-9A-Fa-f:.]+)\]|([A-Za-z0-9][A-Za-z0-9._-]*))(?::([0-9]{1,5}))?/?", re.ASCII)


def split_device(path: str) -> tuple[str, str | None]:
    """gpsd names what it gets as "gpsd://server:port#device there": the source as configured, and that device."""
    if path.startswith(SCHEME) and "#" in path:
        source, device = path.split("#", 1)
        return source, device
    return path, None


def parse_address(source: str) -> tuple[str, int] | None:
    match = _ADDRESS.fullmatch(split_device(source)[0])
    port = int(match.group(3) or DEFAULT_PORT) if match else 0
    return (match.group(1) or match.group(2), port) if 0 < port < 65536 else None


def is_this_computer(host: str) -> bool:
    try:
        addresses = {(info[0], info[4]) for info in socket.getaddrinfo(host, 0, type=socket.SOCK_STREAM)}
    except (OSError, UnicodeError):
        return False
    for family, address in addresses:
        try:
            with socket.socket(family, socket.SOCK_STREAM) as sock:
                sock.bind(address)  # only possible with an address of our own
                return True
        except OSError:
            pass
    return False


def check_source(source: str, own_port: int = DEFAULT_PORT) -> str | None:
    """What is wrong with a gpsd server as a source, or None."""
    address = parse_address(source)
    if address is None:
        return f"Not a valid gpsd server: {source[:100]!r}"
    if address[1] == own_port and is_this_computer(address[0]):
        return "That is the gpsd of this computer: it cannot read from itself"
    return None


def ask(source: str, seconds: float = 4.0) -> dict:
    """What a gpsd server says: whether it answers, its devices, and whether one of them sends data."""
    result = {"answers": False, "version": None, "devices": [], "data": False, "fix": False, "error": None}
    address = parse_address(source)
    if address is None:
        return {**result, "error": "not a valid address"}
    end = time.monotonic() + seconds
    try:
        with socket.create_connection(address, timeout=min(seconds, 3)) as sock:
            wanted = split_device(source)[1]
            watch = {"enable": True, "json": True, **({"device": wanted} if wanted else {})}
            sock.sendall(f"?WATCH={json.dumps(watch)};\n".encode())
            rest = b""
            while (left := end - time.monotonic()) > 0 and not result["fix"] and len(rest) < 100_000:
                sock.settimeout(left)
                data = sock.recv(4096)
                if not data:
                    break
                *lines, rest = (rest + data).split(b"\n")
                for line in lines:
                    _take(line, result)
    except TimeoutError:
        if not result["answers"]:
            result["error"] = "it does not answer"
    except (OSError, UnicodeError) as e:
        result["error"] = getattr(e, "strerror", None) or str(e)
    if not result["answers"] and not result["error"]:
        result["error"] = "something else than gpsd answers there"
    return result


def _take(line: bytes, result: dict):
    try:
        message = json.loads(line)
    except ValueError:
        return
    if not isinstance(message, dict):
        return
    kind = message.get("class")
    if kind == "VERSION":
        result["answers"], result["version"] = True, str(message.get("release"))[:40]
    elif kind == "DEVICES" and isinstance(message.get("devices"), list):
        result["devices"] = [str(d["path"])[:200] for d in message["devices"] if isinstance(d, dict) and d.get("path")][:20]
    elif kind in ("TPV", "SKY"):
        result["data"] = True
        result["fix"] = result["fix"] or (kind == "TPV" and message.get("mode") in (2, 3))


class RemoteWatch:
    """Restarts gpsd when a server it should read from has data, but gpsd does not pass them on."""

    SILENT_S = 10  # a server sends every second
    FIRST_PAUSE_S, MAX_PAUSE_S = 20, 300

    def __init__(self, configured, last_seen, service_state, restart, ask=ask, monotonic=time.monotonic):
        """The first four are functions: the sources, when gpsd last passed on data of one, gpsd's state, restart."""
        self._configured, self._last_seen, self._service_state, self._restart = configured, last_seen, service_state, restart
        self._ask, self._monotonic = ask, monotonic
        self._states: dict[str, dict] = {}
        self._pause, self._next = self.FIRST_PAUSE_S, 0.0
        self._closing = threading.Event()

    def states(self) -> list[dict]:
        """For each server its source name and state: receiving, unreachable, silent, connecting, or stopped
        (the server has data, but the user has stopped gpsd here)."""
        return [{"source": source, **state} for source, state in self._states.items()]

    def check(self):
        states, restart, stopped = {}, False, None
        for source in self._configured():
            if not source.startswith(SCHEME):
                continue
            seen = self._last_seen(source)
            if seen is not None and self._monotonic() - seen < self.SILENT_S:
                states[source] = {"state": "receiving", "error": None}
                continue
            answer = self._ask(source)
            if not answer["answers"]:
                states[source] = {"state": "unreachable", "error": answer["error"]}
            elif not answer["data"]:
                states[source] = {"state": "silent", "error": None}
            else:
                if stopped is None:
                    stopped = self._service_state() not in ("active", "failed")
                states[source] = {"state": "stopped" if stopped else "connecting", "error": None}
                restart = not stopped
        self._states = states
        if not restart:
            if all(s["state"] == "receiving" for s in states.values()):
                self._pause, self._next = self.FIRST_PAUSE_S, 0.0
            return
        now = self._monotonic()
        if now < self._next:
            return
        self._next, self._pause = now + self._pause, min(self._pause * 2, self.MAX_PAUSE_S)
        logger.info("gpsd does not read from a gpsd server that has data, restarting gpsd")
        ok, message = self._restart()
        if not ok:
            logger.error(message)

    def start(self):
        self._closing.clear()
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self):
        self._closing.set()

    def _run(self):
        while not self._closing.wait(5):
            try:
                self.check()
            except Exception:
                logger.exception("gpsd servers not checked, going on")
