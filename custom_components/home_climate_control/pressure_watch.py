"""Boiler pressure trending — slow loss and top-up detection (2026-12-04).

The board publishes system pressure with every telemetry tick; nothing
tracked it over time, so a slow leak (top-up, forget, repeat) went
unnoticed. This module keeps one last-observed pressure per local day in
the HA Store and derives three plain facts from the history:

* ``low_now`` — the latest pressure is below the sealed-system floor;
* ``slow_loss`` — the pressure fell ≥ 0.3 bar between the oldest and
  newest sample of a ≥ 7-day window;
* ``topups_30d`` — how many day-over-day rises ≥ 0.15 bar occurred in
  the last 30 days (a refill looks exactly like that).

The evaluation is a pure function; the watch ticks it and turns flags
into repair issues.
"""
from __future__ import annotations

import datetime as dtmod
import logging

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

_LOGGER = logging.getLogger(__name__)

STORAGE_KEY = "home_climate_control_pressure"
STORAGE_VERSION = 1
KEEP_DAYS = 45

LOW_PRESSURE_BAR = 0.8
SLOW_LOSS_BAR = 0.3
SLOW_LOSS_WINDOW_D = 7
TOPUP_RISE_BAR = 0.15
TOPUP_WINDOW_D = 30


def evaluate_pressure(days: dict[str, float]) -> dict:
    """Pure: pressure history (day -> last bar) → trend facts."""
    out = {
        "latest": None,
        "low_now": False,
        "slow_loss": False,
        "topups_30d": 0,
        "days": len(days),
    }
    if not days:
        return out
    keys = sorted(days)[-KEEP_DAYS:]
    vals = [days[k] for k in keys if isinstance(days[k], (int, float))]
    if not vals:
        return out
    latest = vals[-1]
    out["latest"] = round(latest, 2)
    out["low_now"] = latest < LOW_PRESSURE_BAR

    # slow loss: compare against the oldest sample of a ≥ 7-day window
    if len(keys) >= SLOW_LOSS_WINDOW_D:
        first = keys[0]
        try:
            d0 = dtmod.date.fromisoformat(first)
            d1 = dtmod.date.fromisoformat(keys[-1])
            if (d1 - d0).days >= SLOW_LOSS_WINDOW_D:
                out["slow_loss"] = (days[first] - latest) >= SLOW_LOSS_BAR
        except ValueError:
            pass

    # top-ups: day-over-day rises ≥ 0.15 bar within the last 30 days
    recent = keys[-TOPUP_WINDOW_D:]
    topups = 0
    for a, b in zip(recent, recent[1:]):
        if days[b] - days[a] >= TOPUP_RISE_BAR:
            topups += 1
    out["topups_30d"] = topups
    return out


class PressureWatch:
    """Collects daily pressures from the backend and evaluates trends."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.days: dict[str, float] = {}
        self._loaded = False
        self._store = Store(hass, STORAGE_VERSION, STORAGE_KEY) if hass else None

    async def async_load(self) -> None:
        if self._store is None or self._loaded:
            return
        try:
            data = await self._store.async_load()
            if isinstance(data, dict) and isinstance(data.get("days"), dict):
                self.days = {
                    str(k): float(v) for k, v in data["days"].items()
                    if isinstance(v, (int, float))
                }
        except Exception:  # noqa: BLE001
            _LOGGER.debug("pressure history load failed", exc_info=True)
        self._loaded = True

    async def async_save(self) -> None:
        if self._store is None:
            return
        try:
            await self._store.async_save({"days": dict(self.days)})
        except Exception:  # noqa: BLE001
            _LOGGER.debug("pressure history save failed", exc_info=True)

    def observe(self, bar: float | None, now: float | None = None) -> bool:
        """Record today's latest pressure. True when the history changed."""
        if bar is None:
            return False
        try:
            bar = float(bar)
        except (TypeError, ValueError):
            return False
        if not (0.0 < bar < 5.0):  # outside any sealed-system range: junk
            return False
        t = float(now) if now is not None else __import__("time").time()
        day = dtmod.datetime.fromtimestamp(t).strftime("%Y-%m-%d")
        if self.days.get(day) == bar:
            return False
        self.days[day] = bar
        keys = sorted(self.days)
        if len(keys) > KEEP_DAYS:
            for k in keys[:-KEEP_DAYS]:
                self.days.pop(k, None)
        return True

    def evaluate(self) -> dict:
        return evaluate_pressure(self.days)

    def as_dict(self) -> dict:
        return {
            "days": {k: self.days[k] for k in sorted(self.days)[-KEEP_DAYS:]},
            **self.evaluate(),
        }
