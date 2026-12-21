"""RoomClimateEntity: one heated room.

Architecture:
  HCS device  →  boiler gateway only (not part of any room)
  Room        →  one TRV climate entity + optional external temp sensor
                 If no external sensor is set, the TRV's own temperature is used.

HCC owns the room setpoint and drives boiler demand. The TRV is the actuator
in the room (and temperature source when no wall sensor is present).
"""

from __future__ import annotations

def _f_attr(x, dflt):
    try:
        return float(x) if x is not None else dflt
    except (TypeError, ValueError):
        return dflt


import datetime
import asyncio as _aio
import logging
import math
import time
from typing import Any

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, PRECISION_HALVES, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.storage import Store

from .const import (
    CONF_ZONE_CO2_SENSOR,
    CONF_ZONE_HUMIDITY_SENSOR,
    CONF_ZONE_LUX_SENSOR,
    CONF_ZONE_RADIATOR_KW,
    CONF_ZONE_TRV_POSITION,
    DEFAULT_MAX_ROOM_TEMP,
    DEFAULT_MIN_ROOM_TEMP,
    DEFAULT_TARGET_STEP,
    DEFAULT_ZONE_SETPOINT,
    DEFAULT_PRESET_TEMPS,
    HEAT_CONTROL_FLOOR,
    HEAT_CONTROL_VALVE,
    HEAT_CONTROL_MANUAL,
    PID_INTEGRAL_CLAMP,
    PID_KI,
    PID_KP,
    VALVE_HYST_PCT,
    VALVE_MIN_PCT,
    VALVE_OPEN_DEMAND,
    VALVE_PIN_INTERVAL_S,
    VALVE_WRITE_INTERVAL_S,
    VALVE_KICK_MAX_DELTA_PCT,  # closing steps this small need the kick
    VALVE_KICK_OPEN_PCT,
    VALVE_KICK_DWELL_S,
    VALVE_DRIFT_RECAL_PCT,
    TRV_DRIVE_MIN_OFFSET,
    TRV_DRIVE_MAX_OFFSET,
    TRV_EXT_PULL_MAX,
    ZONE_PRESETS,
    PRESET_BOOST,
    PRESET_AWAY,
)
from .balancing import BalanceMonitor
from .coast import CoastTracker, early_stop_push, restore_push
from .co2 import Co2Guard
from .pid import PID
from .preheat import lead_seconds
from .route_monitor import RouteMonitor, CAP_STEP_PCT
from .solar import SolarGain
from .window_detect import SlopeWindowDetector

_LOGGER = logging.getLogger(__name__)

def _as_list(value) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        return [value]
    return list(value)


DAYS_PER_WEEK = 7
SCHEDULE_TEMP_MIN = 5.0
SCHEDULE_TEMP_MAX = 30.0


def _parse_hhmm(text: Any) -> int | None:
    """'HH:MM' → minutes since midnight; None when malformed."""
    if not isinstance(text, str):
        return None
    parts = text.strip().split(":")
    if len(parts) != 2:
        return None
    try:
        h, m = int(parts[0]), int(parts[1])
    except (TypeError, ValueError):
        return None
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return h * 60 + m


def validate_zone_schedule(raw: Any) -> list[dict[str, Any]]:
    """Normalise + validate a room's time program; returns a clean list.

    Accepts None/[]/garbage and returns [] — a malformed program must never
    crash a control tick (rule 23: the failure mode is 'no schedule', not
    'no heat'). Each segment: {days: [0-6] (0=Mon), start: 'HH:MM',
    end: 'HH:MM', temp: °C}. A start after its end wraps midnight (the
    window belongs to its start day). Overlapping windows on the same day
    are dropped silently at read time — the save path rejects them loudly.
    """
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for seg in raw:
        if not isinstance(seg, dict):
            continue
        days = seg.get("days")
        if not isinstance(days, list):
            continue
        try:
            dayset = sorted({int(d) for d in days if 0 <= int(d) < DAYS_PER_WEEK})
        except (TypeError, ValueError):
            continue
        if not dayset:
            continue
        start = _parse_hhmm(seg.get("start"))
        end = _parse_hhmm(seg.get("end"))
        if start is None or end is None or start == end:
            continue
        try:
            temp = float(seg.get("temp"))
        except (TypeError, ValueError):
            continue
        if not SCHEDULE_TEMP_MIN <= temp <= SCHEDULE_TEMP_MAX:
            continue
        out.append({
            "days": dayset,
            "start": f"{start // 60:02d}:{start % 60:02d}",
            "end": f"{end // 60:02d}:{end % 60:02d}",
            "temp": round(temp, 1),
        })
    return out


