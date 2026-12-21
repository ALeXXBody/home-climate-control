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
STORAGE_VERSION = 2
KEEP_DAYS = 45

LOW_PRESSURE_BAR = 0.8
SLOW_LOSS_BAR = 0.3
SLOW_LOSS_WINDOW_D = 7
TOPUP_STEP_BAR = 0.3
TOPUP_HOLD_D = 2


def evaluate_pressure(days: dict[str, float], latest: float | None = None) -> dict:
    """Pure: pressure history (day -> the day's MINIMUM bar) → trend facts.

    THE DAY MINIMUM is the static floor: it occurs when the system is at
    its coolest and still, so it is immune to the noise that dominates
    raw readings — the DHW cycles warming the boiler body (+0.1..+0.4
    bar with the CH pump off), the CH heat-ups, the pump state. The
    false-alarm incident (2026-12-09): raw day-over-day deltas counted
    three "top-ups" that were thermal swings; the static floor was FLAT
    for ten days (1.50-1.70, Δ0.00 between halves).

    * low_now — the latest raw reading is below the sealed-system floor
    * slow_loss — the FLOOR fell ≥ 0.3 bar between the oldest and newest
      day of a ≥ 7-day window (a real leak drags the floor down)
    * topups_30d — the floor STEPPED UP ≥ 0.3 bar AND HELD for ≥ 2 days
      (a real refill is a sustained step, not a swing)
    """
    out = {
        "latest": None,
        "low_now": False,
        "slow_loss": False,
        "topups_30d": 0,
        "floor": None,
        "days": len(days),
    }
    if not days:
        return out
    keys = sorted(days)[-KEEP_DAYS:]
    vals = [days[k] for k in keys if isinstance(days[k], (int, float))]
    if not vals:
        return out
    out["latest"] = round(latest, 2) if latest is not None else None
    out["low_now"] = latest is not None and latest < LOW_PRESSURE_BAR
    out["floor"] = round(min(vals), 2)

    # slow loss: the FLOOR falling across a ≥ 7-day window
    if len(keys) >= SLOW_LOSS_WINDOW_D:
        first = keys[0]
        try:
            d0 = dtmod.date.fromisoformat(first)
            d1 = dtmod.date.fromisoformat(keys[-1])
            if (d1 - d0).days >= SLOW_LOSS_WINDOW_D:
                out["slow_loss"] = (days[first] - days[keys[-1]]) >= SLOW_LOSS_BAR
        except ValueError:
            pass

    # top-ups: the floor stepping up ≥ 0.3 bar AND holding ≥ 2 days —
    # a sustained step is a refill; a swing returns to the floor
    recent = keys[-30:]
    topups = 0
    for i, k in enumerate(recent):
        if i == 0:
            continue
        prev_keys = recent[:i]
        if not prev_keys:
            continue
        base = min(days[pk] for pk in prev_keys)
        if days[k] - base >= TOPUP_STEP_BAR:
            hold = [days[hk] for hk in recent[i:]
                    if (dtmod.date.fromisoformat(hk)
                        - dtmod.date.fromisoformat(k)).days < TOPUP_HOLD_D]
            if hold and min(hold) >= days[k] - 0.1:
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
        """Record the day's MINIMUM pressure (the static floor). True when
        the history changed. The last-reading semantics fed the thermal
        noise straight into the verdicts — the minimum cannot."""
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
        prev = self.days.get(day)
        self._latest = bar
        if prev is not None and bar >= prev:
            return False   # the floor only moves DOWN within a day
        self.days[day] = bar
        keys = sorted(self.days)
        if len(keys) > KEEP_DAYS:
            for k in keys[:-KEEP_DAYS]:
                self.days.pop(k, None)
        return True

    def evaluate(self) -> dict:
        return evaluate_pressure(self.days,
                                 getattr(self, "_latest", None))

    def as_dict(self) -> dict:
        return {
            "days": {k: self.days[k] for k in sorted(self.days)[-KEEP_DAYS:]},
            **self.evaluate(),
        }
