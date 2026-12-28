"""Average position over some minutes, for a receiver that stays in one place."""

import math
import time

EARTH_RADIUS_M = 6371000.0


class PositionAverage:
    MOVED_M = 100.0  # farther than this from the middle, the receiver has probably been moved

    def __init__(self, monotonic=time.monotonic):
        self._monotonic = monotonic
        self._samples: list[tuple[float, float, float | None]] = []
        self._last_key = None
        self._start: float | None = None
        self._seconds = 0.0
        self.running = False

    def start(self, minutes: float):
        self._samples, self._last_key = [], None
        self._start, self._seconds, self.running = self._monotonic(), minutes * 60, True

    def cancel(self):
        self.running = False

    def add(self, key, lat: float, lon: float, alt: float | None):
        """Add a position. `key` tells sets apart: the same one is counted once."""
        if self.running and self._monotonic() - self._start >= self._seconds:
            self.running = False
        if self.running and key is not None and key != self._last_key:
            self._last_key = key
            self._samples.append((lat, lon, alt))

    def status(self) -> dict:
        elapsed = self._monotonic() - self._start if self._start is not None else 0.0
        if self.running and elapsed >= self._seconds:
            self.running = False
        return {"running": self.running, "elapsed_s": round(min(elapsed, self._seconds)),
                "duration_s": round(self._seconds), "count": len(self._samples), "result": self._result()}

    def _result(self) -> dict | None:
        if not self._samples:
            return None
        lat0, lon0, _ = self._samples[0]
        # Metres north and east of the first position, which also works across the 180th meridian
        east_scale = EARTH_RADIUS_M * math.cos(math.radians(lat0))
        north = [math.radians(lat - lat0) * EARTH_RADIUS_M for lat, _, _ in self._samples]
        east = [math.radians((lon - lon0 + 180) % 360 - 180) * east_scale for _, lon, _ in self._samples]
        n, e = sum(north) / len(north), sum(east) / len(east)
        distances = sorted(math.hypot(a - n, b - e) for a, b in zip(north, east))
        lon = lon0 + math.degrees(e / east_scale)
        altitudes = [alt for _, _, alt in self._samples if alt is not None]
        return {
            "lat": round(lat0 + math.degrees(n / EARTH_RADIUS_M), 8),
            "lon": round((lon + 180) % 360 - 180, 8),
            "alt": round(sum(altitudes) / len(altitudes), 2) if altitudes else None,
            # Radius around the average that holds 95 % of the positions
            "spread_m": round(distances[math.ceil(0.95 * len(distances)) - 1], 2),
            "moved": distances[-1] > self.MOVED_M,
        }
