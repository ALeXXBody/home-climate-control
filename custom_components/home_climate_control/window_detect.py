"""Open-window detection from the temperature slope — no contact sensors.

A window dumped open in winter is dramatic: the room sheds 0.5–2 °C within
minutes, far faster than structural cooling ever does (a typical leaky room
loses well under 2 °C per *hour*). That contrast is the whole trick:

    fast drop  -> window (or door to cold) almost certainly open
    slow drift -> just weather; keep heating normally

When a drop faster than WINDOW_DROP_C within WINDOW_LOOKBACK_S is seen,
the detector reports "open" and the zone pauses heat exactly as if a real
door sensor had tripped — same flag, same panel badge, same demand cut.

Recovery is slope-gated: after a minimum pause, the heat resumes as soon
as the temperature has stopped falling (measured against a ~5-minute-old
sample), or at a hard MAX_PAUSE_S cap so a stuck state can never silently
freeze a room.

Only used for rooms WITHOUT physical window/door sensors; where contact
sensors exist they are strictly better and take precedence.

Pure logic: no Home Assistant imports, fully unit-testable.
"""

from __future__ import annotations

import logging
import time
from typing import Any

_LOGGER = logging.getLogger(__name__)

WINDOW_DROP_C = 0.35       # drop over the lookback span that trips detection
WINDOW_LOOKBACK_S = 8 * 60 # ...within this many minutes
SAMPLE_MAX_GAP_S = 5 * 60  # older samples beyond this gap are stale, dropped
MIN_PAUSE_S = 10 * 60      # shortest possible pause after a trip
SLOPE_REF_S = 5 * 60       # slope measured against a sample this old
SLOPE_CLOSE_CPH = -0.15    # °C/h; gentler than this counts as "stopped falling"
MAX_PAUSE_S = 45 * 60      # hard cap on a *cliff*-detected pause
ESCAPE_WINDOW_S = 30 * 60  # sustained-escape: heating vs falling, this horizon
ESCAPE_DROP_MIN = 0.2      # °C net falling across the horizon that counts
ESCAPE_DEMAND = 0.4        # ...while heating this hard (room demand share)
ESCAPE_DEFICIT_C = 1.0     # ...and the room still ~at setpoint (not starving)
SETPOINT_DROP_GUARD = 0.75 # a recent setpoint drop bigger than this suppresses
                           # the cliff trigger (schedule setback ≠ window open)


