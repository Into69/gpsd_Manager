"""A terminal for the serial port of a receiver.

While the converter reads the port, commands go through it: two programs reading one port would each get
half of the data. Otherwise the terminal opens the port itself.
"""

import re
import threading
import time
from collections import deque

import serial

from mcode_converter import LineBuffer

LINE_ENDS = {"crlf": "\r\n", "cr": "\r", "lf": "\n", "none": ""}
MAX_COMMAND = 1000


def check_command(text, line_end) -> str | None:
    """What is wrong with a command, or None."""
    if not isinstance(text, str) or len(text) > MAX_COMMAND or re.search(r"[\x00-\x1f\x7f\ud800-\udfff]", text):
        return f"A command is one line of text, up to {MAX_COMMAND} characters"
    if line_end not in LINE_ENDS:
        return "Unknown line end"
    return None if text or LINE_ENDS[line_end] else "Nothing to send"


class SerialTerminal:
    """What was sent and received, and the port if the terminal has opened it."""

    MAX_ENTRIES = 1000
    IDLE_S = 300  # the port is closed when no page has looked for this long
    PARTIAL_S = 0.5  # text without a line end, such as a prompt, is shown after this

    def __init__(self):
        self._entries: deque[dict] = deque(maxlen=self.MAX_ENTRIES)
        self._last_id = 0
        self._entries_lock = threading.Lock()
        self._lock = threading.RLock()  # held while opening, closing and writing
        self._serial = None
        self._reader: threading.Thread | None = None
        self._closing = threading.Event()
        self._looked_at = 0.0
        self.port: str | None = None  # that the terminal has open itself
        self.baudrate: int | None = None

    def add(self, kind: str, text: str, when: float | None = None):
        """kind: sent, received or info."""
        with self._entries_lock:
            self._last_id += 1
            self._entries.append({"id": self._last_id, "time": when or time.time(), "kind": kind, "text": text})

    def entries(self, after: int = 0) -> tuple[list[dict], int]:
        """The entries after this id, and the last id."""
        self._looked_at = time.monotonic()
        with self._entries_lock:
            if after > self._last_id:  # the program was restarted meanwhile
                after = 0
            return [e for e in self._entries if e["id"] > after], self._last_id

    def open(self, port: str, baudrate: int) -> tuple[bool, str]:
        with self._lock:
            self.close()
            try:
                self._serial = serial.Serial(port, baudrate, timeout=0.2, write_timeout=2)
            except Exception as e:  # pyserial also lets termios.error and others through
                return False, f"Cannot open {port}: {e}"
            self.port, self.baudrate = port, baudrate
            self._looked_at = time.monotonic()
            self._closing = threading.Event()
            self.add("info", f"Connected to {port} at {baudrate} baud")
            self._reader = threading.Thread(target=self._read, args=(self._serial, self._closing), daemon=True)
            self._reader.start()
            return True, f"Connected to {port}"

    def close(self, reason: str = "Disconnected"):
        """Close the port if the terminal has it open. It is free when this returns."""
        with self._lock:
            if self._serial is None:
                return
            self._closing.set()
            self._reader.join(3)
            self._serial = self.port = self.baudrate = None
            self.add("info", reason)

    def write(self, text: str, line_end: str) -> tuple[bool, str]:
        with self._lock:
            if self._serial is None or not self._reader.is_alive():
                return False, "Not connected"
            try:
                self._serial.write((text + LINE_ENDS[line_end]).encode())
            except Exception as e:
                return False, f"Not sent: {e}"
            self.add("sent", text)
            return True, "Sent"

    def is_open(self) -> bool:
        """Also notices a port that was lost."""
        with self._lock:
            if self._serial is not None and not self._reader.is_alive():
                self._serial = self.port = self.baudrate = None
            return self._serial is not None

    def _read(self, ser, closing: threading.Event):
        """Follow one port until it is closed or lost. Closes it, as no other thread may during a read."""
        lines, last_data = LineBuffer(), time.monotonic()
        try:
            while not closing.is_set():
                data = ser.read(ser.in_waiting or 1)
                now = time.monotonic()
                if data:
                    last_data = now
                elif now - last_data > self.PARTIAL_S:
                    data = b"\n"  # ends whatever is waiting; empty lines are not shown
                for line in lines.feed(data):
                    self.add("received", line)
                if now - self._looked_at > self.IDLE_S:
                    self.add("info", "Disconnected, as no page was open")
                    break
        except Exception as e:
            self.add("info", f"Connection lost: {e}")
        finally:
            try:
                ser.close()
            except Exception:
                pass
