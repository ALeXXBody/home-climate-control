"""Per-room temperature history — the data behind the room sparkline,
the room chart and the time-on-target metric (2026-12-04).

One ring per room: (timestamp, temperature) samples taken on control
ticks, kept for LOOKBACK_H hours, persisted in the HA Store so history
survives restarts. Written only when a reading exists; sampled at most
once per SAMPLE_EVERY_S to keep the store small.

Pure helpers (downsample, time_on_target) are matrix-tested; the store
class only moves data.
"""
from __future__ import annotations

import logging

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

_LOGGER = logging.getLogger(__name__)

STORAGE_KEY = "home_climate_control_roomhist"
STORAGE_VERSION = 1
LOOKBACK_H = 24
SAMPLE_EVERY_S = 60.0
KEEP_POINTS_PER_ROOM = LOOKBACK_H * 60 // 5  # 5-min resolution cap: 288


def downsample(points: list[tuple[float, float]], max_points: int = 288) -> list[tuple[float, float]]:
    """Evenly thin a time-ordered series to max_points (keeps the last)."""
    if len(points) <= max_points:
        return list(points)
    step = len(points) / max_points
    out = [points[round(i * step)] for i in range(max_points - 1)]
    out.append(points[-1])
    return out


def time_on_target(
    points: list[tuple[float, float]],
    target: float | None,
    band: float = 0.5,
) -> float | None:
    """Share of samples within ±band of the target, as 0..1 (None: no data)."""
    if target is None or not points:
        return None
    hits = sum(1 for _, t in points if abs(t - target) <= band)
    return round(hits / len(points), 3)


class RoomHistory:
    """Per-room (t, temp) rings, persisted."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.rooms: dict[str, list[tuple[float, float]]] = {}
        self._loaded = False
        self._last_sample: dict[str, float] = {}
        self._store = Store(hass, STORAGE_VERSION, STORAGE_KEY) if hass else None

    async def async_load(self) -> None:
        if self._store is None or self._loaded:
            return
        try:
            data = await self._store.async_load()
            if isinstance(data, dict) and isinstance(data.get("rooms"), dict):
                rooms = {}
                for name, pts in data["rooms"].items():
                    if not isinstance(pts, list):
                        continue
                    series = []
                    for p in pts:
                        if (isinstance(p, (list, tuple)) and len(p) == 2
                                and isinstance(p[0], (int, float))
                                and isinstance(p[1], (int, float))):
                            series.append((float(p[0]), float(p[1])))
                    if series:
                        rooms[str(name)] = series
                self.rooms = rooms
        except Exception:  # noqa: BLE001
            _LOGGER.debug("room history load failed", exc_info=True)
        self._loaded = True

    async def async_save(self) -> None:
        if self._store is None:
            return
        try:
            await self._store.async_save({
                "rooms": {k: v for k, v in self.rooms.items()},
            })
        except Exception:  # noqa: BLE001
            _LOGGER.debug("room history save failed", exc_info=True)

    def observe(
        self, room: str, temp: float | None, now: float, *,
        force: bool = False,
    ) -> bool:
        """Add a sample when one is due. True when history changed.

        force=True bypasses the spacing (e.g. a manual reading) but still
        refuses implausible values.
        """
        if room is None or temp is None:
            return False
        try:
            temp = float(temp)
        except (TypeError, ValueError):
            return False
        if not (-30.0 < temp < 60.0):
            return False
        last_t = self._last_sample.get(room)
        if not force and last_t is not None and now - last_t < SAMPLE_EVERY_S:
            return False
        self._last_sample[room] = now
        series = self.rooms.setdefault(room, [])
        if series and now - series[-1][0] < SAMPLE_EVERY_S / 2:
            series[-1] = (now, temp)  # replace a too-close tail sample
        else:
            series.append((now, temp))
        cutoff = now - LOOKBACK_H * 3600.0
        while series and series[0][0] < cutoff:
            series.pop(0)
        if len(series) > KEEP_POINTS_PER_ROOM * 4:
            del series[: len(series) - KEEP_POINTS_PER_ROOM * 4]
        return True

    def series(
        self, room: str, *, max_points: int = 288,
    ) -> list[tuple[float, float]]:
        return downsample(self.rooms.get(room) or [], max_points)

    def forget(self, room: str) -> None:
        self.rooms.pop(room, None)
        self._last_sample.pop(room, None)

    def rename(self, old: str, new: str) -> None:
        if old in self.rooms:
            self.rooms[new] = self.rooms.pop(old)
        if old in self._last_sample:
            self._last_sample[new] = self._last_sample.pop(old)

    async def async_stop(self) -> None:
        """Persist on unload."""
        await self.async_save()

    def maybe_persist(self) -> None:
        """Save at most every 5 minutes (called from the control tick)."""
        import time as _t

        now = _t.monotonic()
        if now - getattr(self, "_last_persist", 0.0) < 300.0:
            return
        self._last_persist = now
        if self.hass is not None:
            self.hass.async_create_task(self.async_save())

    def as_payload(self, targets: dict[str, float | None]) -> dict:
        """Panel payload: downsampled series + time-on-target per room."""
        out = {}
        for name, _ in self.rooms.items():
            pts = self.series(name)
            out[name] = {
                "points": [[round(t, 1), round(v, 2)] for t, v in pts],
                "time_on_target": time_on_target(
                    self.rooms.get(name) or [], targets.get(name),
                ),
            }
        return out
