"""Coast compensation — close the valve early by the room's own overshoot.

Physics: when a TRV closes at target, the radiator stays full of hot
water and keeps radiating; a thermally slow room coasts PAST the target
by degrees (the field case: 3 °C of coast at a 0.2 °C/h decay — ~15 h
above target, gas burned for nothing, the panel claiming "At target").

Coast-compensation: while the room is actively RISING toward its target
and the remaining distance is smaller than the room's learned coast, the
setpoint pushed to the TRV is lowered by the coast — the valve closes at
(target − coast) and the coast lands the room ON the target.

The coast is LEARNED per room: after every heating→closed transition the
tracker watches the room for its peak and the decline that follows;
peak − close-temp is one coast sample; an EMA keeps the estimate stable
and honest (a wrong estimate self-corrects over a cycle or two).

Pure logic: no Home Assistant imports, host-testable.
"""
from __future__ import annotations

from typing import Any

CLOSE_WATCH_S = 2 * 3600      # max time watching for the post-close peak
COAST_MIN = 0.3               # smaller overshoots are noise, ignore
COAST_MAX = 6.0               # a larger "coast" is another heat source
COAST_EMA = 0.5               # blend of the new sample into the estimate
COAST_ACTIVE_MIN = 0.5        # don't early-stop below this learned coast
APPROACH_SLACK = 0.2          # °C before (target − coast) that counts as
                              # "the early-stop window is reached"
RISING_MIN_CPH = 0.05         # °C/h rise that counts as "actively rising"
RESTORE_AFTER_S = 10 * 60     # the room stopped rising → restore the real
                              # target (the coast is done or never came)
RESTORE_AT_TARGET = 0.2       # within this of the target → restore


class CoastTracker:
    """Learns a room's coast (the post-close overshoot) from the room's
    own temperature. Feed one sample per control tick."""

    def __init__(self, coast_deg: float = 0.0) -> None:
        self.coast_deg = float(coast_deg)
        self._close_temp: float | None = None
        self._peak: float | None = None
        self._since: float | None = None
        self._prev_heating: bool | None = None

    def feed(self, ts: float, temp: float, trv_heating: bool) -> str | None:
        """One sample. Returns "coast" when a fresh sample was folded in."""
        if temp is None:
            return None
        ev = None
        heating_now = bool(trv_heating)
        prev = self._prev_heating
        self._prev_heating = heating_now

        if self._since is None:
            # the close moment: the TRV was heating and just stopped
            if prev is True and not heating_now:
                self._close_temp = temp
                self._peak = temp
                self._since = ts
            return None

        # watching the coast: track the peak, end on the decline or timeout
        if temp > (self._peak if self._peak is not None else temp):
            self._peak = temp
        if ts - self._since >= CLOSE_WATCH_S or (
            self._peak is not None and temp < self._peak
        ):
            sample = (self._peak or self._close_temp or temp) - (
                self._close_temp or temp)
            if COAST_MIN <= sample <= COAST_MAX:
                self.coast_deg = round(
                    sample if self.coast_deg <= 0
                    else COAST_EMA * sample + (1.0 - COAST_EMA) * self.coast_deg, 2)
                ev = "coast"
            self._close_temp = None
            self._peak = None
            self._since = None
        return ev

    def watching(self) -> bool:
        return self._since is not None


def early_stop_push(target: float | None,
                    current: float | None,
                    rising_cph: float,
                    coast_deg: float,
                    min_temp: float = 5.0) -> float | None:
    """The setpoint to push to the TRV during the approach, or None to
    push the real target.

    Fires only when the room is ACTIVELY RISING toward its target and the
    remaining distance is inside the coast window — a falling or idle room
    gets the real target (normal regulation)."""
    if target is None or current is None:
        return None
    if coast_deg < COAST_ACTIVE_MIN:
        return None
    if rising_cph < RISING_MIN_CPH:
        return None
    remaining = target - current
    if remaining <= RESTORE_AT_TARGET:
        return None  # already there — the coast is delivering
    if remaining > coast_deg + APPROACH_SLACK:
        return None  # far away — normal regulation
    pushed = round((target - coast_deg) * 2.0) / 2.0
    return max(min_temp, min(target, pushed))


def restore_push(current: float | None,
                 target: float | None,
                 rising_cph: float,
                 since_rise_stopped_s: float | None,
                 pushed: float | None) -> bool:
    """True when the early-stop push must give way to the real target:
    the room stopped rising for RESTORE_AFTER_S, or it reached the
    target's doorstep (the coast is delivering)."""
    if pushed is None:
        return False
    if current is not None and target is not None and (
            current >= target - RESTORE_AT_TARGET):
        return True
    if rising_cph < RISING_MIN_CPH and since_rise_stopped_s is not None:
        return since_rise_stopped_s >= RESTORE_AFTER_S
    return False
