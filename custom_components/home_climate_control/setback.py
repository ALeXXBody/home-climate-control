"""Smart night/Away setbacks — learned per room, not fixed offsets.

Fixed preset offsets (away -4 °C etc.) ignore reality: a small room with
a hot radiator recovers 4 °C in 20 minutes (deep setback = big saving),
while a leaky hall may take three hours (deep setback = cold feet and a
brutal morning catch-up burn).

This learner measures each room's actual recovery speed every time it
comes out of a setback, then sizes that room's future setback depth so
recovery fits inside RECOVERY_TARGET_H:

    depth = recovery_rate(°C/h) × RECOVERY_TARGET_H   (clamped 1..5 °C)

Slow rooms converge to shallow setbacks; snappy rooms earn deep ones.
Fewer wasted catch-up burns + deeper savings where they are free.

Learning needs at least MIN_CYCLES completed setback→recovery cycles per
room; until then the classic fixed offsets apply. Everything persists
across restarts via the HA Store.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from homeassistant.helpers.storage import Store

from ._store import schedule_store_save

_LOGGER = logging.getLogger(__name__)

STORAGE_KEY = "home_climate_control_setbacks"
STORAGE_VERSION = 1

from .insulation import depth_scale_for_k
from .preheat import setback_depth_c

SETBACK_PRESETS = ("away", "eco")
RECOVERY_WATCH_S = 2 * 3600 # give up measuring after 2 h of recovery
MIN_CYCLES = 3              # completed cycles before offsets are trusted
LEARNED_MIN_C = -5.0        # deepest allowed learned offset
LEARNED_MAX_C = -1.0        # shallowest useful setback
EMA_ALPHA = 0.35            # smoothing for rate estimates
SAMPLE_MAX_AGE_S = 60 * 86400   # weather-tagged samples older than 60 d drop
SAMPLE_KEEP = 40            # bounded sample list per room
OUTDOOR_MATCH_C = 6.0       # condition-match kernel width, outdoor °C
FLOW_MATCH_C = 8.0          # condition-match kernel width, flow °C
MIN_SEGMENT_S = 15 * 60     # segments shorter than this are noise


class _RoomState:
    __slots__ = (
        "phase", "seg_t0", "seg_temp0", "cool_ema", "warm_ema",
        "cycles", "rec_samples", "samples",
    )

    def __init__(self) -> None:
        self.phase = "comfort"      # comfort | setback | recover
        self.seg_t0: float | None = None
        self.seg_temp0: float | None = None
        self.cool_ema: float | None = None
        self.warm_ema: float | None = None
        self.cycles = 0
        self.rec_samples: list[tuple[float, float]] = []
        # weather-tagged warm-rate samples: the conditions a recovery ran
        # at (outdoor temp, flow setpoint) travel with the measurement
        self.samples: list[dict[str, Any]] = []


class SetbackLearner:
    """Tracks per-room thermal behaviour around away/eco periods."""

    _insulation_k = None   # optional (zone) -> loss factor accessor

    def __init__(self, hass, *, enabled: bool = True) -> None:
        self.hass = hass
        self.enabled = enabled
        self.rooms: dict[str, _RoomState] = {}
        self._store = Store(hass, STORAGE_VERSION, STORAGE_KEY) if hass else None

    # ------------------------------------------------------------------ I/O
    async def async_load(self) -> None:
        if self._store is None:
            return
        try:
            data = await self._store.async_load() or {}
        except Exception:  # noqa: BLE001
            data = {}
        if not isinstance(data, dict):
            _LOGGER.warning("Setback store corrupt (non-object); ignoring")
            return
        for name, r in data.items():
            if not isinstance(r, dict):
                continue
            st = _RoomState()
            try:
                st.cool_ema = r.get("cool_ema")
                st.warm_ema = r.get("warm_ema")
                st.samples = [s for s in (r.get("samples") or [])
                              if isinstance(s, dict)][-SAMPLE_KEEP:]
                st.cycles = int(r.get("cycles", 0))
            except (TypeError, ValueError):
                continue
            self.rooms[name] = st
        if data:
            _LOGGER.info("Setback learner restored %d room(s)", len(data))

    def _persist(self) -> None:
        if self._store is None:
            return
        payload = {
            name: {
                "cool_ema": st.cool_ema,
                "warm_ema": st.warm_ema,
                "samples": st.samples[-SAMPLE_KEEP:],
                "cycles": st.cycles,
            }
            for name, st in self.rooms.items()
            if st.cool_ema is not None or st.warm_ema is not None or st.cycles
        }
        schedule_store_save(self.hass, self._store, payload, "setback", _LOGGER)

    # -------------------------------------------------------------- learning
    @staticmethod
    def _is_setback(preset: str | None) -> bool:
        return preset in SETBACK_PRESETS

    def _room(self, zone: str) -> _RoomState:
        return self.rooms.setdefault(zone, _RoomState())

    def in_cooling(self, zone: str) -> bool:
        """True while this room is inside an active setback cool-down."""
        st = self.rooms.get(zone)
        return bool(st and st.phase == "setback")

    def observe(
        self,
        zone: str,
        ts: float,
        temp: float | None,
        preset: str | None,
        *,
        heating_allowed: bool = True,
        outdoor: float | None = None,
        flow_sp: float | None = None,
    ) -> None:
        """Feed one temperature sample for a room.

        ts: unix seconds. heating_allowed False (window open / HVAC off)
        freezes learning — those temps describe physics we don't control.
        """
        if not self.enabled or temp is None or not heating_allowed:
            return
        st = self._room(zone)
        was = st.phase

        # ---- phase transitions on preset change --------------------------
        if self._is_setback(preset):
            if was != "setback":
                # entering setback: start a cooling segment
                st.phase = "setback"
                st.seg_t0, st.seg_temp0 = ts, temp
                st.rec_samples = []
            elif st.seg_t0 is not None:
                pass  # continue cooling segment
            return

        # preset is comfort/none/boost from here on
        if was == "setback":
            dur = ts - (st.seg_t0 or ts)
            if st.seg_temp0 is not None and dur >= MIN_SEGMENT_S:
                cool = (temp - st.seg_temp0) / (dur / 3600.0)  # °C/h (≤0)
                if st.cool_ema is None:
                    st.cool_ema = cool
                else:
                    st.cool_ema += EMA_ALPHA * (cool - st.cool_ema)
            st.phase = "recover"
            st.seg_t0, st.seg_temp0 = ts, temp
            st.rec_samples = [(ts, temp)]
            return

        if was == "recover":
            st.rec_samples.append((ts, temp))
            # chatty sensors must not make this list grow for hours
            st.rec_samples = st.rec_samples[-200:]
            t0 = st.seg_t0 or ts
            span = ts - t0
            gained = temp - (st.seg_temp0 if st.seg_temp0 is not None else temp)
            done = gained >= 0.8 or span >= RECOVERY_WATCH_S
            if done and span >= MIN_SEGMENT_S:
                warm = gained / (span / 3600.0)
                warm = max(0.2, min(12.0, warm))  # sanity clamp °C/h
                if st.warm_ema is None:
                    st.warm_ema = warm
                else:
                    st.warm_ema += EMA_ALPHA * (warm - st.warm_ema)
                st.cycles += 1
                # weather-tag the measurement: the conditions it ran at
                age_cut = ts - SAMPLE_MAX_AGE_S
                st.samples = [s for s in st.samples if s["ts"] >= age_cut][-SAMPLE_KEEP:]
                st.samples.append({
                    "ts": round(ts, 1), "warm": round(warm, 3),
                    "outdoor": round(outdoor, 2) if outdoor is not None else None,
                    "flow": round(flow_sp, 1) if flow_sp is not None else None,
                })
                st.phase = "comfort"
                st.seg_t0 = st.seg_temp0 = None
                st.rec_samples = []
                self._persist()

    # --------------------------------------------------------------- output
    def set_insulation_lookup(self, fn) -> None:
        """Inject the room loss-factor accessor (InsulationScorer.k_for).

        Feeds the setback-depth scaling: poorly insulated rooms get a
        shallower learned setback, tight envelopes can afford deeper.
        """
        self._insulation_k = fn

    def inject_warm_rate(self, zone: str, rate_cph: float) -> None:
        """Seed a measured warm-up rate from a calibration session.

        Behaves exactly like one honestly-observed recovery: EMA-combined
        with any existing estimate and counted as one completed cycle, so
        time-to-mature shrinks from "wait for real setbacks" to "a couple
        of cycles".
        """
        rate = max(0.2, min(12.0, float(rate_cph)))
        st = self._room(zone)
        if st.warm_ema is None:
            st.warm_ema = rate
        else:
            st.warm_ema += EMA_ALPHA * (rate - st.warm_ema)
        st.cycles += 1
        self._persist()
        _LOGGER.info("Injected calibration rate %.2f °C/h into '%s'", rate, zone)

    def warm_rate_for(self, zone: str) -> float | None:
        """Measured recovery speed °C/h, or None until first real sample."""
        st = self.rooms.get(zone)
        if st is None or st.warm_ema is None:
            return None
        return float(st.warm_ema)

    def _matched_rate(self, st, outdoor: float | None, flow_sp: float | None):
        """Warm rate for the CURRENT conditions: samples taken in similar
        weather and at a similar flow setpoint lead; the all-weather EMA
        anchors the blend. This is what makes the learning track the
        constantly-changing world instead of averaging it away."""
        import math as _math

        if not st.samples:
            return st.warm_ema
        age_cut = time.time() - SAMPLE_MAX_AGE_S
        recent = [s for s in st.samples if s["ts"] >= age_cut]
        if not recent:
            return st.warm_ema
        weights = []
        for s in recent:
            w = 1.0
            if outdoor is not None and s.get("outdoor") is not None:
                w *= _math.exp(-(((s["outdoor"] - outdoor) / OUTDOOR_MATCH_C) ** 2))
            if flow_sp is not None and s.get("flow") is not None:
                w *= _math.exp(-(((s["flow"] - flow_sp) / FLOW_MATCH_C) ** 2))
            weights.append(w)
        total = sum(weights)
        if total <= 1e-9:
            return st.warm_ema
        matched = sum(s["warm"] * w for s, w in zip(recent, weights)) / total
        anchor = st.warm_ema if st.warm_ema is not None else matched
        return 0.7 * matched + 0.3 * anchor

    def offset_for(
        self,
        zone: str,
        fallback: float,
        *,
        dead_time_s: float | None = None,
        outdoor: float | None = None,
        flow_sp: float | None = None,
    ) -> float:
        """Learned setback offset for a room, or the fixed fallback.

        Depth is sized so recovery_of(depth) + dead_time fits inside
        RECOVERY_TARGET_H — slow transport lag means a shallower night
        setback, not a cold room that cannot catch up in time.
        """
        if not self.enabled:
            return fallback
        st = self.rooms.get(zone)
        if (
            st is None
            or st.cycles < MIN_CYCLES
            or st.warm_ema is None
        ):
            return fallback
        rate = self._matched_rate(st, outdoor, flow_sp)
        depth = setback_depth_c(rate, dead_time_s)
        if self._insulation_k is not None:
            depth *= depth_scale_for_k(self._insulation_k(zone))
        return max(LEARNED_MIN_C, min(LEARNED_MAX_C, -depth))

    def as_dict(self) -> dict[str, Any]:
        rooms = {}
        for name, st in self.rooms.items():
            rooms[name] = {
                "cycles": st.cycles,
                "mature": st.cycles >= MIN_CYCLES,
                "learned_offset": (
                    round(self.offset_for(name, float("nan")), 2)
                    if st.cycles >= MIN_CYCLES else None
                ),
                "warm_rate": round(st.warm_ema, 2) if st.warm_ema else None,
                "cool_rate": round(st.cool_ema, 2) if st.cool_ema else None,
            }
        return {"enabled": self.enabled, "rooms": rooms}