class SlopeWindowDetector:
    """Per-room state machine fed with temperature samples."""

    def __init__(self) -> None:
        # (ts, temp, demand) — demand rides along for the escape detector
        self.samples: list[tuple[float, float, float]] = []
        self.open = False
        self._opened_at: float | None = None
        self._last_drop_check: float | None = None
        self._escape_reason = None  # None | "cliff" | "escape"
        self._cap_norepeat_until: float = 0.0
        self._last_setpoint: float | None = None
        self._prev_setpoint: float | None = None  # setpoint-drop guard
        self._sp_drop_ts: float | None = None   # when a drop was seen

    # ------------------------------------------------------------------ feed
    def observe(
        self,
        ts: float,
        temp: float,
        demand: float | None = None,
        setpoint: float | None = None,
    ) -> bool:
        """Feed one sample; returns True while the room counts as 'open'.

        demand (0..1, the room's cached demand, never recomputed here) and
        setpoint (for the schedule-change guard) are optional.
        """
        if temp is None:
            return self.open
        if setpoint is not None:
            self._prev_setpoint = self._last_setpoint
            self._last_setpoint = setpoint

        # Drop stale history so long sensor outages can't fake a cliff.
        # While open we deliberately keep a longer tail: the recovery check
        # compares against samples several minutes old, and the sustained
        # detector compares against a half-hour horizon.
        keep = ESCAPE_WINDOW_S + 300.0
        self.samples = [(t, v, d) for (t, v, d) in self.samples if ts - t <= keep]
        self.samples.append((ts, temp, demand if demand is not None else 0.0))
        if len(self.samples) > 256:
            self.samples = self.samples[-256:]

        if not self.open:
            self._check_setpoint_drop(ts)
            if not self._recent_setpoint_drop(ts):
                self._check_for_drop(ts)
            if not self.open:
                self._check_for_escape(ts)
        else:
            self._check_for_recovery(ts)
        return self.open

    # --------------------------------------------------------------- phases
    def _recent_setpoint_drop(self, ts: float = None) -> bool:
        """A schedule/manual setpoint drop cools the room faster than
        structural losses — not an open window. The suppression stays
        active for two hours after the drop: a house cooling after a
        holiday or a big setback falls far longer than the original
        half-hour horizon, and re-tripping the cliff detector through
        that tail paused rooms over and over (2026-12 audit M2)."""
        if self._sp_drop_ts is not None and ts is not None:
            return ts - self._sp_drop_ts < 7200.0
        return False

    def _check_setpoint_drop(self, ts: float) -> None:
        """Latch the timestamp of any significant setpoint drop."""
        sp = self._last_setpoint
        if sp is None or self._prev_setpoint is None:
            return
        if self._prev_setpoint - sp > SETPOINT_DROP_GUARD:
            self._sp_drop_ts = ts

    def _check_for_drop(self, ts: float) -> None:
        """Closed phase: hunt for an abnormally fast temperature fall.

        Comparison stays inside its own WINDOW_LOOKBACK_S — history is kept
        longer for the sustained-escape detector, and mixing the horizons
        made slow structural cooling read like a cliff.
        """
        ref_ts = ref_temp = None
        for (t, v, _d) in self.samples:
            if ts - t <= WINDOW_LOOKBACK_S:
                ref_ts, ref_temp = t, v
                break
        newest_ts, newest_temp, _d1 = self.samples[-1]
        if ref_temp is None:
            return   # nothing inside the lookback horizon yet
        span = newest_ts - ref_ts
        if span < SAMPLE_MAX_GAP_S / 3:
            return  # need at least ~a couple minutes of context
        if newest_temp <= ref_temp - WINDOW_DROP_C:
            self._trip(ts, ref_temp, newest_temp)

    def _check_for_recovery(self, ts: float) -> None:
        """Open phase: close as soon as the fall has actually stopped.

        Strategy (same shape commercial TRVs use): enforce a minimum pause,
        then extend it only while the room is still measurably falling.
        Slope is measured against a sample ~SLOPE_REF_S old, so sensor
        jitter cannot end a pause and a slow bleed cannot hide in it.
        """
        assert self._opened_at is not None
        newest_ts, newest_temp, _dn = self.samples[-1]

        if newest_ts - self._opened_at < MIN_PAUSE_S:
            return

        # Reference sample: the one whose age is closest to SLOPE_REF_S.
        ref = None
        best = None
        for t, v, _d in self.samples[:-1]:
            age = newest_ts - t
            if age < SLOPE_REF_S / 2:
                break
            score = abs(age - SLOPE_REF_S)
            if best is None or score < best:
                best, ref = score, (t, v)
        if ref is None:
            return
        hours = (newest_ts - ref[0]) / 3600.0
        slope_cph = (newest_temp - ref[1]) / hours
        if slope_cph >= SLOPE_CLOSE_CPH:
            _LOGGER.info("Temperature stabilised (%.2f °C/h) — window pause ends", slope_cph)
            self._close(ts)
            return
        # Cliff pauses cap at MAX_PAUSE_S; escape pauses get a LONGER but
        # still finite cap — a misdiagnosed escape must never become an
        # indefinite cold-room lockout (heat paused → keeps falling →
        # stays paused).
        escape_cap = 3 * MAX_PAUSE_S
        cap = MAX_PAUSE_S if self._escape_reason != "escape" else escape_cap
        if ts - self._opened_at >= cap:
            _LOGGER.info(
                "Slope-window pause hit the %d min cap — clearing",
                cap // 60,
            )
            self._cap_norepeat_until = ts + 30 * 60.0
            self._close(ts)

    def _trip(self, ts: float, ref_temp: float, now_temp: float) -> None:
        recent = getattr(self, "_cap_norepeat_until", 0)
        if ts < recent:
            _LOGGER.debug("Slope-window trip suppressed after a cap clear")
            return
        self.open = True
        self._opened_at = ts
        self._escape_reason = "cliff"
        _LOGGER.info(
            "Fast temperature drop detected (%.1f → %.1f °C) — pausing heat",
            ref_temp,
            now_temp,
        )

    def _check_for_escape(self, ts: float) -> None:
        """Closed phase: catch SUSTAINED heat escaping — a room kept falling
        for half an hour while heating actually pushed. Windows opened
        gradually never paint the fast cliff; days-long open windows keep
        draining. A weak-radiator room is FLAT under the same conditions,
        which is the health screen's job, not a pause."""
        span = ESCAPE_WINDOW_S
        oldest = None
        for (t, v, d) in self.samples:
            if ts - t <= span:
                oldest = (t, v, d)
                break
        if oldest is None:
            return
        newest = self.samples[-1]
        span_s = newest[0] - oldest[0]
        if span_s < ESCAPE_WINDOW_S * 0.75:
            return   # horizon not yet covered
        drop = oldest[1] - newest[1]
        if drop < ESCAPE_DROP_MIN:
            return   # net effect not falling
        # heating share: averaged cached demand over the horizon
        dems = [d for (t, v, d) in self.samples if t >= oldest[0]]
        avg_demand = sum(dems) / len(dems) if dems else 0.0
        if avg_demand < ESCAPE_DEMAND:
            return
        # Setpoint guard: a room falling toward its NEW (lower) setpoint is
        # exactly the setback cooling tail. Escape only applies when the
        # room sits AT/BELOW its target and still falls.
        if self._last_setpoint is not None and newest[1] > self._last_setpoint:
            return
        if self._last_setpoint is not None and (
            self._last_setpoint - newest[1] > ESCAPE_DEFICIT_C
        ):
            return
        self.open = True
        self._opened_at = ts
        self._escape_reason = "escape"
        _LOGGER.info(
            "Sustained heat escape (%.2f °C over %d min at avg demand %.0f%%)"
            " — pausing heat",
            drop, span_s // 60, avg_demand * 100,
        )

    def _close(self, ts: float) -> None:
        self.open = False
        self._opened_at = None
        self._escape_reason = None
        self.samples = self.samples[-2:]  # re-arm on recent context only

    # ---------------------------------------------------------------- output
    def as_dict(self) -> dict[str, Any]:
        # setpoint guard must be evaluated against NOW — passing ts=0.0
        # made the flag always False (2026-12 audit cosmetic)
        return {
            "active": self.open,
            "reason": self._escape_reason,
            "since": self._opened_at,
            "samples": len(self.samples),
            "setpoint_guard": (
                self._recent_setpoint_drop(time.time())
                if self._sp_drop_ts is not None else False
            ),
        }


if __name__ == "__main__":  # pragma: no cover - manual sanity run
    d = SlopeWindowDetector()
    t0 = time.time()
    for i in range(10):
        d.observe(t0 + i * 60, 21.0 - i * 0.08)  # gentle cooling
    print("slow drift ->", d.observe(t0 + 600, 20.4))
    print("fast dump  ->", d.observe(t0 + 660, 19.9))