def schedule_overlaps(schedule: list[dict[str, Any]]) -> bool:
    """True when any two segments share a day and their ranges overlap.

    Midnight-wrapping windows expand to [start, 1440) ∪ [0, end) before
    the pairwise check, so 22:00→06:00 correctly collides with 05:00→07:00.
    """
    spans: list[tuple[int, int, int]] = []  # (day, from_min, to_min)
    for seg in schedule:
        start = _parse_hhmm(seg.get("start"))
        end = _parse_hhmm(seg.get("end"))
        if start is None or end is None:
            return True  # malformed — treat as conflict
        for day in seg.get("days", []):
            if start < end:
                spans.append((day, start, end))
            elif start > end:
                spans.append((day, start, 1440))
                spans.append((day, 0, end))
    for i, (d1, a1, b1) in enumerate(spans):
        for d2, a2, b2 in spans[i + 1:]:
            if d1 == d2 and a1 < b2 and a2 < b1:
                return True
    return False


def _now_minutes(now: datetime | None = None) -> tuple[int, int]:
    """Local (minutes-since-midnight, weekday 0=Mon)."""
    dt = now or datetime.now()
    return dt.hour * 60 + dt.minute, dt.weekday()


def _in_window(seg: dict[str, Any], minutes: int, weekday: int) -> bool:
    days = seg.get("days") or []
    start = _parse_hhmm(seg.get("start"))
    end = _parse_hhmm(seg.get("end"))
    if start is None or end is None or weekday not in days:
        return False
    if start < end:
        return start <= minutes < end
    if start > end:   # wraps midnight; belongs to its start day
        return minutes >= start or minutes < end
    return False






