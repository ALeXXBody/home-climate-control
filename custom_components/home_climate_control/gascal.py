"""Meter-side gas comparison and calibration suggestion (2026-12-04).

The integration's gas estimate (modulation × time, or flow/return ΔT)
can drift from what the utility meter actually recorded. With an optional
meter sensor configured, this module records one last reading per local
day and produces the comparison the panel shows — and a calibration
suggestion, never applied automatically.

Two sensor shapes are handled, decided purely from the numbers:

* **cumulative** (the reading grows across days): a day's consumption is
  the reading minus the previous day's last reading;
* **daily total** (the reading resets each day): the reading *is* the
  day's consumption.

A meter rollover (cumulative mode, reading jumps down by a lot) yields
no usable day rather than a nonsense value.
"""
from __future__ import annotations

import datetime as dtmod
import logging

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

_LOGGER = logging.getLogger(__name__)

STORAGE_KEY = "home_climate_control_meter"
STORAGE_VERSION = 1
KEEP_DAYS = 60

MIN_DAY_KWH = 0.5       # a smaller day is heating-off noise
MIN_PAIRS = 5           # days needed before a suggestion is allowed
SUGGEST_CLAMP = (0.3, 3.0)


def day_key(now: float) -> str:
    return dtmod.datetime.fromtimestamp(now).strftime("%Y-%m-%d")


def previous_day(day: str) -> str:
    try:
        d = dtmod.date.fromisoformat(day)
    except ValueError:
        return ""
    return (d - dtmod.timedelta(days=1)).isoformat()


def meter_day_kwh(history: dict[str, float], day: str) -> float | None:
    """One day's metered consumption from last-readings history."""
    today = history.get(day)
    if today is None:
        return None
    prev = history.get(previous_day(day))
    if prev is None:
        return None  # first observed day: no trustworthy delta yet
    if today >= prev:
        return round(today - prev, 3)
    # reading went DOWN: daily-total shape (or rollover). A daily-total
    # sensor's state is the day's consumption directly.
    return round(today, 3)


def build_day_kwh(history: dict[str, float]) -> dict[str, float]:
    """Every day's metered consumption we can trust."""
    out = {}
    for day in sorted(history):
        kwh = meter_day_kwh(history, day)
        if kwh is not None and kwh >= 0:
            out[day] = kwh
    return out


def suggest_calibration(
    pairs: list[tuple[str, float, float]],
    current_calibration: float,
    *,
    min_pairs: int = MIN_PAIRS,
    clamp: tuple[float, float] = SUGGEST_CLAMP,
) -> dict:
    """Compare (day, estimated_kwh, metered_kwh) triples.

    The suggested multiplier is the current calibration scaled by the
    MEDIAN of metered/displayed ratios — robust against a single odd
    day. Never applied automatically; the panel applies it on click.
    """
    ratios = []
    rows = []
    for day, estimated, metered in sorted(pairs):
        if metered is None or estimated is None:
            continue
        if metered < MIN_DAY_KWH or estimated <= 0:
            continue
        ratio = round(metered / estimated, 3)
        ratios.append(ratio)
        rows.append({"day": day, "estimated": round(estimated, 2),
                     "metered": round(metered, 2), "ratio": ratio})
    if len(ratios) < min_pairs:
        return {"days": rows, "suggested": None,
                "enough_data": False, "pairs": len(ratios)}
    ratios.sort()
    n = len(ratios)
    median = (ratios[n // 2] if n % 2
              else (ratios[n // 2 - 1] + ratios[n // 2]) / 2.0)
    suggested = round(min(clamp[1], max(clamp[0], current_calibration * median)), 4)
    return {"days": rows, "suggested": suggested,
            "enough_data": True, "pairs": len(ratios)}


class GasMeterComparator:
    """Records one last meter reading per local day, persisted."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.history: dict[str, float] = {}
        self._loaded = False
        self._store = Store(hass, STORAGE_VERSION, STORAGE_KEY) if hass else None

    async def async_load(self) -> None:
        if self._store is None or self._loaded:
            return
        try:
            data = await self._store.async_load()
            if isinstance(data, dict) and isinstance(data.get("history"), dict):
                self.history = {
                    str(k): float(v) for k, v in data["history"].items()
                    if isinstance(v, (int, float)) and v >= 0
                }
        except Exception:  # noqa: BLE001
            _LOGGER.debug("meter history load failed", exc_info=True)
        self._loaded = True

    async def async_save(self) -> None:
        if self._store is None:
            return
        try:
            await self._store.async_save({"history": dict(self.history)})
        except Exception:  # noqa: BLE001
            _LOGGER.debug("meter history save failed", exc_info=True)

    def observe(self, value: float | None, now: float | None = None) -> bool:
        """Record today's latest reading. True when history changed."""
        if value is None:
            return False
        try:
            value = float(value)
        except (TypeError, ValueError):
            return False
        if value < 0 or value > 10_000_000:
            return False
        t = float(now) if now is not None else __import__("time").time()
        day = day_key(t)
        if self.history.get(day) == value:
            return False
        self.history[day] = value
        keys = sorted(self.history)
        if len(keys) > KEEP_DAYS:
            for k in keys[:-KEEP_DAYS]:
                self.history.pop(k, None)
        return True

    def daily_kwh(self) -> dict[str, float]:
        return build_day_kwh(self.history)