class ZoneSensorMixin:
    """The sensors members of ZoneClimateEntity (extracted
    verbatim from zone.py — the same methods, the same self;
    the entity inherits this mixin)."""

    @property
    def temp_sensor_entity(self) -> str | None:
        return self._temp_sensor

    @property
    def trv_entity(self) -> str | None:
        return self._trv_entity

    @property
    def trv_entities(self) -> list[str]:
        return list(self._trv_climates)

    @property
    def window_sensor_entities(self) -> list[str]:
        return list(self._window_sensors)

    @callback
    def on_sensor_update(
        self, temperature: float | None, window_open: bool | None
    ) -> None:
        if temperature is not None:
            import time as _t

            self._last_temp_update = _t.time()
            self._current_temp = temperature
            self._temp_from_trv = False
        learner = getattr(self.coordinator, "setbacks", None)
        if (
            learner is not None
            and temperature is not None
            and self._hvac_mode == HVACMode.HEAT
            and not self._window_open
        ):
            import time as _t

            try:
                # Freeze cool-down learning while optimal-start is actively
                # heating — rising temps must not look like a slower cool.
                learner.observe(
                    self._zone_name(),
                    _t.time(),
                    temperature,
                    self._preset,
                    heating_allowed=not self._preheat_active,
                    outdoor=getattr(self.coordinator, "outdoor_temp", lambda: None)(),
                    flow_sp=getattr(self.coordinator, "flow_setpoint", None),
                )
            except Exception:  # noqa: BLE001
                _LOGGER.debug("setback observe failed", exc_info=True)
                pass
        # Bootstrap calibration: feed the active session, finish it when the
        # target gain is reached (restore + injection happen in the task).
        calibrator = getattr(self.coordinator, "calibration", None)
        if (
            calibrator is not None
            and temperature is not None
            and not self._window_open
        ):
            import time as _t

            try:
                result = calibrator.observe(self._zone_name(), _t.time(), temperature)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("calibration observe failed", exc_info=True)
                result = None
            if result is not None and self.hass is not None:
                self.hass.async_create_task(
                    self.coordinator.finish_calibration(result)
                )
        # Dead-time stopwatch: samples are checked against the armed heat
        # start; a confirmed rise closes the measurement for this room.
        estimator = getattr(self.coordinator, "deadtime", None)
        if (
            estimator is not None
            and temperature is not None
            and not self._window_open
        ):
            import time as _t

            try:
                estimator.observe(self._zone_name(), _t.time(), temperature)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("deadtime observe failed", exc_info=True)
                pass
        # Insulation score: samples inside genuine cool-down stretches
        # (setback phases) yield a weather-normalized loss factor per room.
        scorer = getattr(self.coordinator, "insulation", None)
        if (
            scorer is not None
            and learner is not None
            and temperature is not None
            and not self._window_open
        ):
            import time as _t

            try:
                outdoor = None
                getter = getattr(self.coordinator, "outdoor_temp", None)
                if callable(getter):
                    outdoor = getter()
                scorer.observe(
                    self._attr_name,
                    _t.time(),
                    temperature,
                    outdoor,
                    cooling=learner.in_cooling(self._zone_name()),
                )
            except Exception:  # noqa: BLE001
                _LOGGER.debug("insulation observe failed", exc_info=True)
                pass
        # Slope-based window detection (rooms without contact sensors):
        # a fast temperature drop trips the same pause a door sensor would.
        if self._slope_detector is not None and temperature is not None:
            import time as _t

            try:
                now_open = self._slope_detector.observe(
                    _t.time(), temperature, self._demand,
                    setpoint=self.effective_setpoint(),
                )
            except Exception:  # noqa: BLE001
                _LOGGER.debug("window-slope detect failed", exc_info=True)
                now_open = self._window_open
            if now_open != self._window_open:
                self._window_open = now_open
                if now_open:
                    self._invalidate_deadtime()
                    _LOGGER.info(
                        "%s: heat paused (suspected open window/door)",
                        self._attr_name,
                    )
                else:
                    _LOGGER.info(
                        "%s: temperature stable again — heating resumes",
                        self._attr_name,
                    )
        if window_open is not None:
            was_open = self._window_open
            self._window_open = window_open
            if window_open and not was_open:
                self._invalidate_deadtime()
        self._maybe_trv_calibration()
        self._safe_write_ha_state()

    def _maybe_trv_calibration(self) -> None:
        """Sonoff TRV + external sensor: keep the TRV's local reading
        aligned with the room sensor (see _push_trv_calibration)."""
        if not self._temp_sensor:
            return
        try:
            self.hass.async_create_task(self._push_trv_calibration("sensor update"))
        except Exception:  # noqa: BLE001
            _LOGGER.debug("best-effort step failed", exc_info=True)
            pass

    def _invalidate_deadtime(self) -> None:
        """Window just opened: a running dead-time stopwatch now measures
        open-air physics, not the heating system — discard it."""
        estimator = getattr(self.coordinator, "deadtime", None)
        if estimator is not None:
            try:
                estimator.invalidate(self._zone_name())
            except Exception:  # noqa: BLE001
                _LOGGER.debug("best-effort step failed", exc_info=True)
                pass

    @callback
    def on_trv_update(self) -> None:
        """TRV state changed — refresh temp/humidity if we use the TRV."""
        if not self._temp_sensor:
            self._refresh_temp_from_trv()
        if not self._humidity_sensor:
            self._refresh_humidity()
        self._sync_target_from_trv()
        self._coast_tick()
        self._safe_write_ha_state()
        # setup-time safety lives in _trv_state(): it no-ops while hass is
        # None, so wire_zone_sensors() can call this before entities attach.

    def _sync_target_from_trv(self) -> None:
        """Accept a setpoint changed AT the TRV (bidirectional sync).

        * valve-direct (TRVZB): NEVER. The TRV setpoint is HCC's own
          OUTPUT there — the valve drive commands it, and the coast
          machinery pushes it. Letting it flow back into the room dial
          let the app overwrite the owner's targets by itself (the
          24.5/18.0 dial incident: the owner watched their dials change
          with nobody touching them).
        * An echo of our own push (value equals `_last_pushed_sp`) is
          absorbed silently — that keeps the no-op suppression intact.
        * A genuinely different target was set by a person on the TRV
          itself: adopt it for the room (same manual-vs-preset semantics
          as a panel change — grid-equal presets get auto-selected, other
          values drop the preset and stick as user-manual until the next
          schedule window).
        """
        # valve-direct (TRVZB): the TRV setpoint is HCC's own OUTPUT —
        # the valve drive commands it and the coast machinery pushes it.
        # It must never flow back into the room dial (the 24.5/18.0 dial
        # incident: the app changed the owner's targets by itself).
        # heater_control is the decisive signal — no registry dependency
        # (the closing lookup can still be None during early boot).
        if self.heater_control == "valve":
            return
        st = self._trv_state()
        if st is None:
            return
        trv_target = (st.attributes or {}).get("temperature")
        if not isinstance(trv_target, (int, float)):
            return
        trv_target = float(trv_target)
        attrs = st.attributes or {}
        try:
            trv_min = float(attrs.get("min_temp"))
            trv_max = float(attrs.get("max_temp"))
        except (TypeError, ValueError):
            trv_min = trv_max = None
        # Our own push echo — or its clamp: many TRVs clamp the target to
        # their own min/max (higher than our setback). Adopting a clamp
        # would turn every eco/away night into a silent manual override.
        pushed = getattr(self, "_last_pushed_sp", None)
        if pushed is not None and abs(trv_target - pushed) <= 0.3:
            return
        trv_min = (st.attributes or {}).get("min_temp")
        trv_max = (st.attributes or {}).get("max_temp")
        if pushed is not None and (
            (isinstance(trv_min, (int, float))
             and abs(trv_target - trv_min) <= 0.3
             and pushed < float(trv_min))
            or (isinstance(trv_max, (int, float))
                and abs(trv_target - trv_max) <= 0.3
                and pushed > float(trv_max))
        ):
            # the TRV clamped our own push — echo, not intent; update the
            # echo anchor so the next push doesn't re-adopt the clamp
            self._last_pushed_sp = trv_target
            return
        if pushed is not None and trv_min is not None and (
            abs(trv_target - max(pushed, trv_min)) <= 0.3
            or (trv_max is not None and abs(trv_target - min(pushed, trv_max)) <= 0.3)
            or abs(pushed - trv_min) <= 0.3
            or (trv_max is not None and abs(pushed - trv_max) <= 0.3)
        ):
            _LOGGER.debug(
                "%s: TRV clamped %.1f (pushed %.1f) — echo, not a user change",
                self._zone_name(), trv_target, pushed,
            )
            return
        # already in agreement? (compare on the TRV grid: sub-step writes
        # are how a clamp/report rounds — not a user action)
        live_sp = self.effective_setpoint()
        try:
            step = float((st.attributes or {}).get("target_temp_step", 0.5))
        except (TypeError, ValueError):
            step = 0.5
        if abs(trv_target - float(live_sp)) <= max(0.3, step * 0.9):
            return
        prev_target = self._target_temp
        self._target_temp = trv_target
        self._align_preset_to_manual(trv_target)
        if self._preset in ("comfort", "eco", "away", "boost"):
            # a preset got auto-selected: keep the standing comfort target
            self._target_temp = prev_target
        self._preset_source = "user"   # sticky until the next schedule window
        self._debug(
            "trv",
            f"{self._zone_name()}: TRV target change adopted — "
            f"{trv_target:.1f} °C (Preset: {self._preset})",
        )

    # ── Per-room optional sensor feeds ────────────────────────────────────────────
    @callback
    def on_lux_update(self, lux: float | None) -> None:
        """Lux sensor reading — feeds the solar-gain detector."""
        self.solar.update(lux)
        self._safe_write_ha_state()

    @callback
    def on_co2_update(self, ppm: float | None) -> None:
        """CO₂ sensor reading — feeds the ventilation flag."""
        self.co2.update(ppm)
        self._safe_write_ha_state()

    def _refresh_temp_from_trv(self) -> None:
        temp = self._trv_current_temp()
        if temp is not None:
            self._current_temp = temp
            self._temp_from_trv = True

    def _trv_humidity(self) -> float | None:
        st = self._trv_state()
        if st is None:
            return None
        raw = st.attributes.get("current_humidity")
        if raw is None:
            return None
        try:
            pct = float(raw)
        except (TypeError, ValueError):
            return None
        if not 0.0 <= pct <= 100.0:
            return None
        return pct

    def _refresh_humidity(self) -> None:
        """External RH if configured; otherwise the TRV's own sensor."""
        if self._humidity_sensor and self.hass is not None:
            st = self.hass.states.get(self._humidity_sensor)
            if st is not None and st.state not in ("unknown", "unavailable"):
                try:
                    pct = float(st.state)
                except (TypeError, ValueError):
                    pct = None
                if pct is not None and 0.0 <= pct <= 100.0:
                    self._humidity_pct = pct
                    self._humidity_from_trv = False
                    return
        elif not self._humidity_sensor:
            th = self._trv_humidity()
            if th is not None:
                self._humidity_pct = th
                self._humidity_from_trv = True

    @callback
    def on_humidity_update(self, pct: float | None) -> None:
        """External humidity sensor reading (RH %)."""
        if pct is None:
            return
        try:
            v = float(pct)
        except (TypeError, ValueError):
            return
        if not 0.0 <= v <= 100.0:
            return
        self._humidity_pct = v
        self._humidity_from_trv = False
        self._safe_write_ha_state()

