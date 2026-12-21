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



class ZoneClimateEntity(ClimateEntity, RestoreEntity):
    """One heated room. Reports demand to the CentralController."""

    _attr_should_poll = False
    _attr_hvac_modes = [HVACMode.HEAT, HVACMode.OFF]
    _attr_preset_modes = ZONE_PRESETS

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator,
        entry: ConfigEntry,
        zone_cfg: dict[str, Any],
    ) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self._zone_cfg = zone_cfg

        name = zone_cfg["name"]
        self._attr_name = name
        self._attr_unique_id = f"{entry.entry_id}_room_{name}"
        self._attr_native_temperature_unit = UnitOfTemperature.CELSIUS
        self._attr_precision = PRECISION_HALVES
        self._attr_min_temp = DEFAULT_MIN_ROOM_TEMP
        self._attr_max_temp = DEFAULT_MAX_ROOM_TEMP
        self._attr_target_temperature_step = DEFAULT_TARGET_STEP
        self._attr_supported_features = (
            ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.PRESET_MODE
        )

        # Room = TRV (+ optional external wall sensor). Legacy multi-TRV
        # configs are accepted (first TRV is primary).
        trvs = _as_list(zone_cfg.get("trv_climates") or zone_cfg.get("trv"))
        self._trv_climates: list[str] = trvs
        self._trv_entity: str | None = trvs[0] if trvs else None
        self._temp_sensor = zone_cfg.get("temp_sensor") or None
        self._window_sensors: list[str] = _as_list(zone_cfg.get("window_sensors"))
        # House-model fields: which floor the room sits on and how its heat
        # is controlled (smart = addressable TRV, manual = hand-turned valve
        # HCC can only observe).
        try:
            self.floor: int = max(0, int(zone_cfg.get("floor", 0) or 0))
        except (TypeError, ValueError):
            self.floor = 0
        control = str(zone_cfg.get("heat_control", "smart") or "smart").lower()
        self.heater_control: str = (
            control
            if control in ("smart", "valve", "manual", HEAT_CONTROL_FLOOR)
            else "smart"
        )
        # Per-room time program (optional). Absent/empty = constant target
        # (the room heats at its setpoint around the clock). Segments are
        # validated at write time (validate_zone_schedule) and re-validated
        # defensively here — a hand-edited backup must never crash a tick.
        self.schedule: list[dict[str, Any]] = validate_zone_schedule(
            zone_cfg.get("schedule")
        )
        # Single time source for every schedule decision (evaluation,
        # optimal start). Tests inject a fixed clock; production uses the
        # wall clock. Two sources would let the program and its pre-heat
        # disagree — a bug the tests caught on the first run.
        self._schedule_clock = None
        # Valve-direct drive state (rate-limit + pin bookkeeping).
        self._valve_last_write: float = 0.0
        # Stuck-valve failover (smart rooms): when the TRV's own loop holds
        # the valve shut against real demand, HCC drives the opening directly
        # and hands the valve back the moment the TRV resumes modulating.
        self._valve_failover: bool = False
        self._valve_stuck_since: float | None = None
        self._valve_failover_rearm_until: float = 0.0
        self._valve_failover_notified: bool = False
        self._valve_failover_cmd: float | None = None
        self._valve_failover_cmd_at: float = 0.0
        self._valve_failover_idle_since: float | None = None
        self._valve_failover_saved_cap: float | None = None
        # TRV external-temperature keeper (smart rooms; see trv_keeper_tick):
        # HCC owns the feed, the select re-assert and the drift watch, so a
        # TRV whose vendor integration keeps flapping its source still runs
        # on the room's real temperature.
        self._trv_keep_feed_at: float = 0.0
        self._trv_keep_feed_val: float | None = None
        self._trv_keep_select_at: float = 0.0
        self._trv_keep_select_notified: bool = False
        self._trv_drift_since: float | None = None
        self._trv_drift: bool = False
        self._trv_drift_notified: bool = False
        self._trv_keep_feed_entity: str | None = None
        self._trv_keep_select_entity: str | None = None
        self._valve_pin_at: float = 0.0
        self._valve_last_exercise: float = 0.0
        self._valve_exercising = False
        # Rooms without physical sensors get slope-based detection instead:
        # an abnormally fast temperature drop pauses heat just like a
        # tripped door sensor would.
        self._slope_detector = (
            None if self._window_sensors else SlopeWindowDetector()
        )

        self._last_temp_update: float | None = None
        start = zone_cfg.get("demo_start_temp")
        try:
            self._current_temp: float | None = (
                float(start) if start is not None else None
            )
        except (TypeError, ValueError):
            self._current_temp = None
        try:
            self._target_temp: float = float(
                zone_cfg.get("setpoint", DEFAULT_ZONE_SETPOINT)
            )
        except (TypeError, ValueError):
            self._target_temp = float(DEFAULT_ZONE_SETPOINT)
        self._preset: str = "none"
        # "schedule" = last change came from timetable; "user" = sticky
        # until the schedule entity itself advances to a new window.
        self._preset_source: str = "schedule"
        self._hvac_mode: HVACMode = (
            HVACMode.HEAT if zone_cfg.get("demo_start_temp") is not None else HVACMode.OFF
        )
        self._window_open: bool = False
        self._temp_from_trv: bool = False
        # Reactive optimal-start: True while catch-up heat is running during
        # an away/eco setback so the room is warm when the recovery window
        # would otherwise already be blown.
        self._preheat_active: bool = False
        # Timed boost: a preset override with a backend-owned revert timer,
        # so a boost survives closing the browser. _boost_prev remembers
        # what the room returns to when the timer runs out.
        self._boost_prev: tuple[str, str] | None = None
        self._boost_until_ts: float | None = None
        self._boost_cancel = None
        self._holiday_prev: tuple[str, str] | None = None
        self._holiday_cancel = None
        self._was_user_sourced = False
        self._mode_store = None
        self._calib_entity: str | None = None
        # Coast compensation (v2): the learned post-close overshoot, the
        # tracker, and the early-stop state machine (coast.py is the pure
        # logic; the zone feeds it and applies the early-stop push).
        self._coast_deg: float = 0.0
        self._coast_tracker = None  # created when hass attaches
        self._coast_pushed_sp: float | None = None
        self._coast_rise_ring: list[tuple[float, float]] = []
        self._coast_rise_stopped_at: float | None = None
        # Route monitor (v2): the per-room trajectory watch — feed() on
        # every central tick, guidance cards exposed to the panel, and
        # the auto-apply path for the fixes the monitor marks safe.
        self._route = RouteMonitor(str(name))
        self._route_guidance: list[dict] = []
        self._opening_entity: str | None = None
        self._opening_checked: bool = False
        self._closing_entity: str | None = None
        self._closing_checked: bool = False
        # TRVZB motor health (valve-direct)
        self._valve_last_cmd_pct: float | None = None
        self._valve_motor_drift_pct: float = 0.0
        self._ha_logged: set = set()   # once-per-fire log keys
        self._calib_entity_checked: bool = False
        self._last_calib_written: float | None = None
        self._last_calib_ts: float | None = None
        self.holiday_until_ts: float | None = None
        self._schedule_preheat: bool = False

        # ── Per-room optional extras ────────────────────────────────────
        self._lux_sensor = zone_cfg.get(CONF_ZONE_LUX_SENSOR) or None
        self._co2_sensor = zone_cfg.get(CONF_ZONE_CO2_SENSOR) or None
        self._humidity_sensor = zone_cfg.get(CONF_ZONE_HUMIDITY_SENSOR) or None

        # ── Underfloor-heating room (heat_control="floor") ──────────────
        self._floor_loop = zone_cfg.get("floor_loop_entity") or None
        self._floor_mixer = zone_cfg.get("floor_mixer_entity") or None
        self._floor_surface_sensor = zone_cfg.get("floor_surface_sensor") or None
        self._floor_flow_sensor = zone_cfg.get("floor_flow_sensor") or None
        self._floor_pump = zone_cfg.get("floor_pump_entity") or None
        try:
            self._floor_surface_max = float(
                zone_cfg.get("floor_surface_max") or 29.0
            )
        except (TypeError, ValueError):
            self._floor_surface_max = 29.0
        if self.heater_control != HEAT_CONTROL_FLOOR:
            self._floor_loop = None
        self._floor_state: bool | None = None   # last commanded loop state
        # Echo of our own last TRV setpoint write — keeps the readback from
        # adopting our own action as a user change.
        self._last_pushed_sp: float | None = None
        self._floor_last_flip: float = -300.0  # first tick never dwell-limited
        self._floor_last_mixer: float | None = None
        self._floor_surface_ok = True
        self._humidity_pct: float | None = None
        self._humidity_from_trv: bool = False
        self._trv_position_entity = (
            zone_cfg.get(CONF_ZONE_TRV_POSITION) or None
        )
        try:
            self.radiator_kw = (
                float(zone_cfg[CONF_ZONE_RADIATOR_KW])
                if zone_cfg.get(CONF_ZONE_RADIATOR_KW) is not None
                else None
            )
        except (TypeError, ValueError):
            self.radiator_kw = None
        self.solar = SolarGain()
        self.co2 = Co2Guard()
        self.balance = BalanceMonitor()
        self._balance_store = None
        self._balance_samples_to_save = 0
        self._cap_last_ts: float | None = None
        self._valve_pct: float | None = None
        self._radiator_kw_est: float | None = None

        curve_coeff = coordinator.curve_coeff
        self.pid = PID(
            kp=PID_KP * max(0.5, min(curve_coeff, 2.0)),
            ki=PID_KI,
            kd=0.0,
            output_min=0.0,
            output_max=25.0,
            integral_clamp=PID_INTEGRAL_CLAMP,
        )
        self._pid_output: float = 0.0
        self._demand: float = 0.0

    def rescale_pid_for_curve(self, curve_coeff: float) -> None:
        """Re-scale the zone PID gain when auto-tune changes the curve.

        The PID kp is derived from the curve coefficient; without this the
        flow PID component keeps the stale gain after the base curve moved.
        """
        self.pid.kp = PID_KP * max(0.5, min(float(curve_coeff), 2.0))

    def _can_write_state(self) -> bool:
        """False until HA has attached this entity (entity_id + platform).

        Calling async_write_ha_state() before that raises
        NoEntitySpecifiedError and aborts the whole climate platform —
        every room then disappears on the next config-entry reload.
        """
        return bool(
            self.hass is not None
            and getattr(self, "entity_id", None)
            and getattr(self, "platform", None) is not None
        )

    def _safe_write_ha_state(self) -> None:
        if self._can_write_state():
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.coordinator.register_zone(self)

        # Balance history + auto-cap cooldown survive reloads/updates —
        # losing 2 h of valve samples on every minor release reads as
        # "the system forgot everything" for no reason.
        self._balance_store = Store(
            self.hass, 1, f"{self._attr_unique_id}_balance"
        )
        try:
            bal = await self._balance_store.async_load()
        except Exception:  # noqa: BLE001 - storage never blocks setup
            bal = None
        if isinstance(bal, dict):
            try:
                cap_ts = bal.get("cap_last_ts")
                if cap_ts is not None:
                    self._cap_last_ts = float(cap_ts)
            except (TypeError, ValueError):
                self._cap_last_ts = None
            self.balance.from_state(bal.get("balance") or {})
            try:
                cd = bal.get("coast_deg")
                if cd is not None:
                    self._coast_deg = float(cd)
            except (TypeError, ValueError):
                self._coast_deg = 0.0
            if self._coast_tracker is not None:
                self._coast_tracker.coast_deg = self._coast_deg
            try:
                self._route.from_state(bal.get("route"))
            except Exception:  # noqa: BLE001
                _LOGGER.debug("best-effort step failed", exc_info=True)
                pass

        # Seed temperature now that hass + entity_id exist.
        if self._temp_sensor:
            st = self.hass.states.get(self._temp_sensor)
            if st is not None and st.state not in ("unknown", "unavailable"):
                try:
                    v = float(st.state)
                    if math.isfinite(v):
                        self._current_temp = v
                        self._temp_from_trv = False
                except (TypeError, ValueError):
                    pass
        else:
            self._refresh_temp_from_trv()
        # Seed humidity from the configured sensor or the TRV itself.
        self._refresh_humidity()
        # Restore the user's last target across entry reloads. Zone cfgs only
        # carry the creation-time setpoint, so without this ANY options
        # update / reload silently reset rooms to DEFAULT_ZONE_SETPOINT.
        try:
            last = await self.async_get_last_state()
        except Exception:  # noqa: BLE001 - never block setup on restore
            last = None
        if last is not None:
            prev = last.attributes.get(ATTR_TEMPERATURE)
            if prev is not None:
                try:
                    restored = float(prev)
                except (TypeError, ValueError):
                    restored = None
                if restored is not None and DEFAULT_MIN_ROOM_TEMP <= restored <= DEFAULT_MAX_ROOM_TEMP:
                    self._target_temp = restored
            # hvac mode survives reloads too
            mode = last.state
            if mode == "off":
                self._hvac_mode = HVACMode.OFF
            elif mode == "heat":
                self._hvac_mode = HVACMode.HEAT
            preset = last.attributes.get("preset_mode")
            if preset in ZONE_PRESETS:
                self._preset = preset
        self._coast_tracker = CoastTracker(self._coast_deg)
        # Holiday/boost outlive reloads: the revert timers died with the
        # old entity — re-arm them (or expire an elapsed mode) here.
        try:
            await self._restore_mode_state()
        except Exception:  # noqa: BLE001 - never block setup on restore
            logging.getLogger(__name__).debug(
                "mode-state restore failed", exc_info=True
            )

    async def _async_persist_balance(self) -> None:
        """Save balance history + cap cooldown so reloads/updates keep it."""
        if self._balance_store is None:
            return
        try:
            await self._balance_store.async_save({
                "version": 1,
                "cap_last_ts": self._cap_last_ts,
                "balance": self.balance.to_state(),
                # the learned coast survives reloads — a wiped estimate
                # re-opens the overshoot window (v2)
                "coast_deg": self._coast_deg,
                # the route monitor's day-ring + auto-fix timers too — a
                # reload must not wipe what the room's day taught it
                "route": self._route.to_state(),
            })
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).debug(
                "balance save failed", exc_info=True
            )

    async def async_will_remove_from_hass(self) -> None:
        # Final flush: a 2-hour verdict in progress survives update/reload.
        await self._async_persist_balance()
        # Bind the valve sweep to the entity: a mid-sweep removal/reload
        # must not leave a fire-and-forget task writing a departed room's
        # valve for minutes afterwards (leak the latch sweep-owned valve).
        task = getattr(self, "_valve_exercise_task", None)
        if task is not None and not task.done():
            task.cancel()
        self._valve_exercise_task = None

    def _temp_current(self) -> float | None:
        """Room temperature with a staleness guard: an external sensor that
        stops updating must not silently pin demand at full while the room
        is comfortably warm (or vice versa past a cold room's need)."""
        cur = self._current_temp
        if cur is None:
            return None
        import time as _t

        last = getattr(self, "_last_temp_update", None)
        if (
            getattr(self, "_temp_from_trv", False) is False
            and last is not None
            and _t.time() - last > 90 * 60.0
        ):
            return None   # feed stale out; TRV fallback takes over
        return cur

    @property
    def native_current_temperature(self) -> float | None:
        return self._temp_current()

    @property
    def native_target_temperature(self) -> float:
        return self._target_temp

    @property
    def hvac_mode(self) -> HVACMode:
        return self._hvac_mode

    @property
    def hvac_action(self) -> HVACAction:
        if self._hvac_mode == HVACMode.OFF:
            return HVACAction.OFF
        if self._demand > 0.05 and self.coordinator.flow_setpoint is not None:
            return HVACAction.HEATING
        return HVACAction.IDLE

    @property
    def valve_state(self) -> str | None:
        """Display-honest valve state: "open", "closed", or None.

        The TRV number entity is an opening *limit*, not a live position
        (proven 2026-11-20: frozen for 24 h across a 15→23 °C house swing,
        and a 59 % reading beside a stone-cold radiator). Rendering it as a
        position told users their valves were stuck open. The only live
        signal is the drive state: a room calling for heat is opening its
        valve; a satisfied room has closed it. Valve-direct rooms are the
        exception — HCC writes their opening every tick, so the panel may
        additionally show that commanded percentage.
        """
        if self.heater_control == "manual" or not self._trv_entity:
            return None
        if self.hvac_action == HVACAction.HEATING:
            return "open"
        return "closed"

    @property
    def preset_mode(self) -> str:
        return self._preset

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        lead = self.lead_time_s(
            to_comfort=self._preset in ("away", "eco")
        )
        dead = self._dead_time_s()
        return {
            "demand_level": round(self._demand, 3),
            "heating_blocked_by": self.heating_blocked_by(),
            "pid_flow_contribution": round(self._pid_output, 2),
            "window_open": self._window_open,
            "floor": self.floor,
            "heater_control": self.heater_control,
            "slope_window_detect": self._slope_detector is not None,
            "slope_window_active": (
                self._slope_detector.open if self._slope_detector else False
            ),
            "trv": self._trv_entity,
            "trv_climates": self._trv_climates,
            "temp_sensor": self._temp_sensor,
            "temp_source": (
                "external"
                if self._temp_sensor
                else ("trv" if self._trv_entity else "none")
            ),
            "effective_setpoint": self.effective_setpoint(),
            "preheat": bool(self._preheat_active or self._schedule_preheat),
            "schedule_preheat": bool(self._schedule_preheat),
            "schedule": self.schedule,
            "preset_source": self._preset_source,
            # optional per-room sensors
            "solar_gain": self.solar.active,
            "co2_ppm": (
                round(self.co2.ppm) if self.co2.ppm is not None else None
            ),
            "needs_ventilation": self.co2.needs_ventilation,
            "valve_pct": self._valve_pct,
            "coast_deg": round(self._coast_deg, 2),
            "guidance": list(self._route_guidance),
            "valve_failover": bool(getattr(self, "_valve_failover", False)),
            "trv_drift": bool(getattr(self, "_trv_drift", False)),
            "trv_action": (getattr(self._trv_state(), "attributes", {})
                           or {}).get("hvac_action"),
            "balance": self.balance.report(),
            "radiator_kw": self.radiator_kw,
            "radiator_kw_est": self._radiator_kw_est,
            "dead_time_s": round(dead, 0) if dead is not None else None,
            "lead_time_s": round(lead, 0) if lead is not None else None,
            "warm_rate_cph": self._warm_rate_cph(),
            "humidity": self._humidity_pct,
            "humidity_source": (
                "external" if (self._humidity_sensor and self._humidity_pct is not None)
                else ("trv" if self._humidity_pct is not None else None)
            ),
        }

    def _align_preset_to_manual(self, v: float) -> None:
        """Manual target vs preset reconciliation (both directions).

        * A manual temperature that is DISTINCT from every preset's temp
          overrides the preset — the preset is dropped ("none") so the
          manual target becomes the effective setpoint.
        * A manual temperature that EQUALS a preset's temp (within a step)
          auto-selects that preset instead of hiding it.

        NOTE: this holds between windows. While a room's OWN program has
        a window active, `scheduled_target()` wins — the program's window
        temperature overrides the dial until the window ends (asserted by
        tests/test_zone_schedule.py; the "dial wins through warm windows"
        rule applies to the HOUSE-schedule presets, see
        apply_schedule_preset)."""
        temps = getattr(self.coordinator, "preset_temps", None)
        if not isinstance(temps, dict):
            temps = DEFAULT_PRESET_TEMPS
        matched = None
        for name in ("comfort", "eco", "away", "boost"):
            pt = temps.get(name)
            if pt is None:
                continue
            try:
                if abs(float(v) - float(pt)) <= 0.25:  # exact grid match
                    matched = name
                    break
            except (TypeError, ValueError):
                continue
        if matched is not None:
            if self._preset != matched:
                self._debug(
                    "trv", f"{self._zone_name()}: manual {v:.1f} °C == "
                    f"{matched} preset — {matched} selected"
                )
            self._preset = matched
        elif self._preset in ("comfort", "eco", "away", "boost"):
            self._debug(
                "trv", f"{self._zone_name()}: manual {v:.1f} °C overrides "
                f"{self._preset} preset → none"
            )
            self._preset = "none"
        self._preset_source = "user"  # sticky until the schedule window changes

    async def async_set_temperature(self, **kwargs: Any) -> None:
        if ATTR_TEMPERATURE in kwargs:
            try:
                v = float(kwargs[ATTR_TEMPERATURE])
            except (TypeError, ValueError):
                v = None
            if v is not None:
                self._target_temp = min(
                    self._attr_max_temp, max(self._attr_min_temp, v)
                )
                # Manual target must actually rule (the preset must not
                # swallow it) — with the auto-align carve-out for the
                # calibration session's own boosted write.
                calib = getattr(self.coordinator, "calibration", None)
                in_calib = calib is not None and bool(calib.active()) and (
                    calib.active_zone == self._zone_name()
                )
                if not in_calib:
                    prev_target = self._target_temp
                    self._align_preset_to_manual(self._target_temp)
                    if self._preset in ("comfort", "eco", "away", "boost"):
                        # A preset got auto-selected: restore the MANUAL
                        # target as the comfort setpoint (don't let the
                        # preset overwrite the user's value with its own
                        # temp — that erased preheat and setpoint integrity).
                        self._target_temp = prev_target
                    self._preset_source = "user"
                await self._push_setpoint_to_trv("manual set")
        self._safe_write_ha_state()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        self._hvac_mode = hvac_mode
        if hvac_mode == HVACMode.OFF:
            self._demand = 0.0
            self._pid_output = 0.0
            self.pid.reset()
            await self._push_hvac_to_trv(HVACMode.OFF)
            # Valve-direct rooms must PHYSICALLY close: the last commanded
            # opening latches on the number entity otherwise, and the room
            # keeps receiving hot water while other zones run.
            if self.valve_direct_active() or getattr(
                self, "_valve_failover", False
            ):
                try:
                    await self._valve_set_pct(0)
                    self._valve_last_write = 0.0
                    self._debug(
                        "valve",
                        f"{self._zone_name()}: valve closed (HVAC off)",
                    )
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("%s: valve close on OFF failed",
                                  self._zone_name(), exc_info=True)
        else:
            await self._push_hvac_to_trv(HVACMode.HEAT, "user heat mode")
            await self._push_setpoint_to_trv("user heat mode")
        self._safe_write_ha_state()

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        if preset_mode not in ZONE_PRESETS:
            return
        self._preset = preset_mode
        self._preset_source = "user"  # sticky until schedule window changes
        self._preheat_active = False
        # User-selected profile drives the dial: the profile's absolute
        # temperature becomes the room's setpoint, and the +/- buttons
        # fine-tune from there (a nudge off the preset grid drops the
        # profile to none via _align_preset_to_manual). Schedule- and
        # occupancy-applied presets deliberately do NOT move the dial —
        # the setback model keeps the user's base setpoint.
        temps = getattr(self.coordinator, "preset_temps", None)
        if not isinstance(temps, dict):
            temps = DEFAULT_PRESET_TEMPS
        if preset_mode in ("away", "eco", "comfort", "boost"):
            try:
                pt = float(temps[preset_mode])
                self._target_temp = min(
                    self._attr_max_temp, max(self._attr_min_temp, pt)
                )
            except (KeyError, TypeError, ValueError):
                pass
        await self._push_setpoint_to_trv(f"preset {preset_mode}")
        self._safe_write_ha_state()

    async def async_boost_start(self, minutes: int) -> None:
        """Timed boost: apply the boost preset for `minutes`, then revert
        to whatever the room ran before — a backend timer, so closing the
        browser or losing the panel does not leave the room in boost."""
        try:
            minutes = max(0, min(720, int(minutes)))
        except (TypeError, ValueError):
            return
        if minutes <= 0:
            # stop: cancel the timer and revert right now
            await self._boost_revert()
            return
        import time as _time

        if self._boost_cancel:
            self._boost_cancel()
            self._boost_cancel = None
        # remember the room's prior state ALWAYS (not just user-sourced
        # rooms): without a schedule entity to re-apply, the revert would
        # otherwise leave the room pinned at the boost temperature
        # (2026-12 audit: boost stop left a 16° room at 23°)
        # BUT a re-boost while already boosting must keep the ORIGINAL
        # snapshot — snapshotting the boost itself would revert into the
        # boost forever (2026-12 second audit Z3)
        if self._boost_until_ts is None:
            self._boost_prev = (self._preset, self._target_temp)
            self._was_user_sourced = self._preset_source == "user"
        await self.async_set_preset_mode(PRESET_BOOST)
        # async_set_preset_mode marks the source "user" — a boost IS a user
        # action; the revert below re-stamps it so the schedule can win after
        self._boost_until_ts = _time.time() + minutes * 60
        from homeassistant.helpers.event import async_call_later as _acl
        self._boost_cancel = _acl(self.hass, minutes * 60, self._boost_revert)
        # persist NOW (not only on revert): a restart mid-boost must find
        # the expiry + snapshot in the store, or RestoreEntity pins the
        # room in boost forever (second audit Z2)
        await self._persist_mode_state()

    async def _boost_revert(self, _now=None) -> None:
        self._boost_cancel = None
        self._boost_until_ts = None
        prev = self._boost_prev
        self._boost_prev = None
        was_user = getattr(self, "_was_user_sourced", False)
        self._was_user_sourced = False
        await self._persist_mode_state()
        if prev is not None:
            preset, temp = prev
            self._preset = preset
            self._preset_source = "user" if was_user else "schedule"
            try:
                self._target_temp = min(
                    self._attr_max_temp, max(self._attr_min_temp, float(temp))
                )
            except (TypeError, ValueError):
                pass
            await self._push_setpoint_to_trv("boost revert")
            self._safe_write_ha_state()
        else:
            # no snapshot (boost started by an older build) — hand the room
            # back to schedule/occupancy and let them re-apply
            self._preset = "none"
            self._preset_source = "schedule"
            await self._push_setpoint_to_trv("boost revert to schedule")
            self._safe_write_ha_state()

    async def _persist_mode_state(self) -> None:
        """Persist holiday/boost state so a reload or restart restores it
        (and its expiry) instead of pinning rooms mid-mode forever."""
        if self._mode_store is None:
            return
        payload: dict[str, Any] = {"version": 1}
        if self.holiday_until_ts is not None:
            payload["holiday"] = {
                "until_ts": self.holiday_until_ts,
                "prev": list(self._holiday_prev) if self._holiday_prev else None,
                "was_user": self._was_user_sourced,
            }
        if self._boost_until_ts is not None:
            payload["boost"] = {
                "until_ts": self._boost_until_ts,
                "prev": list(self._boost_prev) if self._boost_prev else None,
                "was_user": self._was_user_sourced,
            }
        try:
            await self._mode_store.async_save(payload)
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).debug(
                "mode-state save failed", exc_info=True
            )

    async def _restore_mode_state(self) -> None:
        """Re-arm holiday/boost after a reload or restart: the backend
        timers died with the old entity, and a room restored into a
        preset with no expiry stays pinned in it forever."""
        if self._mode_store is None:
            self._mode_store = Store(
                self.hass, 1, f"{self._attr_unique_id}_mode"
            )
        try:
            data = await self._mode_store.async_load()
        except Exception:  # noqa: BLE001 - storage never blocks setup
            data = None
        if not isinstance(data, dict):
            return
        import time as _time

        now = _time.time()
        hol = data.get("holiday")
        if isinstance(hol, dict) and hol.get("until_ts") is not None:
            try:
                until = float(hol["until_ts"])
            except (TypeError, ValueError):
                until = 0.0
            prev = hol.get("prev")
            if isinstance(prev, (list, tuple)) and len(prev) == 2:
                self._holiday_prev = (str(prev[0]), prev[1])
            self._was_user_sourced = bool(hol.get("was_user"))
            if until > now:
                self.holiday_until_ts = until
                self._preset = PRESET_AWAY
                self._preset_source = "holiday"
                temps = getattr(self.coordinator, "preset_temps", None)
                if isinstance(temps, dict):
                    try:
                        pt = float(temps["away"])
                        self._target_temp = min(
                            self._attr_max_temp, max(self._attr_min_temp, pt)
                        )
                    except (KeyError, TypeError, ValueError):
                        pass
                if self.hass is not None:
                    from homeassistant.helpers.event import (
                        async_call_later as _acl,
                    )

                    self._holiday_cancel = _acl(
                        self.hass, until - now, self._holiday_self_revert
                    )
            else:
                # expired while away: end it now (restores the snapshot).
                # The end path guards on source/until_ts — stage the honest
                # state first or the guard returns and the room stays
                # pinned at the away temperature with the snapshot leaked
                # (second audit Z1)
                self._holiday_prev = (
                    tuple(prev) if isinstance(prev, (list, tuple)) else None
                )
                self._preset_source = "holiday"
                self.holiday_until_ts = until
                await self.async_holiday_end()
        bst = data.get("boost")
        if isinstance(bst, dict) and bst.get("until_ts") is not None:
            try:
                until = float(bst["until_ts"])
            except (TypeError, ValueError):
                until = 0.0
            prev = bst.get("prev")
            self._was_user_sourced = bool(bst.get("was_user"))
            if until > now:
                self._boost_until_ts = until
                if isinstance(prev, (list, tuple)) and len(prev) == 2:
                    self._boost_prev = (str(prev[0]), prev[1])
                if self.hass is not None:
                    from homeassistant.helpers.event import (
                        async_call_later as _acl,
                    )

                    self._boost_cancel = _acl(
                        self.hass, until - now, self._boost_revert
                    )
            else:
                self._boost_until_ts = None
                await self._boost_revert()
        # the stickiness flag belongs to the ARMED mode's timer callbacks —
        # clearing it unconditionally here degrades a user dial restored
        # after a reload to schedule-sourced (second audit Z4)
        if self._boost_cancel is None and self._holiday_cancel is None:
            self._was_user_sourced = False

    async def async_holiday_start(self, until_ts: float) -> None:
        """House-wide away hold: the room sits on the away preset with a
        'holiday' source until the mode ends — schedule and occupancy both
        wait. Ended by the system-level revert timer (set_holiday)."""
        import time as _time

        if self.heater_control == "manual":
            return
        # Snapshot ALWAYS, not just for user-sourced rooms: rooms handed
        # back to schedule/occupancy with no schedule entity to re-apply
        # would otherwise be stuck at the away temperature forever
        # (2026-12 audit: holiday end left 20.7° rooms at 16.0°).
        # An EXTENSION (holiday while already on holiday) must keep the
        # ORIGINAL snapshot — snapshotting the away mode itself would
        # revert into the mode forever (second audit Z3).
        if self._preset_source != "holiday":
            self._holiday_prev = (self._preset, self._target_temp)
            self._was_user_sourced = self._preset_source == "user"
        self._preset = PRESET_AWAY
        self._preset_source = "holiday"
        self._preheat_active = False
        temps = getattr(self.coordinator, "preset_temps", None)
        if not isinstance(temps, dict):
            temps = DEFAULT_PRESET_TEMPS
        try:
            pt = float(temps["away"])
            self._target_temp = min(self._attr_max_temp, max(self._attr_min_temp, pt))
        except (KeyError, TypeError, ValueError):
            pass
        self.holiday_until_ts = until_ts
        await self._persist_mode_state()
        await self._push_setpoint_to_trv("holiday away")
        self._safe_write_ha_state()

    async def async_holiday_end(self) -> None:
        """Holiday over: restore the pre-holiday preset AND temperature.

        Rooms never on holiday no-op here — the house-wide end path (and a
        stale crossfire timer) must not stomp a sticky user dial on a room
        that was never away. The snapshot is restored regardless of source:
        without a schedule entity to re-apply, "hand back to schedule"
        otherwise means "stay at the away temperature forever"."""
        import time as _time

        if self._preset_source != "holiday" and self.holiday_until_ts is None:
            return
        self.holiday_until_ts = None
        prev = getattr(self, "_holiday_prev", None)
        self._holiday_prev = None
        if prev is not None:
            preset, temp = prev
            self._preset = preset
            # keep the user's stickiness when the dial was sticky before
            # the holiday; otherwise schedule/occupancy may re-apply over
            # it, and the restored temperature holds until then
            self._preset_source = "user" if self._was_user_sourced else "schedule"
            try:
                self._target_temp = min(
                    self._attr_max_temp, max(self._attr_min_temp, float(temp))
                )
            except (TypeError, ValueError):
                pass
        else:
            self._preset = "none"
            self._preset_source = "schedule"
        self._was_user_sourced = False
        await self._persist_mode_state()
        await self._push_setpoint_to_trv("holiday ended")
        self._safe_write_ha_state()

    async def _holiday_self_revert(self, _now=None) -> None:
        """Zone-owned holiday expiry, armed on restore after a reload —
        the system-level revert timer cannot survive one. Idempotent with
        the system revert: async_holiday_end no-ops when already ended."""
        await self.async_holiday_end()
        sched = getattr(self.coordinator, "schedule", None)
        if sched is not None:
            try:
                sched.apply(force=True)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("best-effort step failed", exc_info=True)
                pass
        occ = getattr(self.coordinator, "occupancy", None)
        if occ is not None:
            try:
                occ.apply(force=True)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("best-effort step failed", exc_info=True)
                pass

    def apply_schedule_preset(self, preset_mode: str) -> bool:
        """Apply a timetable preset (sync). Returns True if the room changed."""
        if preset_mode not in ZONE_PRESETS:
            return False
        if self.heater_control == "manual":
            return False
        # A holiday holds the room: schedule AND occupancy wait until it ends.
        if getattr(self, "_preset_source", "") == "holiday":
            return False
        # occupancy's sticky source counts as schedule-applied too —
        # otherwise occupancy-owned rooms re-push at every control tick
        # (per-tick battery-waking TRV writes).
        if self._preset == preset_mode and self._preset_source in (
            "schedule", "occupancy"
        ):
            return False
        # A manual dial holds through WARM windows: the user set 21 — a
        # comfort window at 23 must not overwrite it (the 21→23 report).
        # Setback windows (away/eco) still engage: nights are expected to
        # fall back, and the learned catch-up can never exceed the dial.
        if (self._preset_source == "user"
                and preset_mode in ("comfort", "boost")):
            return False
        self._preset = preset_mode
        self._preset_source = "schedule"
        if preset_mode not in ("away", "eco"):
            self._preheat_active = False
        # Best-effort TRV push without awaiting (called from state listener).
        if self.hass is not None:
            try:
                self.hass.async_create_task(
                    self._push_setpoint_to_trv(f"schedule → {preset_mode}")
                )
            except Exception:  # noqa: BLE001
                _LOGGER.debug("best-effort step failed", exc_info=True)
                pass
            try:
                self._safe_write_ha_state()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("best-effort step failed", exc_info=True)
                pass
        return True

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

    def _zone_name(self) -> str:
        return (
            getattr(self, "_attr_name", None)
            or getattr(self, "name", None)
            or "Room"
        )

    def _dead_time_s(self) -> float | None:
        estimator = getattr(self.coordinator, "deadtime", None)
        if estimator is None:
            return None
        return estimator.seconds_for(self._zone_name())

    def _warm_rate_cph(self) -> float | None:
        learner = getattr(self.coordinator, "setbacks", None)
        if learner is None:
            return None
        return learner.warm_rate_for(self._zone_name())

    def comfort_setpoint(self) -> float:
        """User target without setback offset (what we must hit after away/eco)."""
        return self._target_temp

    def lead_time_s(self, *, to_comfort: bool = False) -> float | None:
        """Estimated seconds of CH needed to close the current deficit.

        to_comfort=True measures against the bare target (ignores setback
        offset) — used by optimal-start while still on away/eco.
        """
        from .preheat import lead_seconds

        if self._current_temp is None:
            return None
        target = self.comfort_setpoint() if to_comfort else self.effective_setpoint()
        deficit = target - self._current_temp
        if deficit <= 0:
            return 0.0
        return lead_seconds(
            dead_s=self._dead_time_s(),
            warm_cph=self._warm_rate_cph(),
            deficit_c=deficit,
        )

    def scheduled_target(self, now: datetime.datetime | None = None) -> float | None:
        """Target from this room's own time program, when one applies now.

        None = no program, or no window active at `now` (the room then
        heats at its plain setpoint). Midnight-wrapping windows count for
        their start day.
        """
        if not self.schedule:
            return None
        minutes, weekday = _now_minutes(now or self._schedule_now())
        for seg in self.schedule:
            if _in_window(seg, minutes, weekday):
                try:
                    return float(seg["temp"])
                except (KeyError, TypeError, ValueError):
                    continue
        return None

    def _schedule_now(self) -> datetime.datetime:
        return (self._schedule_clock or datetime.datetime.now)()

    def _next_schedule_rise(
        self, now: datetime.datetime | None = None,
    ) -> tuple[datetime.datetime, float] | None:
        """Next program window that raises the temperature above whatever
        applies now — the optimal-start opportunity. Returns (start, temp).
        """
        if not self.schedule:
            return None
        current = self.scheduled_target(now)
        base = current if current is not None else self._target_temp
        dt = now or self._schedule_now()
        for _ in range(8):  # examine today + the next week, then give up
            minutes, weekday = _now_minutes(dt)
            day_start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
            best: tuple[datetime.datetime, float] | None = None
            for seg in self.schedule:
                days = seg.get("days") or []
                start = _parse_hhmm(seg.get("start"))
                if start is None or weekday not in days:
                    continue
                # Only windows that START later today (or wrap from
                # yesterday are handled by the day they belong to).
                if start <= minutes:
                    continue
                try:
                    temp = float(seg["temp"])
                except (KeyError, TypeError, ValueError):
                    continue
                if temp <= base:
                    continue
                cand = (day_start + datetime.timedelta(minutes=start), temp)
                if best is None or cand[0] < best[0]:
                    best = cand
            if best is not None:
                return best
            dt = day_start + datetime.timedelta(days=1)
        return None

    def effective_setpoint(self) -> float:
        """Active preset = ABSOLUTE target temperature (user-editable).

        No preset ("none") → the room heats at its own target. Away/eco:
        the preset temperature is the DEEPEST the room may drop, while the
        per-room learned offset raises the target for slow rooms (a leaky
        hall that recovers slowly gets a shallower setback so it can catch
        up in time — it never drops below the preset). The solar
        trim applies in every state.
        """
        solar = getattr(self, "solar", None)
        solar_off = solar.offset_contribution if solar is not None else 0.0
        temps = getattr(self.coordinator, "preset_temps", None)
        if not isinstance(temps, dict):
            temps = DEFAULT_PRESET_TEMPS

        if self._preset in ("away", "eco"):
            preset_t = float(temps.get(self._preset, self._target_temp))
            target = preset_t
            learner = getattr(self.coordinator, "setbacks", None)
            if learner is not None:
                fallback = preset_t - self.comfort_setpoint()
                learned = learner.offset_for(
                    self._zone_name(),
                    fallback=fallback,
                    dead_time_s=self._dead_time_s(),
                    outdoor=getattr(self.coordinator, "outdoor_temp", lambda: None)(),
                    flow_sp=getattr(self.coordinator, "flow_setpoint", None),
                )
                # The user's dial wins: the learned catch-up may lift a
                # setback back toward comfort, but never ABOVE what the
                # user actually asked for (a slow Master bedroom set to
                # 21 must not warm to 23 overnight).
                target = min(
                    self._target_temp,
                    max(preset_t, self.comfort_setpoint() + learned),
                )
            # Optimal-start catch-up: drive to the comfort target instead.
            if self._preheat_active:
                return self.comfort_setpoint()
            return target + solar_off

        if self._preset in ("comfort", "boost") and self._preset in temps:
            if self._preset == "boost":
                return float(temps[self._preset]) + solar_off
            # comfort = "normal" — an explicit program window wins over the
            # parked profile, exactly as it wins over the plain target.
            sched = self.scheduled_target()
            if sched is not None:
                return sched + solar_off
            return float(temps[self._preset]) + solar_off

        # "none" — the room's own target, unless its program says otherwise.
        now = self._schedule_now()
        sched = self.scheduled_target(now)
        if sched is not None:
            return sched + solar_off
        # Optimal start for a program rise: inside the lead window before
        # the next rise, drive to the rise temperature already so the room
        # is warm on time instead of catching up (same math as the setback
        # pre-heat: dead time + deficit / warm rate).
        rise = self._next_schedule_rise(now)
        if rise is not None and self._current_temp is not None:
            rise_at, rise_t = rise
            lead = (rise_at - now).total_seconds()
            need = lead_seconds(
                dead_s=self._dead_time_s(),
                warm_cph=self._warm_rate_cph(),
                deficit_c=rise_t - self._current_temp,
            ) if rise_t > self._current_temp else 0.0
            if 0 <= lead <= max(need, 0.0):
                self._schedule_preheat = True
                return rise_t + solar_off
        self._schedule_preheat = False
        return self._target_temp + solar_off

    def _update_preheat(self) -> None:
        """Arm/disarm reactive pre-heat from dead-time + warm-rate model."""
        from .preheat import should_preheat

        if (
            self._hvac_mode != HVACMode.HEAT
            or self._window_open
            or self.heater_control == "manual"
            or self._preset not in ("away", "eco")
            or self._current_temp is None
        ):
            if self._preheat_active:
                self._preheat_active = False
            return
        deficit = self.comfort_setpoint() - self._current_temp
        want = should_preheat(
            in_setback=True,
            comfort_deficit_c=deficit,
            dead_s=self._dead_time_s(),
            warm_cph=self._warm_rate_cph(),
            already_preheating=self._preheat_active,
        )
        if want != self._preheat_active:
            self._preheat_active = want
            # Push the raised (arm) or restored (disarm) effective setpoint to
            # the TRV. Without this the boiler fires on the pre-heat demand
            # while the radiator valve stays shut at the setback temperature —
            # gas burnt, room not warmed.
            if self.hass is not None and self._trv_entity:
                try:
                    self.hass.async_create_task(self._push_setpoint_to_trv())
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("best-effort step failed", exc_info=True)
                    pass
            if want:
                _LOGGER.info(
                    "%s: pre-heat on (deficit %.1f °C, lead ~%.0f min)",
                    self._attr_name,
                    deficit,
                    (self.lead_time_s(to_comfort=True) or 0.0) / 60.0,
                )
            else:
                _LOGGER.info("%s: pre-heat off", self._attr_name)

    def wants_heat(self) -> bool:
        if self._hvac_mode != HVACMode.HEAT or self._window_open:
            return False
        # Manual rooms never drive boiler demand — HCC observes only.
        if self.heater_control == "manual":
            return False
        self._update_preheat()
        # Prefer measured room error; fall back to TRV reporting heating.
        cur = self._temp_current()
        if cur is not None:
            return (self.effective_setpoint() - cur) > 0.1
        # A floor room with no temperature reading still needs heat —
        # the loop is its only control mechanism.
        if self.heater_control == HEAT_CONTROL_FLOOR:
            return True
        return self._trv_requests_heat()

    def demand_level(self) -> float:
        if not self.wants_heat():
            self._demand = 0.0
            return 0.0
        if self._current_temp is None:
            self._demand = 0.5 if self._trv_requests_heat() else 0.0
            return self._demand
        error = self.effective_setpoint() - self._current_temp
        self._demand = max(0.0, min(1.0, error / 3.0))
        return self._demand

    def pid_flow_contribution(self) -> float:
        if not self.wants_heat() or self._current_temp is None:
            if not self.wants_heat():
                self.pid.reset()
            self._pid_output = 0.0
            return 0.0
        error = self.effective_setpoint() - self._current_temp
        self._pid_output = self.pid.update(error)
        return self._pid_output

    def paused(self) -> bool:
        return self._window_open

    def heating_blocked_by(self) -> str | None:
        """Why this room is not calling for heat, as a stable token.

        None when heating is possible. Tokens describe behaviour only and
        mirror exactly what wants_heat() checks, in the same order:

        * ``off`` — the room is switched off;
        * ``window`` — a window/door contact or the slope detector has
          the room paused;
        * ``manual`` — observe-only room, never drives boiler demand;
        * ``no_temperature`` — smart room with no usable temperature
          reading whose TRV also reports no heating: the loop cannot
          tell whether the room needs heat.

        Floor rooms are exempt from the last case — the loop is their
        only control mechanism, so they always call when below target.
        """
        if self._hvac_mode != HVACMode.HEAT:
            return "off"
        if self._window_open:
            return "window"
        if self.heater_control == "manual":
            return "manual"
        if self.heater_control == HEAT_CONTROL_FLOOR:
            return None
        if self._temp_current() is None and not self._trv_requests_heat():
            return "no_temperature"
        return None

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

    def _coast_tick(self) -> None:
        """Coast compensation: learn the post-close overshoot and apply
        the early-stop push on a rising approach (v2 plan — the Master
        Bedroom case: dial 20, room 23, valve closed, 15 h above target).

        Gated: smart rooms with a TRV setpoint push only — manual and
        valve-direct rooms have no TRV setpoint to early-stop."""
        if (self.heater_control == "manual"
                or self.heater_control == HEAT_CONTROL_VALVE
                or not self._trv_entity):
            return
        cur = self._current_temp
        if cur is None:
            return
        import time as _t
        now = _t.time()

        # the rising ring: (ts, temp) over the last 2 h
        ring = self._coast_rise_ring
        ring.append((now, cur))
        while ring and now - ring[0][0] > 7200:
            ring.pop(0)
        rise_cph = 0.0
        for (t0, v0) in reversed(ring):
            if now - t0 >= 600:
                if now > t0:
                    rise_cph = (cur - v0) / ((now - t0) / 3600.0)
                break

        # learn: feed the tracker with the TRV's own heating state
        if self._coast_tracker is not None:
            trv_st = self._trv_state()
            trv_action = str((trv_st.attributes or {}).get("hvac_action", "")
                             if trv_st else "")
            ev = self._coast_tracker.feed(
                now, cur, trv_action in ("heat", "heating"))
            if ev == "coast":
                self._async_persist_coast()
                self._safe_write_ha_state()

        target = self.effective_setpoint()
        if target is None:
            return

        # HeatAngel gate: the early-stop is a room-side AI write. Without
        # the adjust-rooms capability it must not fire — and if it was
        # already out when the user switched the AI off, the dial's real
        # target is restored at once.
        if not self._ai_room_actions_ok():
            if self._coast_pushed_sp is not None:
                self._coast_pushed_sp = None
                self._coast_rise_stopped_at = None
                self.hass.async_create_task(
                    self._push_setpoint_to_trv("HeatAngel disabled"))
            return
        if self._coast_pushed_sp is None:
            # the approach: rising toward the target, inside the window
            pushed = early_stop_push(
                target, cur, rise_cph, self._coast_deg,
                min_temp=self._attr_min_temp or 5.0)
            if pushed is not None and abs(
                    pushed - (target if target else pushed)) > 0.05:
                self._coast_pushed_sp = pushed
                self.hass.async_create_task(
                    self._push_coast_sp_to_trv(pushed, "coast early-stop"))
                self._coast_rise_stopped_at = None
        else:
            # the early-stop is out: restore the real target when the
            # coast is delivering (the room reached the doorstep) or the
            # room stopped rising for 10 min (the coast never came)
            since_stop = None
            if self._coast_rise_stopped_at is None and rise_cph < 0.05:
                self._coast_rise_stopped_at = now
            if self._coast_rise_stopped_at is not None:
                since_stop = now - self._coast_rise_stopped_at
            if restore_push(cur, target, rise_cph, since_stop,
                            self._coast_pushed_sp):
                self._coast_pushed_sp = None
                self._coast_rise_stopped_at = None
                self.hass.async_create_task(
                    self._push_setpoint_to_trv("coast restored"))
            elif rise_cph >= 0.05:
                self._coast_rise_stopped_at = None

    # ------------------------------------------------------------ route monitor
    def _trv_closing_entity(self) -> str | None:
        """The TRV's closing-degree number entity (TRVZB exposes the
        opening/closing pair on one device). Driving BOTH as a pair —
        opening = p, closing = 100−p — turns the valve into a pure
        position actuator: the TRV's internal on/off loop drops out and
        HCC owns the position exactly."""
        if getattr(self, "_closing_checked", False):
            return self._closing_entity
        self._closing_entity = None
        try:
            if not self._trv_entity or self.hass is None:
                return None
            from homeassistant.helpers import entity_registry as _er

            ent_reg = _er.async_get(self.hass)
            entry = ent_reg.async_get(self._trv_entity)
            if entry is None or not entry.device_id:
                return None
            for other in ent_reg.entities.values():
                if (other.device_id == entry.device_id
                        and other.entity_id.startswith("number.")
                        and "valve_closing_degree" in other.entity_id):
                    self._closing_entity = other.entity_id
                    break
        except Exception:  # noqa: BLE001
            _LOGGER.debug("closing entity discovery failed", exc_info=True)
        if self._closing_entity:
            # latch POSITIVE results only: a None during early boot (the
            # entity registry fills in after the entities) must retry, or
            # the zone silently degrades to the legacy actuator path for
            # its whole lifetime (the b16 boot-race incident)
            self._closing_checked = True
        return self._closing_entity

    async def _valve_kick_close(self, target: float, last: float) -> None:
        """The BT-proven workaround for a fine TRVZB closing step: the
        motor loses its step count closing in small increments — command
        a brief MORE-OPEN kick, then the target. The motor re-engages
        and the position lands true."""
        try:
            await self._valve_set_pct(min(100.0, last + VALVE_KICK_OPEN_PCT))
            import asyncio as _a
            await _a.sleep(VALVE_KICK_DWELL_S)
            await self._valve_set_pct(target)
        finally:
            import time as _t
            self._valve_last_write = _t.monotonic()

    async def _valve_set_pct(self, opening: float) -> None:
        """THE valve write for every valve-direct path.

        TRVZB (a closing-degree entity exists → per the OFFICIAL Sonoff
        doc the two degrees are the valve's travel ENDPOINTS, never a
        live position): HCC never writes the degrees. The travel guard
        maintains the factory 100/100 (opens fully, SHUTS fully) and the
        valve is driven through the TRV's own loop via the setpoint —
        _trv_setpoint_drive. Writing the degrees as a position pair
        (opening=p, closing=100−p) pins the valve inside contradictory
        endpoints: commanding 'closed' pins it open, commanding 'open'
        lets the TRV's own thermostat shut it — the live inversion the
        owner watched for days.

        A plain position actuator (no closing degree): the position is
        written to the position entity directly."""
        val = self._valve_write_pct(opening)
        if self._trv_closing_entity():
            await self._trv_setpoint_drive(val)
            return
        await self.hass.services.async_call(
            "number", "set_value",
            {"entity_id": self._trv_position_entity, "value": val},
            blocking=False,
        )

    async def _trv_setpoint_drive(self, val: float) -> None:
        """TRVZB valve drive through the TRV's own loop: the commanded
        position maps to a setpoint OFFSET from the TRV's local
        temperature — the value its loop actually compares — so a warm
        radiator-side sensor cannot invert the drive.
          val 0   → setpoint below its sensor → the loop SHUTS the valve
          val 100 → setpoint above it → the loop OPENS it wide
        The degree entities are travel endpoints (kept at the factory
        100/100 by the travel guard) and are never written here. Real
        setpoint changes land in the HeatAngel log."""
        st = self._trv_state()
        attrs = (st.get("attributes") if isinstance(st, dict) else None) or {}

        def _f(x, dflt):
            try:
                return float(x) if x is not None else dflt
            except (TypeError, ValueError):
                return dflt

        local = _f(attrs.get("current_temperature"), None)
        sp_now = _f(attrs.get("temperature"), None)
        mn = _f(attrs.get("min_temp"), 4.0)
        mx = _f(attrs.get("max_temp"), 35.0)
        val = max(0.0, min(100.0, float(val)))

        # ── THE EXTERNAL-SENSOR DRIVE ────────────────────────────────
        # The TRVZB can control against the ROOM temperature instead of
        # its radiator-side local sensor: select "remote_temperature"
        # and feed the room's value into external_temperature_input
        # every cycle. With the room as the loop's feedback, the
        # setpoint is the room's own target — the local sensor (warm
        # from the radiator body) can no longer shut the valve while
        # the room is still short of dial (the 2h-watch oscillation:
        # local 25.6 > sp 23.5 → idle → the room stalled at 20.5).
        room_temp = self._current_temp
        remote_ok = False
        sel_ent = self._trv_ext_select_entity()
        in_ent = self._trv_ext_input_entity()
        if sel_ent and in_ent:
            sel = self.hass.states.get(sel_ent)
            mode = getattr(sel, "state", None)
            if mode is not None and mode != "remote_temperature":
                if mode not in ("remote_temperature", "remote_source_offline"):
                    pass  # an unknown mode — still force the switch below
                self.hass.async_create_task(
                    self.hass.services.async_call(
                        "select", "select_option",
                        {"entity_id": sel_ent,
                         "option": "remote_temperature"},
                        blocking=False,
                    )
                )
                mode = "remote_temperature"
                _ha0 = getattr(getattr(self, "coordinator", None),
                               "ha_log_add", None)
                if _ha0 and not getattr(self, "_trv_ext_mode_logged", False):
                    _ha0(self._zone_name(),
                         "TRV switched to external-sensor control — "
                         "its loop now follows the room temperature "
                         "HCC feeds it (not the radiator-side sensor)")
                    self._trv_ext_mode_logged = True
            if mode == "remote_temperature":
                remote_ok = True
                fed = getattr(self, "_trv_ext_fed_val", None)
                fed_ts = getattr(self, "_trv_ext_fed_ts", 0.0)
                import time as _tt
                # two reasons to feed: the room moved ≥ 0.1 °C (≥ 60 s
                # apart), OR a hard heartbeat every 10 min — the TRVZB
                # declares the external sensor OFFLINE when the feed
                # goes quiet, even if the room barely changed (the
                # Master Bedroom fell back at the 6 h watch review)
                if (room_temp is not None and isinstance(room_temp, (int, float))
                        and (
                            ((fed is None or abs(float(fed) - float(room_temp)) >= 0.1)
                             and (_tt.time() - fed_ts) >= 60.0)
                            or (_tt.time() - fed_ts) >= 600.0
                        )):
                    self.hass.async_create_task(
                        self.hass.services.async_call(
                            "number", "set_value",
                            {"entity_id": in_ent,
                             "value": round(float(room_temp), 1)},
                            blocking=False,
                        )
                    )
                    self._trv_ext_fed_val = float(room_temp)
                    self._trv_ext_fed_ts = _tt.time()
                self._trv_drive_ext_mode = "remote"
            else:
                self._trv_drive_ext_mode = f"unavailable({mode})"

        if remote_ok:
            # the room is the feedback: the setpoint is the room's own
            # target (schedule/coast-aware) — shut-pull when the demand
            # is zero, a light positive pull at full demand.
            base = self.effective_setpoint() or 21.0
            offset = TRV_DRIVE_MIN_OFFSET if val <= 0.0 else (
                (val / 100.0) * TRV_EXT_PULL_MAX)
            sp = max(mn, min(mx, base + offset))
        else:
            # no external control available — the legacy local-sensor
            # offsets keep the valve moving in the right direction
            if local is None:
                local = self.effective_setpoint() or 21.0
            offset = TRV_DRIVE_MIN_OFFSET + (val / 100.0) * (
                TRV_DRIVE_MAX_OFFSET - TRV_DRIVE_MIN_OFFSET)
            sp = max(mn, min(mx, local + offset))
        sp = round(sp * 2.0) / 2.0
        self._trv_drive_ext_mode = getattr(self, "_trv_drive_ext_mode",
                                           "unavailable(no entities)")
        # the commanded position lives here now — the panel, the balance
        # monitor and the tick hysteresis all read these (the degree
        # entities are endpoints, not positions)
        self._valve_last_cmd_pct = val
        self._valve_pct = val
        # the landing check: what the TRV holds vs what was commanded
        mismatch = (sp_now is not None and abs(sp - sp_now) >= 1.0)
        cnt = getattr(self, "_trv_sp_mismatch_cnt", 0)
        cnt = cnt + 1 if mismatch else 0
        self._trv_sp_mismatch_cnt = cnt
        if cnt >= 3:
            self._trv_sp_mismatch_cnt = 0   # one report per episode
            _ml = getattr(getattr(self, "coordinator", None),
                          "ha_log_add", None)
            if _ml:
                _ml(self._zone_name(),
                    f"the TRV is not accepting setpoint writes — it holds "
                    f"{sp_now:.1f} °C while the drive commands {sp:.1f} °C "
                    "(3 checks in a row). Wake the device (a button press) "
                    "or check the Zigbee bridge — the room cannot be "
                    "commanded until it responds")
        first = getattr(self, "_trv_drive_prev_off", None) is None
        if sp_now is not None and abs(sp - sp_now) < 0.5:
            # already there — never disturb the TRV for nothing, but the
            # BASELINE decision still gets logged once (the owner's
            # HeatAngel console must show the drive is alive)
            self._trv_drive_prev_off = offset
            self._trv_drive_sp = sp
            if first:
                _hb = getattr(getattr(self, "coordinator", None),
                              "ha_log_add", None)
                if _hb:
                    _hb(self._zone_name(),
                        f"valve drive active — holding {val:.0f}% "
                        f"(TRV setpoint {sp:.1f} °C)")
            return
        await self.hass.services.async_call(
            "climate", "set_temperature",
            {"entity_id": self._trv_entity, "temperature": sp},
            blocking=False,
        )
        self._trv_drive_last_write_ts = time.time()
        self._trv_drive_sp = sp
        prev_off = getattr(self, "_trv_drive_prev_off", None)
        crossed = prev_off is None or (prev_off <= 0) != (offset <= 0)
        self._trv_drive_prev_off = offset
        if crossed or abs(sp - (sp_now if sp_now is not None else sp)) >= 2.0:
            _ha = getattr(getattr(self, "coordinator", None),
                          "ha_log_add", None)
            if _ha:
                _ha(self._zone_name(),
                    f"valve {val:.0f}% → TRV setpoint {sp:.1f} °C — its "
                    f"own loop {'opens' if offset > 0 else 'shuts'} the valve")
        self._debug("valve-drive",
                    f"{self._zone_name()}: drive {val:.0f}% → TRV sp {sp:.1f}")

    def _trv_opening_entity(self) -> str | None:
        """The TRV's valve opening-degree LIMIT number entity (TRVZB
        exposes one on the device). This is the room's own throttle —
        the 53 % that starved the Master Bedroom."""
        if getattr(self, "_opening_checked", False):
            return self._opening_entity
        self._opening_entity = None
        try:
            if not self._trv_entity or self.hass is None:
                return None
            from homeassistant.helpers import entity_registry as _er

            ent_reg = _er.async_get(self.hass)
            entry = ent_reg.async_get(self._trv_entity)
            if entry is None or not entry.device_id:
                return None
            for other in ent_reg.entities.values():
                if (other.device_id == entry.device_id
                        and other.entity_id.startswith("number.")
                        and "valve_opening_degree" in other.entity_id):
                    self._opening_entity = other.entity_id
                    break
        except Exception:  # noqa: BLE001
            _LOGGER.debug("opening entity discovery failed", exc_info=True)
        if self._opening_entity:
            # latch positives only — see _trv_closing_entity (boot race)
            self._opening_checked = True
        return self._opening_entity

    def _trv_opening_limit(self) -> float | None:
        """Current opening-degree limit 0-100, or None when unbound."""
        ent = self._trv_opening_entity()
        if not ent or self.hass is None:
            return None
        st = self.hass.states.get(ent)
        if st is None:
            return None
        try:
            v = float(st.state)
        except (TypeError, ValueError):
            return None
        return max(0.0, min(100.0, v))

    def _trv_closing_limit(self) -> float | None:
        """The closing-degree endpoint's current value (0-100), or None
        when unbound. THE missing-method incident: route_tick referenced
        this for a day without it existing — every room's fault finder
        died at the feed, silently, behind stubbed tests."""
        ent = self._trv_closing_entity()
        if not ent or self.hass is None:
            return None
        st = self.hass.states.get(ent)
        if st is None:
            return None
        try:
            v = float(st.state)
        except (TypeError, ValueError):
            return None
        return max(0.0, min(100.0, v))

    def _trv_heating(self) -> bool:
        """The TRV's own heating action, when it reports one."""
        st = self._trv_state()
        return st is not None and str(
            (st.attributes or {}).get("hvac_action", "")
        ).lower() in ("heat", "heating")

    # ------------------------------------------------------- HeatAngel gates
    def _ai_master_ok(self) -> bool:
        """HeatAngel's master switch (the AI page's main toggle)."""
        return bool(getattr(self.coordinator, "ai_enabled", True))

    def _ai_room_ok(self) -> bool:
        """The user may exclude individual rooms from the AI entirely."""
        c = self.coordinator
        if c is None:
            return True
        excl = getattr(c, "ai_room_exclusions", None) or []
        return self._zone_name() not in [str(x) for x in excl]

    def _ai_boiler_ok(self) -> bool:
        """The boiler capability: HeatAngel may speak (and later act)
        about boiler-side matters only when the user allowed it."""
        return bool(getattr(self.coordinator, "ai_boiler", False))

    def _ai_room_actions_ok(self) -> bool:
        """Adjust-rooms capability: the early-stop push and the bounded
        valve-limit fix are ROOM-side writes, so they need both the
        capability flag and the auto_master master gate."""
        c = self.coordinator
        if c is None:
            return False
        return (self._ai_master_ok() and self._ai_room_ok()
                and bool(getattr(c, "route_autoapply", False))
                and bool(getattr(c, "auto_master", True)))

    def _seep_watch(self, now: float, outdoor: float | None = None) -> None:
        """The seep detector: a SATISFIED room (demand 0, the TRV shut)
        whose temperature RISES while the house's heating circuit is
        active — the shut valve is passing heat (seat seep or body
        conduction).

        The response scales with the failure rate (the owner's
        correction: a weekly-gated sweep left a failed valve drifting
        for a week):
          * the sweep repeats when the signature re-asserts — minimum
            2 h apart, at most 4 per day (≈ 8 min of motor travel/day,
            what the TRV spends on a dozen normal control strokes)
          * escalation only with evidence: if the signature survives 4
            sweeps in one day, the seat is mechanically done — report
            physical service and stop. Never a battery-draining loop."""
        if not self.valve_direct_active() or self.wants_heat():
            self._seep_start = None
            return
        # THE OWNER'S SPEC: the physics reference is the OUTDOOR
        # temperature — the house's demand state must never blind the
        # detector (the overnight seep went unwitnessed behind a
        # "no heat call anywhere" gate that reset the window every
        # tick). A calling room is still excluded (it is being served).
        if self.wants_heat():
            self._seep_start = None
            return
        coord = self.coordinator
        if coord is None:
            self._seep_start = None
            return
        temp = self._current_temp
        if temp is None:
            return
        st = getattr(self, "_seep_start", None)
        if st is None or now - st[0] > 7200:
            self._seep_start = (now, temp)
            return
        elapsed = now - st[0]
        rise = temp - st[1]
        if elapsed < 2700:
            return
        hours = elapsed / 3600.0
        rate = rise / hours
        # THE PHYSICS REFERENCE (the owner's spec): a shut room decays
        # at ≈ k × (indoor − outdoor) per hour — the learned,
        # weather-normalized loss factor. The UNEXPLAINED heat = the
        # measured trend + the decay it owed − the sun's contribution.
        # Above the margin → heat is entering through something that
        # claims to be closed. Without k or the outdoor reference the
        # legacy rule stands (an outright rise ≥ 0.5 K).
        expected = None
        scorer = getattr(coord, "insulation", None)
        k_for = getattr(scorer, "k_for", None)
        if callable(k_for):
            try:
                k = k_for(self._zone_name())
            except Exception:
                k = None
            if not isinstance(k, (int, float)) or k <= 0:
                # an unlearned room: a conservative default loss factor —
                # the physics reference must work from day one (the
                # Master had no cooldown history and the detector was
                # silent on it); the room's own k refines it later
                k = self.SEEP_FALLBACK_K
            if outdoor is not None and temp > outdoor:
                expected = float(k) * (temp - outdoor)
        sun = 0.0
        solar = getattr(self, "solar", None)
        contrib = getattr(solar, "offset_contribution", None)
        if isinstance(contrib, (int, float)):
            sun = max(0.0, float(contrib))
        if expected is not None:
            unexplained = rate + expected - sun
            if unexplained < 0.25:
                self._seep_start = (now, temp)   # within physics — refresh
                return
            anomaly = unexplained
        else:
            if rise < 0.5:
                return
            anomaly = rate
        self._seep_start = None
        now_day = int(now // self.SEEP_DAY_S)
        count = getattr(self, "_seep_sweeps_today", 0)
        day = getattr(self, "_seep_sweeps_day", None)
        if day != now_day:
            count, day = 0, now_day
        last = getattr(self, "_seep_sweep_ts", None)
        # THE SHADOW GATE: the conviction always logs (the owner sees
        # the verdict in the trace), but the sweep ACTS only under the
        # same authorization as every other HeatAngel action — the
        # owner's switches hold the valve, not a detector's clock.
        if not self._ai_room_actions_ok():
            _ha = getattr(getattr(self, "coordinator", None),
                          "ha_log_add", None)
            if _ha:
                _ha(self._zone_name(),
                    f"seep convicted ({anomaly:.2f} °C/h unexplained) — "
                    "the recalibration sweep is a suggestion only: "
                    "adjust-rooms is off")
            return
        if last is not None and now - last < 7200:
            return   # inside the 2 h minimum gap — wait, don't act
        if count >= self.SEEP_SWEEPS_PER_DAY:
            _ha = getattr(getattr(self, "coordinator", None), "ha_log_add", None)
            if _ha and not getattr(self, "_seep_escalated", False):
                pre = getattr(self, "_seep_pre_rate", None)
                cmp_txt = (f" (no improvement: {pre:.2f} → {anomaly:.2f} °C/h)"
                           if pre is not None else "")
                _ha(self._zone_name(),
                    "the room kept climbing through 4 full-travel sweeps "
                    "today — the valve seat is mechanically passing heat "
                    f"and needs physical service{cmp_txt}; HCC stops "
                    "retrying so the batteries are not drained on a "
                    "lost cause")
                self._seep_escalated = True
            return
        count += 1
        self._seep_sweeps_today = count
        self._seep_sweeps_day = day
        self._valve_last_exercise = 0.0   # the 7-day clock → sweep now
        self._seep_sweep_ts = now
        self._seep_pre_rate = anomaly     # compared at the next re-fire
        _ha = getattr(getattr(self, "coordinator", None), "ha_log_add", None)
        if _ha:
            _ha(self._zone_name(),
                f"unexplained heat {anomaly:.2f} °C/h (room {temp:.1f}, "
                f"outdoor {outdoor if outdoor is not None else '?'}) with "
                "the demand at zero and the valve shut — recalibration "
                f"sweep {count}/{self.SEEP_SWEEPS_PER_DAY} today starts now")

    SEEP_SWEEPS_PER_DAY = 4
    SEEP_DAY_S = 86400.0
    SEEP_FALLBACK_K = 0.3   # K/h per K of indoor-outdoor, unlearned rooms

    def _sp_landing_watch(self, now: float, outdoor: float | None = None) -> None:
        """The setpoint-landing watch — the outdoor reference is accepted
        for the uniform dispatch signature and ignored."""
        """The setpoint-landing watch — runs EVERY tick for every valve
        room (the drive's own path never reaches satisfied rooms, and
        the Master degraded exactly there): the drive's intent is
        recomputed fresh from the same formula the drive uses and
        compared against what the TRV HOLDS. A ≥1 °C mismatch across
        three consecutive ticks means the writes are not landing — the
        room cannot be commanded. Reported once per episode."""
        if not self.valve_direct_active():
            self._sp_landing_cnt = 0
            return
        st = self._trv_state()
        attrs = (st.get("attributes") if isinstance(st, dict) else None) or {}
        sp_now = attrs.get("temperature")
        if not isinstance(sp_now, (int, float)):
            self._sp_landing_cnt = 0
            return
        try:
            want = max(0.0, min(100.0, float(self.valve_want_pct())))
        except Exception:
            return
        base = self.effective_setpoint() or 21.0
        offset = TRV_DRIVE_MIN_OFFSET if want <= 0.0 else (
            (want / 100.0) * TRV_EXT_PULL_MAX)
        mn = _f_attr(attrs.get("min_temp"), 4.0)
        mx = _f_attr(attrs.get("max_temp"), 35.0)
        intent = max(mn, min(mx, base + offset))
        intent = round(intent * 2.0) / 2.0
        # legitimate writers: the drive's intent, the coast's last push,
        # or the last recorded setpoint push — the DIAL alone is NOT
        # evidence (the Master's incident: the drive commanded 18.0 for
        # hours while the TRV held the dial's 20.0, with no push behind
        # it — the writes were landing nowhere)
        coast_sp = getattr(self, "_coast_pushed_sp", None)
        last_push = getattr(self, "_last_pushed_sp", None)
        obeying = any(
            v is not None and isinstance(v, (int, float))
            and abs(float(sp_now) - float(v)) < 1.0
            for v in (intent, coast_sp, last_push))
        if obeying:
            self._sp_landing_cnt = 0
            return
        self._sp_landing_cnt = getattr(self, "_sp_landing_cnt", 0) + 1
        if self._sp_landing_cnt < 3:
            return
        self._sp_landing_cnt = 0
        _ha = getattr(getattr(self, "coordinator", None), "ha_log_add", None)
        if _ha:
            _ha(self._zone_name(),
                f"the TRV is not accepting setpoint writes — it holds "
                f"{float(sp_now):.1f} while the drive commands "
                f"{intent:.1f} °C (3 checks in a row). Wake the device "
                "(a button press) or check the Zigbee bridge — the room "
                "cannot be commanded until it responds")

    def route_tick(self, now: float, outdoor: float | None = None,
                   flow_pinned: bool = False,
                   flow_cap: float | None = None) -> None:
        """Central tick: advance the room's trajectory watch."""
        coord = self.coordinator
        if coord is not None and not getattr(coord, "route_guide", True):
            return
        temp = self._current_temp
        target = self.effective_setpoint()
        if temp is None or target is None:
            return
        cards = self._route.feed(
            now, temp=temp, target=target, valve=self._valve_pct,
            heating=self._trv_heating(), outdoor=outdoor,
            flow_pinned=flow_pinned, flow_cap=flow_cap,
            valve_cap=self._trv_opening_limit(),
            travel_open=self._trv_opening_limit(),
            travel_close=self._trv_closing_limit(),
            coast_deg=self._coast_deg,
            early_stop_sp=self._coast_pushed_sp,
            # valve-direct: the TRV's hvac_action is meaningless (HCC
            # bypasses its brain) — the room's own wants-heat verdict
            # decides whether it is demanding.
            force_demand=(
                self.valve_direct_active() and self.wants_heat()
                and temp is not None and target is not None
                and (target - temp) >= 0.5
            ),
        )
        if cards:
            ha = getattr(coord, "ha_log_add", None)
            if not self._ai_master_ok() or not self._ai_room_ok():
                cards = []  # the AI is silent here: no cards, no acting
                if ha and "silent" not in self._ha_logged:
                    self._ha_logged.add("silent")
                    ha(self._zone_name(),
                       "HeatAngel is silent in this room "
                       "(master off or room excluded)")
            elif not getattr(coord, "route_guide", True):
                cards = []  # guide capability off — cards suppressed
            elif not self._ai_boiler_ok():
                cards = [c for c in cards if c.get("id") != "plateau_ceiling"]
            else:
                for g in cards:
                    key = f'{g["id"]}:{int(g.get("since", 0) or 0)}'
                    if key in self._ha_logged or ha is None:
                        continue
                    self._ha_logged.add(key)
                    if g.get("auto_ok") and not self._ai_room_actions_ok():
                        why = (
                            "adjust-rooms is OFF — suggestion only"
                            if getattr(coord, "auto_master", True)
                            else "Auto-Optimize master is OFF"
                        )
                        ha(self._zone_name(),
                           f'{g["id"]} detected — auto-fix ready but '
                           f"BLOCKED: {why}")
                    else:
                        ha(self._zone_name(), f'{g["id"]} fired')
        if cards and self._ai_room_actions_ok():
            self._route_auto_apply(cards, now)
        if self._route_guidance and not cards:
            ha = getattr(coord, "ha_log_add", None)
            for g in self._route_guidance:
                if ha:
                    ha(self._zone_name(), f'{g["id"]} cleared — route resumed')
            self._ha_logged.clear()
        self._route_guidance = cards
        # THE WATCH DISPATCH: both watches take the same signature — a
        # bound method creates a NEW object on every attribute access,
        # so an `is` comparison here always failed and the seep watch
        # ran WITHOUT the outdoor reference (the field bug the stack
        # trace named: `watch(now)` instead of `watch(now, outdoor)`).
        for watch in (self._seep_watch, self._sp_landing_watch):
            try:
                watch(now, outdoor)
            except Exception as exc:
                # the fault finder must never die silently: the owner
                # reads THIS ring — an invisible failure is a repeat of
                # the 11-hour uncommanded-room incident
                _ha = getattr(getattr(self, "coordinator", None),
                              "ha_log_add", None)
                if _ha:
                    _ha(self._zone_name(),
                        f"the fault finder failed to run: "
                        f"{type(exc).__name__}: {exc}")
                _LOGGER.warning("route-tick watch failed for %s",
                                self._zone_name(), exc_info=True)
        self._safe_write_ha_state()

    def _route_auto_apply(self, cards: list[dict], now: float) -> None:
        """Apply the fixes the monitor marks safe — bounded, reversible,
        gated by the route monitor's own 24 h per-fix timer AND the
        auto_master master gate honoured by every other auto-writer."""
        if not self._ai_room_actions_ok():
            return
        for g in cards:
            if not g.get("auto_ok") or g.get("applied_auto"):
                continue
            if g["id"] == "travel":
                # THE travel auto-fix: a restricted valve window (the
                # TRVZB factory defaults 100/100 mean the valve NEVER
                # closes) is restored to full travel — opening 100,
                # closing 0. The 24 h per-fix timer bounds the writes.
                coord = self.coordinator
                if not getattr(coord, "route_autoapply", False):
                    continue
                ent = self._trv_opening_entity()
                cl = self._trv_closing_entity()
                if not ent or not cl:
                    continue
                mon = getattr(self, "_route", None)
                if mon is not None:
                    mon.mark_auto("travel", now)
                self.hass.async_create_task(
                    self.hass.services.async_call(
                        "number", "set_value",
                        # full travel per the official Sonoff doc: BOTH
                        # endpoints 100 — opens fully, SHUTS fully.
                        # SCALAR value + an entity list: number.set_value
                        # takes a float — a list value was rejected by the
                        # schema and the whole auto-fix silently no-oped
                        {"entity_id": [ent, cl], "value": 100},
                        blocking=False,
                    )
                )
                g["applied_auto"] = True
                _ha = getattr(coord, "ha_log_add", None)
                if _ha:
                    _ha(self._zone_name(),
                        "AUTO: restored full valve travel "
                        "(opening 100%, closing 100% — the valve shuts fully)")
                _LOGGER.info(
                    "%s: auto-restored full valve travel", self._zone_name())
                continue
            if g["id"] != "plateau_roomcap":
                continue
            mon = getattr(self, "_route", None)
            if mon is not None:
                mon.mark_auto("plateau_roomcap", now)
            ent = self._trv_opening_entity()
            cur = self._trv_opening_limit()
            if not ent or cur is None or cur >= 100.0 - CAP_STEP_PCT:
                continue
            new = min(100.0, cur + CAP_STEP_PCT)
            self.hass.async_create_task(self._raise_opening(ent, new))
            if getattr(self, "_route", None):
                self._route.mark_auto("plateau_roomcap", now)
            g["applied_auto"] = True
            _ha = getattr(self.coordinator, "ha_log_add", None)
            if _ha:
                _ha(self._zone_name(),
                    f"AUTO: raised the valve opening limit "
                    f"{cur:.0f}% → {new:.0f}% (plateau below target)")
            _LOGGER.info(
                "%s: route monitor raised the valve opening limit "
                "%.0f%% → %.0f%% (plateau below target)",
                self._zone_name(), cur, new,
            )

    async def _raise_opening(self, ent: str, value: float) -> None:
        try:
            await self.hass.services.async_call(
                "number", "set_value",
                {"entity_id": ent, "value": value},
                blocking=False,
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("opening limit write failed", exc_info=True)

    def _async_persist_coast(self) -> None:
        """Persist the learned coast with the balance data."""
        try:
            self._async_persist_balance()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("coast persist failed", exc_info=True)

    @callback
    def on_valve_update(self, pct: float | None) -> None:
        """TRV valve position 0–100 — feeds the balance monitor."""
        # TRVZB: the degree entities are travel ENDPOINTS (official
        # Sonoff doc) — their state is never a valve position. The drive
        # tracks the commanded position itself (_trv_setpoint_drive);
        # letting an endpoint (pinned 100) flow in here would make the
        # panel claim "HCC sets 100%" forever.
        if self._trv_closing_entity():
            return
        if pct is None:
            return
        try:
            v = float(pct)
        except (TypeError, ValueError):
            return
        import math as _m
        if not _m.isfinite(v):
            return
        self._valve_pct = max(0.0, min(100.0, v))
        # Valve report for the debug screen: meaningful moves (≥1%) show
        # opened/closed; a FIRST reading has no direction to compare, so it
        # gets neutral wording ("opened → 0%" on a first read was just wrong).
        prev = getattr(self, "_valve_pct_dbg", None)
        if prev is None or abs(self._valve_pct - prev) >= 1.0:
            if prev is None:
                msg = f"{self._zone_name()}: valve reported {self._valve_pct:.0f}%"
            else:
                msg = (
                    f"{self._zone_name()}: valve "
                    f"{'opened' if self._valve_pct > prev else 'closed'}"
                    f" → {self._valve_pct:.0f}%"
                )
            self._valve_pct_dbg = self._valve_pct
            self._debug("valve", msg)
        below = (
            self._current_temp is not None
            and self.effective_setpoint() - self._current_temp > 0.1
        )
        self.balance.sample(self._valve_pct, below)
        self._balance_samples_to_save += 1
        if self._balance_samples_to_save >= 15 and self.hass is not None:
            self._balance_samples_to_save = 0
            self.hass.async_create_task(self._async_persist_balance())
        self._safe_write_ha_state()

    def _refresh_temp_from_trv(self) -> None:
        temp = self._trv_current_temp()
        if temp is not None:
            self._current_temp = temp
            self._temp_from_trv = True

    def floor_active(self) -> bool:
        """True for underfloor-heating rooms with a controllable loop."""
        return self.heater_control == HEAT_CONTROL_FLOOR and bool(
            self._floor_loop
        )

    async def floor_tick(self, now: float, hass, outdoor: float | None) -> None:
        """One pass of the underfloor-heating loop (beta).

        Slow plant, slow control: a deep, asymmetric hysteresis on the
        ROOM temperature drives the loop entity (switch on/off, or a
        number written 0/100), a mixer valve — when the house has one —
        gets a low flow target, and every safety gate is checked before
        any "on" decision:
          * no temperature reading → off,
          * window open or HVAC not heat → off,
          * slab surface above the cap → off until it drops 1 °C below,
          * loop flow above 45 °C → off (protects pipes/floor),
          * pump entity present and off → off (never heat a dry loop).
        """
        if not self.floor_active():
            return

        st = self.hass.states if self.hass else hass.states
        cur = getattr(self, "_current_temp", None)
        want = self.effective_setpoint()

        pump_on = True
        if self._floor_pump:
            p = st.get(self._floor_pump)
            pump_on = (p is not None and str(p.state) == "on")

        surf = None
        if self._floor_surface_sensor:
            s = st.get(self._floor_surface_sensor)
            if s is not None:
                try:
                    surf = float(s.state)
                except (TypeError, ValueError):
                    surf = None

        flow = None
        if self._floor_flow_sensor:
            f = st.get(self._floor_flow_sensor)
            if f is not None:
                try:
                    flow = float(f.state)
                except (TypeError, ValueError):
                    flow = None

        # surface cap with recovery hysteresis: off above the cap, back on
        # only 1 °C below it (no boundary cycling)
        if surf is not None:
            if surf > self._floor_surface_max + 0.1:
                self._floor_surface_ok = False
            elif surf <= self._floor_surface_max - 1.0:
                self._floor_surface_ok = True

        # safety gates (off unless proven safe)
        forced_off = None
        if cur is None:
            forced_off = "no room temperature"
        elif self._hvac_mode != HVACMode.HEAT:
            forced_off = "HVAC off"
        elif self._window_open:
            forced_off = "window open"
        elif surf is not None and not self._floor_surface_ok:
            forced_off = f"surface cap ({surf:.1f} > {self._floor_surface_max:.0f})"
        elif flow is not None and flow > 45.0:
            forced_off = f"flow cap ({flow:.1f} > 45)"
        elif not pump_on:
            forced_off = "pump off (interlock)"

        # hysteresis (0.25 on / 0.35 off — a floor hates cycling).
        # Missing room temperature or setpoint must turn the loop off, not
        # throw: the subtraction used to run before forced_off was applied.
        if cur is None or want is None:
            want_on = False
            if forced_off is None:
                forced_off = (
                    "no room temperature" if cur is None else "no setpoint"
                )
        elif self._floor_state is True:
            want_on = want - cur > -0.35
        else:
            want_on = want - cur > 0.25

        if forced_off is not None:
            want_on = False

        state = self._floor_state
        if state is None or want_on != state:
            # deep dwell: unless a safety-gate change, flips are ≥5 min apart
            cooling = (self._floor_state is True and want_on is False)
            if (state is not None and not cooling
                    and now - self._floor_last_flip < 300.0
                    and forced_off is None):
                return
            try:
                await (self.hass or hass).services.async_call(
                    "switch" if (self._floor_loop or "").startswith("switch.")
                    else "number",
                    "turn_on" if (
                        (self._floor_loop or "").startswith("switch.") and want_on
                    ) else ("turn_off" if (
                        (self._floor_loop or "").startswith("switch.")
                    ) else "set_value"),
                    {"entity_id": self._floor_loop}
                    if (self._floor_loop or "").startswith("switch.")
                    else {"entity_id": self._floor_loop,
                          "value": 100.0 if want_on else 0.0},
                    blocking=False,
                )
            except Exception:  # noqa: BLE001
                _LOGGER.debug("%s: floor loop write failed",
                              self._zone_name(), exc_info=True)
                return   # state stays as-is; next tick retries
            self._floor_state = want_on
            # `now` is the control tick's monotonic clock — same domain as
            # every other rate limiter in this class.
            self._floor_last_flip = now
            self._debug(
                "floor",
                (f"{self._zone_name()}: floor loop "
                 f"{'ON' if want_on else 'OFF'}"
                 + (f" [{forced_off}]" if forced_off else "")),
            )

        # mixer: low flow target from the outdoor curve (beta heuristic).
        # Only when the loop is actually on and no safety gate is active.
        if self._floor_mixer and want_on and forced_off is None:
            pct = None
            if flow is not None:
                # closed loop around 40 °C flow
                base = (self._floor_last_mixer
                        if self._floor_last_mixer is not None else 50.0)
                pct = base + (40.0 - flow) * 2.0
            elif outdoor is not None:
                pct = 25.0 + min(1.0, max(0.0, (20.0 - outdoor) / 30.0)) * 75.0
            if pct is not None:
                pct = max(0.0, min(100.0, pct))
                if self._floor_last_mixer is None or abs(
                    pct - self._floor_last_mixer
                ) > 3.0:
                    try:
                        await (self.hass or hass).services.async_call(
                            "number", "set_value",
                            {"entity_id": self._floor_mixer, "value": round(pct, 1)},
                            blocking=False,
                        )
                    except Exception:  # noqa: BLE001
                        _LOGGER.debug("%s: mixer write failed",
                                      self._zone_name(), exc_info=True)
                        return
                    self._floor_last_mixer = round(pct, 1)
                    self._debug(
                        "floor",
                        f"{self._zone_name()}: mixer → {pct:.0f}%",
                    )

    def valve_failover_eligible(self) -> bool:
        """Honestly-observable stuck-valve failover candidates: any room
        with a writable valve position the TRV under-supervises (smart
        rooms; valve rooms are always owned already)."""
        return self.heater_control not in (HEAT_CONTROL_FLOOR, HEAT_CONTROL_VALVE, HEAT_CONTROL_MANUAL) \
            and str(self._trv_position_entity or "").startswith("number.")

    def valve_failover_active(self) -> bool:
        return bool(getattr(self, "_valve_failover", False))

    def _valve_failover_stop(self, now: float, reason: str) -> None:
        if not self._valve_failover:
            return
        self._valve_failover = False
        self._valve_failover_cmd = None
        self._valve_failover_idle_since = None
        self._valve_stuck_since = None
        self._valve_failover_rearm_until = now + 1800.0
        saved = getattr(self, "_valve_failover_saved_cap", None)
        self._valve_failover_saved_cap = None
        restore = 100.0   # vendor-neutral: fully open "when it decides to"
        if saved is not None and saved > 5.0:
            restore = saved   # the room's own configured cap (never a 0-latch)
        self._valve_failover_cmd = restore   # keep-alive cadence is idle now
        try:
            self.hass.async_create_task(
                self.hass.services.async_call(
                    "number", "set_value",
                    {"entity_id": self._trv_position_entity,
                     "value": restore},
                    blocking=False,
                )
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("best-effort step failed", exc_info=True)
            pass
        self._debug(
            "valve",
            f"{self._zone_name()}: valve failover hand-back ({reason}) — "
            f"the TRV owns its valve again (cap restored to {restore:.0f}%)",
        )

    async def valve_failover_tick(self, now: float, hass) -> None:
        """Engage/hand-back for the stuck-valve failover.

        Field case (v1.20.1 live): a vendor-quirk broke the rooms' TRV
        temperature-source config; their onboard loops held the valve shut
        (flat 0% for days) while the rooms demanded heat and the boiler
        short-cycled. Gates to engage: smart room, valve position reported
        0%, real demand for 15 minutes, no window, heat mode. While
        engaged ``valve_apply`` drives the opening on the closed loop; HCC
        stands down when the TRV's own loop proves alive (hvac_action
        heating), when demand ends, or when supervision drops.
        """
        if not self.valve_failover_eligible():
            return
        if self._hvac_mode != HVACMode.HEAT or self._window_open:
            self._valve_failover_stop(now, "paused")
            return
        cur = self.valve_current_pct(hass)
        if cur is None:
            self._valve_stuck_since = None
            return

        if not self._valve_failover:
            if now < self._valve_failover_rearm_until:
                self._valve_stuck_since = None
                return
            st = self._trv_state()
            action = (getattr(st, "attributes", {}) or {}).get("hvac_action")
            eligible = (
                self._current_temp is not None
                and self.demand_level() > VALVE_OPEN_DEMAND
                and action != "heating"   # already on the enemy's side
            )
            if cur <= 0.0 and eligible:
                if self._valve_stuck_since is None:
                    self._valve_stuck_since = now
                elif now - self._valve_stuck_since >= 900.0:
                    self._valve_failover = True
                    self._valve_stuck_since = None
                    self._valve_failover_cmd = None
                    self._valve_failover_idle_since = None
                    # remember the room's cap so hand-back can restore it
                    self._valve_failover_saved_cap = cur
                    self._debug(
                        "valve",
                        f"{self._zone_name()}: valve failover ENGAGED — the "
                        "TRV holds 0% against demand; HCC drives the opening",
                    )
                    if not self._valve_failover_notified:
                        self._valve_failover_notified = True
                        try:
                            await hass.services.async_call(
                                "persistent_notification", "create",
                                {
                                    "title": "Valve failover — "
                                             f"{self._zone_name()}",
                                    "message": "The TRV held its valve at 0% "
                                        "while the room demanded heat. HCC "
                                        "is driving the valve opening "
                                        "directly and hands it back when "
                                        "the TRV resumes modulating. If "
                                        "this keeps happening, set this "
                                        "room's heat control to valve.",
                                    "notification_id": (
                                        "home_climate_control_valve_failover_"
                                        + (getattr(self, "entity_id", None)
                                           or self._trv_entity)
                                    ),
                                },
                                blocking=False,
                            )
                        except Exception:  # noqa: BLE001
                            _LOGGER.debug(
                                "%s: failover notification failed",
                                self._zone_name(), exc_info=True,
                            )
            else:
                self._valve_stuck_since = None
            return

        # ── engaged: hand-back management ──
        if self.demand_level() <= VALVE_OPEN_DEMAND:
            if self._valve_failover_idle_since is None:
                self._valve_failover_idle_since = now
        else:
            self._valve_failover_idle_since = None
        if (self._valve_failover_idle_since is not None
                and now - self._valve_failover_idle_since >= 300.0):
            self._valve_failover_stop(now, "demand ended")
            return
        # The TRV's own loop proves alive when it reports "heating" — its
        # actuator is running; stop fighting it.
        st = self._trv_state()
        action = (getattr(st, "attributes", {}) or {}).get("hvac_action")
        if action == "heating":
            self._valve_failover_stop(now, "TRV resumed control")

    # ── TRV external-temperature keeper ────────────────────────────────
    # Field basis (Zigbee2MQTT #29650, closed unfixed): Sonoff TRVZB keeps
    # flapping its temperature_sensor_select on its own (unknown / externals
    # of old naming), so the valve algorithm silently loses the room sensor;
    # and firmware 1.4.x falls back to the internal sensor whenever the
    # external feed stops — non-sense readings included. HCC therefore owns
    # the feed + select re-assert + drift watch itself.

    TRV_KEEP_FEED_MIN_S = 60.0        # feed write cadence (on movement)
    TRV_KEEP_FEED_DELTA = 0.1         # only when the value moves ≥ this
    TRV_KEEP_FEED_KEEPALIVE_S = 300.0  # re-write even when stable ≤ every 5 min
    TRV_KEEP_SELECT_MIN_S = 600.0     # select guardian cadence
    TRV_KEEP_DRIFT_C = 2.0            # TRV-vs-room divergence that matters
    TRV_KEEP_DRIFT_S = 900.0          # ...sustained this long → flag

    _KEEP_SELECT_VALID = frozenset(
        {"remote_temperature", "local_temperature", "remote_source_offline"}
    )

    def _trv_keep_entities(self) -> "tuple[str | None, str | None]":
        """(external-temperature input number, temperature-source select).

        Derived from the room's TRV slug (climate.<room>_trv →
        <room>_trv); cached after entities are confirmed to exist once.
        """
        imp = getattr(self, "_trv_keep_feed_entity", None)
        sel = getattr(self, "_trv_keep_select_entity", None)
        if imp and sel:
            return imp, sel
        slug = (self._trv_entity or "").split(".", 1)[-1]
        if not slug:
            return None, None
        if not imp:
            guess = f"number.{slug}_external_temperature_input"
            if self.hass.states.get(guess) is not None:
                self._trv_keep_feed_entity = imp = guess
        if not sel:
            guess = f"select.{slug}_temperature_sensor_select"
            if self.hass.states.get(guess) is not None:
                self._trv_keep_select_entity = sel = guess
        return imp, sel

    @staticmethod
    def trv_select_offends(state: str | None) -> bool:
        """States the guardian must correct: the vendor-quirk signature
        (unknown) plus every retired option name. Valid user choices and
        'unavailable' (device offline) are left alone."""
        s = (state or "").strip().lower()
        if s in ("unavailable",):
            return False
        return s not in ZoneClimateEntity._KEEP_SELECT_VALID

    def trv_feed_wants_write(self, fed: float | None, room: float | None,
                             now: float) -> bool:
        if room is None:
            return False
        aged = now - self._trv_keep_feed_at >= self.TRV_KEEP_FEED_KEEPALIVE_S
        moved = fed is not None and abs(room - fed) >= self.TRV_KEEP_FEED_DELTA
        fresh_write = now - self._trv_keep_feed_at < self.TRV_KEEP_FEED_MIN_S
        # The TRVZB times its external source out and silently reverts to
        # its internal sensor when the input stops being written — including
        # perfectly stable nights. So a stable room is RE-WRITTEN on a slow
        # cadence (the community's keep-alive pattern), movement writes fast.
        if aged:
            return True
        if moved and not fresh_write:
            return True
        return False

    async def trv_keeper_tick(self, now: float, hass) -> None:
        """Feed + guardian + drift watch for the room's TRV (smart only)."""
        if self.heater_control != "smart":
            return
        imp, sel = self._trv_keep_entities()
        room = self._temp_current()

        # 1) feed the external temperature input from the room sensor.
        if imp is not None and room is not None:
            fed = None
            st = hass.states.get(imp)
            try:
                fed = float(st.state) if st else None
            except (TypeError, ValueError):
                fed = None
            if (self._trv_keep_feed_val is None
                    and fed is not None):
                self._trv_keep_feed_val = fed
            if self.trv_feed_wants_write(fed, room, now):
                self._trv_keep_feed_at = now
                self._trv_keep_feed_val = round(float(room), 2)
                try:
                    await hass.services.async_call(
                        "number", "set_value",
                        {"entity_id": imp, "value": float(room)},
                        blocking=False,
                    )
                    self._debug(
                        "trv-keep",
                        f"{self._zone_name()}: external temp fed → "
                        f"{float(room):.1f} °C",
                    )
                except Exception:  # noqa: BLE001
                    _LOGGER.debug(
                        "%s: trv external feed failed",
                        self._zone_name(), exc_info=True,
                    )

        # 2) guardian: re-assert the select when it drifted to a dead option.
        if sel is not None and (
            now - self._trv_keep_select_at >= self.TRV_KEEP_SELECT_MIN_S
        ):
            self._trv_keep_select_at = now
            st = hass.states.get(sel)
            state = st.state if st else None
            if self.trv_select_offends(state):
                try:
                    await hass.services.async_call(
                        "select", "select_option",
                        {"entity_id": sel,
                         "option": "remote_temperature"},
                        blocking=False,
                    )
                    self._debug(
                        "trv-keep",
                        f"{self._zone_name()}: temperature source re-asserted "
                        f"(was {state!r})",
                    )
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("best-effort step failed", exc_info=True)
                    pass
                if not self._trv_keep_select_notified:
                    self._trv_keep_select_notified = True
                    try:
                        await hass.services.async_call(
                            "persistent_notification", "create",
                            {
                                "title": "TRV temperature source held — "
                                         f"{self._zone_name()}",
                                "message": "The TRV's temperature-source "
                                    "select drifted off remote_temperature "
                                    f"(was {state!r}). HCC re-asserted it — "
                                    "the room runs on the real temperature "
                                    "again.",
                                "notification_id": (
                                    "home_climate_control_trv_keep_"
                                    + (sel or imp or self._trv_entity or "?")
                                ),
                            },
                            blocking=False,
                        )
                    except Exception:  # noqa: BLE001
                        _LOGGER.debug("best-effort step failed", exc_info=True)
                        pass
            elif state in ("remote_temperature", "local_temperature",
                           "remote_source_offline"):
                self._trv_keep_select_notified = False  # healthy again

        # 3) drift watch: the TRV running on its own sensor is not the
        # room truth — flag it (covers the 1.4.x internal-fallback hazard).
        trv_st = self._trv_state()
        trv_cur = None
        if trv_st is not None:
            try:
                trv_cur = float(
                    (getattr(trv_st, "attributes", {}) or {}).get(
                        "current_temperature")
                )
            except (TypeError, ValueError):
                trv_cur = None
        fading = not (isinstance(trv_cur, (int, float))
                      and isinstance(room, (int, float))
                      and abs(trv_cur - room) >= self.TRV_KEEP_DRIFT_C)
        if fading:
            self._trv_drift_since = None
            if self._trv_drift:
                self._trv_drift = False
                self._trv_drift_notified = False
                self._debug(
                    "trv-keep",
                    f"{self._zone_name()}: TRV temperature back on track",
                )
        else:
            if self._trv_drift_since is None:
                self._trv_drift_since = now
            elif (not self._trv_drift
                  and now - self._trv_drift_since >= self.TRV_KEEP_DRIFT_S):
                self._trv_drift = True
                self._debug(
                    "trv-keep",
                    f"{self._zone_name()}: TRV temperature δ="
                    f"{abs(trv_cur - room):.1f} K — controlling on its own "
                    "sensor",
                )
                if not self._trv_drift_notified:
                    self._trv_drift_notified = True
                    try:
                        await hass.services.async_call(
                            "persistent_notification", "create",
                            {
                                "title": "TRV off its external source — "
                                         f"{self._zone_name()}",
                                "message": "This TRV is controlling on its "
                                    "own sensor while the room sensor reads "
                                    f"elsewhere (Δ={abs(trv_cur - room):.1f}"
                                    " K). Heating may be wrong until its "
                                    "temperature source is restored.",
                                "notification_id": (
                                    "home_climate_control_trv_drift_"
                                    + (imp or sel or self._trv_entity or "?")
                                ),
                            },
                            blocking=False,
                        )
                    except Exception:  # noqa: BLE001
                        _LOGGER.debug("best-effort step failed", exc_info=True)
                        pass

    def valve_direct_active(self) -> bool:
        """True when HCC drives this room's valve opening degree directly.

        Requires the valve-direct heat mode AND a writable (number.*) valve
        position entity; sensor-only positions stay read-only.
        """
        return self.heater_control == HEAT_CONTROL_VALVE and (
            self._trv_position_entity or ""
        ).startswith("number.")

    async def valve_close_for_outage(self) -> None:
        """Write 0% once when supervision is lost, so a latched opening
        cannot serve an unsupervised room. Idempotent per outage: re-runs
        stay no-ops while the valve actually reads closed."""
        if not self.valve_direct_active() and not getattr(
            self, "_valve_failover", False
        ):
            return
        try:
            cur = self.valve_current_pct(self.hass)
        except Exception:  # noqa: BLE001
            return
        if cur is None or cur <= 0.5:
            return   # already closed / unreadable — nothing to force
        try:
            await self._valve_set_pct(0)
            self._valve_last_write = 0.0
            self._debug(
                "valve",
                f"{self._zone_name()}: valve closed (supervision lost)",
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("%s: outage close failed", self._zone_name(),
                          exc_info=True)

    def valve_want_pct(self) -> float:
        """Desired valve opening (0-100) from the room's live demand.

        Closed loop: demand_level() is the clamped comfort error / 3 °C, so
        ~33 % demand ≈ 1 °C deficit. The +10 headroom pushes the valve past
        proportional so a stubborn room actually reaches setpoint. Zero
        demand shuts fully — no smoulder into an already-warm room.
        """
        if getattr(self, "_current_temp", None) is None:
            return 0.0   # no measurement → never blind-open
        demand = self.demand_level()
        if demand <= VALVE_OPEN_DEMAND:
            return 0.0
        pct = max(VALVE_MIN_PCT, round(demand * 100.0)) + 10.0
        # Overshoot damper: the TRV's internal sensor tracks the radiator
        # mass. When it gets well above the room, the radiator is pushing
        # heat faster than the room absorbs — back the opening off instead
        # of letting the room shoot past the setpoint.
        # The damper exists to prevent OVERSHOOT — it may only act when
        # the room is approaching the dial. On a room clearly below
        # target it throttled the opening to the floor (the TRV's own
        # sensor sits by the hot water and always reads warm) and the
        # room starved with a cold radiator while "asking for heat".
        try:
            near_target = (
                float(self.effective_setpoint() or 0.0)
                - float(self.native_current_temperature or 0.0)
            ) <= 0.5
        except (TypeError, ValueError):
            near_target = True
        dev = self._trv_current_temp()
        ext = self.native_current_temperature
        if (
            near_target
            and isinstance(dev, (int, float))
            and isinstance(ext, (int, float))
        ):
            gap = float(dev) - float(ext)
            if gap > 2.0:
                pct -= min(40.0, (gap - 2.0) * 20.0)
        return max(VALVE_MIN_PCT, min(100.0, float(pct)))

    def _valve_entity_inverted(self) -> bool:
        """True when the configured entity is a CLOSING-degree value.

        Some TRVs expose only the closing-degree. The naming is decisive:
        an entity id holding 'closing' is treated as inverted everywhere
        (reads become 100 − v, writes become 100 − want) so the rest of the
        drive logic always thinks in opening %.
        """
        ent = self._trv_position_entity or ""
        if not ent or "." not in ent:
            return False
        return "closing" in ent.split(".", 1)[1]

    def valve_current_pct(self, hass) -> float | None:
        st = hass.states.get(self._trv_position_entity)
        if st is None:
            return None
        try:
            v = float(st.state)
        except (TypeError, ValueError):
            return None
        import math as _m
        if not _m.isfinite(v):
            return None   # NaN clamp maps to 100% — poison, not truth
        v = max(0.0, min(100.0, v))
        return (100.0 - v) if self._valve_entity_inverted() else v

    def _valve_write_pct(self, opening: float) -> float:
        """Translate an opening % into the value the entity expects."""
        opening = max(0.0, min(100.0, float(opening)))
        return (100.0 - opening) if self._valve_entity_inverted() else opening

    def valve_apply(self, now: float, hass) -> None:
        """One tick of the valve-direct closed loop (rate-limited).

        Also owns the valve for smart rooms under stuck-valve failover
        (``_valve_failover``) so a TRV that refuses to open cannot starve
        its radiator while the room demands heat.
        """
        if self._valve_exercising:
            return   # the anti-stick sweep owns the valve for its duration
        if getattr(self, "_valve_failover", False) or self.valve_direct_active():
            pass   # HCC owns the opening this tick
        else:
            return
        if self._hvac_mode != HVACMode.HEAT:
            return
        want = self.valve_want_pct()
        if self._trv_closing_entity():
            # TRVZB: the degree entities are endpoints, not a position —
            # the drive tracks its own commanded percentage instead.
            cur = getattr(self, "_valve_last_cmd_pct", None)
            if cur is None:
                # never driven since boot: the baseline drive must pass
                # the hysteresis for ANY want — a satisfied room (want 0)
                # would otherwise sit 1 % from a -1 sentinel and never
                # fire, leaving the TRV on its stale pre-update setpoint
                # (the b16 first-tick incident)
                cur = -100.0
        else:
            cur = self.valve_current_pct(hass)
            if cur is None:
                return
        if self._window_open or self._hvac_mode != HVACMode.HEAT:
            want = 0.0  # paused: shut the valve regardless of demand
        closing = want <= 0.0   # safety closure: bypass the rate limiter
        # Under failover the position entity may publish coarsely; re-assert
        # an unchanged target at a slower cadence instead of every tick.
        if (
            getattr(self, "_valve_failover", False)
            and not closing
            and want == self._valve_failover_cmd
            and now - self._valve_failover_cmd_at < 180.0
        ):
            return
        if (
            abs(want - cur) < VALVE_HYST_PCT
            or (not closing and not getattr(self, "_valve_failover", False)
                and now - self._valve_last_write < VALVE_WRITE_INTERVAL_S)
        ):
            return
        self._valve_last_write = now
        if getattr(self, "_valve_failover", False):
            self._valve_failover_cmd = want
            self._valve_failover_cmd_at = now
        # TRVZB motor health: every closing move wears the motor's step
        # count (the documented failure — "closed" that isn't shut).
        # FINE closing steps (within the kick window) get the open-kick:
        # briefly command more open, then the target — the motor
        # re-engages and the position lands true. Coarse moves close
        # directly, and the cumulative drift pulls the full-travel
        # recalibration sweep in early.
        last_cmd = getattr(self, "_valve_last_cmd_pct", None)
        cl = self._trv_closing_entity()
        if cl:
            # TRVZB (official Sonoff doc: the two degrees are the valve's
            # travel ENDPOINTS, never a live position): HCC does not write
            # the degrees — the travel guard keeps them at the factory
            # 100/100 (opens fully, SHUTS fully) and the valve is driven
            # through the TRV's own loop via the setpoint.
            self._valve_last_cmd_pct = want
            self.hass.async_create_task(self._trv_setpoint_drive(want))
            self._debug(
                "valve-drive",
                f"{self._zone_name()}: valve → {want:.0f}% via the TRV's "
                f"own loop (demand {self.demand_level():.2f})",
            )
            return
        # plain position actuator: motor-health machinery + direct write.
        # FINE closing steps (within the kick window) get the open-kick:
        # briefly command more open, then the target — the motor
        # re-engages and the position lands true. Coarse moves close
        # directly, and the cumulative drift pulls the full-travel
        # recalibration sweep in early.
        drift = getattr(self, "_valve_motor_drift_pct", 0.0)
        if last_cmd is not None and want < last_cmd:
            drift += min(VALVE_KICK_MAX_DELTA_PCT * 4.0, last_cmd - want)
            if drift >= VALVE_DRIFT_RECAL_PCT:
                drift = 0.0
                self._valve_last_exercise = 0.0   # pull the full sweep in
                _ha = getattr(self.coordinator, "ha_log_add", None)
                if _ha:
                    _ha(self._zone_name(),
                        "valve motor drift crossed the recalibration "
                        "threshold — full-travel sweep scheduled")
            self._valve_motor_drift_pct = drift
        if (
            last_cmd is not None
            and 0.5 < (last_cmd - want) <= VALVE_KICK_MAX_DELTA_PCT
        ):
            self._valve_last_cmd_pct = want
            self.hass.async_create_task(
                self._valve_kick_close(want, last_cmd))
            self._debug(
                "valve-drive",
                f"{self._zone_name()}: fine closing step "
                f"{last_cmd:.0f}% → {want:.0f}% — open-kick to re-seat "
                "the motor",
            )
            return
        val = self._valve_write_pct(want)
        self._valve_last_cmd_pct = want
        self.hass.async_create_task(hass.services.async_call(
            "number", "set_value",
            {"entity_id": self._trv_position_entity,
             "value": val},
            blocking=False,
        ))
        self._debug(
            "valve-drive",
            f"{self._zone_name()}: valve → {want:.0f}% (was {cur:.0f}%, "
            f"demand {self.demand_level():.2f})",
        )

    async def force_valve_exercise(self) -> None:
        """Manual 'run valve maintenance now' action (panel button/WS).

        Bypasses the 7-day cooldown — it exists to run NOW.
        """
        self._valve_last_exercise = 0.0
        await self.valve_exercise(force=True)

    async def maybe_exercise(self, now: float = None) -> None:
        """Cheap per-tick entry: run valve_exercise only when the 7-day
        anti-stick clock is due and the room is idle."""
        if not self.valve_direct_active() or self._valve_exercising:
            return
        import time as _t

        if _t.time() - self._valve_last_exercise < 7 * 86400.0:
            return
        # Don't even build the task while heating demand is active.
        if self._hvac_mode != HVACMode.HEAT or self.wants_heat():
            return
        self._valve_last_exercise = _t.time()         # start the cooldown
        self._start_exercise_task(self.valve_exercise())

    def _start_exercise_task(self, coro) -> None:
        """One live sweep task per room: a new one supersedes a running one
        (the coroutine's finally clears the sweep latch either way)."""
        prev = getattr(self, "_valve_exercise_task", None)
        if prev is not None and not prev.done():
            prev.cancel()
        self._valve_exercise_task = self.hass.async_create_task(coro)

    async def _exercise_sleep(self, seconds: float) -> None:
        await __import__("asyncio").sleep(seconds)

    async def valve_exercise(self, force: bool = False) -> None:
        """Anti-stick valve exercise: a full travel sweep (min -> max -> min)
        while heating is IDLE -- that is exactly when mechanical valves
        seize. Returns the valve to the drive position afterwards, and
        suspends the drive loop for the duration so nothing fights the sweep.
        Rate-limited to one run per 7 days per room (skipped when force)."""
        if not self.valve_direct_active():
            return
        if self._valve_exercising:
            return
        # Never fight active heating: only exercise while the room is idle
        # (an open window counts as "busy" — no blasts into open air).
        if self._hvac_mode != HVACMode.HEAT or self._window_open:
            return
        if self.wants_heat():
            return
        import time as _t

        if not force and _t.time() - self._valve_last_exercise < 7 * 86400.0:
            return
        self._valve_last_exercise = _t.time()
        saved = None
        try:
            saved = self.valve_current_pct(self.hass)
            self._valve_exercising = True
            restore = float(saved) if saved is not None else 0.0
            steps = ((100.0, 45.0), (0.0, 45.0), (restore, 0.0))
            for step, wait in steps:
                # re-check per step: demand or a window event mid-sweep must
                # abort straight to the restore position
                if self._window_open or self._demand > 0.05:
                    restore = 0.0
                    break
                await self._valve_set_pct(step)
                self._debug(
                    "valve-drive",
                    f"{self._zone_name()}: exercising valve to {step:.0f}% (anti-stick)",
                )
                if wait:
                    await self._exercise_sleep(wait)
        finally:
            self._valve_exercising = False
            self._valve_last_write = _t.monotonic()  # restart the rate window
            self._valve_motor_drift_pct = 0.0        # full travel recalibrated
            self._debug(
                "valve-drive",
                f"{self._zone_name()}: valve exercise done (back to {restore:.0f}%)",
            )

    async def valve_pin_tick(self, now: float) -> None:
        """Keep the physical TRV out of its own algorithm's way: force heat
        mode and pin the target so the onboard curve does not close the valve
        while HCC is driving it (rate-limited)."""
        if not self.valve_direct_active() or self._hvac_mode != HVACMode.HEAT:
            return
        if now - self._valve_pin_at < VALVE_PIN_INTERVAL_S:
            return
        st = self.hass.states.get(self._trv_entity) if self.hass else None
        if st is None:
            return
        mode_ok = getattr(st, "state", None) == str(
            getattr(HVACMode, "HEAT", None)
        )
        cur_sp = (st.attributes or {}).get("temperature") if st.attributes else None
        want_sp = self.effective_setpoint()
        try:
            want_sp = round(float(want_sp), 1)
        except (TypeError, ValueError):
            want_sp = None
        if want_sp is None:
            return   # unusable setpoint this tick — don't veto the drive loop
        if mode_ok and isinstance(cur_sp, (int, float)) and (
            abs(float(cur_sp) - want_sp) < 0.6
        ):
            self._valve_pin_at = now  # healthy pin: refresh the clock only
            return
        self._valve_pin_at = now
        if not mode_ok:
            await self._push_hvac_to_trv(
                HVACMode.HEAT, "valve-mode re-assert"
            )
        if isinstance(want_sp, (int, float)):
            await self.hass.services.async_call(
                "climate", "set_temperature",
                {"entity_id": self._trv_entity, "temperature": want_sp},
                blocking=False,
            )
            self._debug(
                "valve-drive",
                f"{self._zone_name()}: TRV pinned to heat/{want_sp:.1f} °C",
            )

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

    @property
    def current_humidity(self) -> float | None:
        return self._humidity_pct

    def humidity_sensor_entity(self) -> str | None:
        return self._humidity_sensor

    def _trv_state(self):
        # During platform setup wire_zone_sensors() can call us before the
        # entity is attached to hass — the classic crash is 'NoneType' object
        # has no attribute 'states', which aborts the whole climate platform
        # and unregisters every room (people see "all rooms disappeared").
        if not self._trv_entity or self.hass is None:
            return None
        return self.hass.states.get(self._trv_entity)

    def _trv_current_temp(self) -> float | None:
        st = self._trv_state()
        if st is None:
            return None
        raw = st.attributes.get("current_temperature")
        if raw is None:
            return None
        try:
            v = float(raw)
        except (TypeError, ValueError):
            return None
        return v if math.isfinite(v) else None

    def _trv_requests_heat(self) -> bool:
        st = self._trv_state()
        if st is None:
            return False
        action = st.attributes.get("hvac_action")
        if action == "heating":
            return True
        # Some TRVs only expose mode + current/target temps.
        cur = self._trv_current_temp()
        try:
            target = float(st.attributes.get("temperature"))
            if not math.isfinite(target):
                target = None
        except (TypeError, ValueError):
            target = None
        if cur is not None and target is not None:
            return (target - cur) > 0.1 and st.state not in ("off", "unavailable")
        return st.state == "heat"

    def _debug(self, kind: str, text: str) -> None:
        log = getattr(self.coordinator, "debug_log", None)
        if callable(log):
            try:
                log(kind, text)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("best-effort step failed", exc_info=True)
                pass

    async def _push_coast_sp_to_trv(self, sp: float, reason: str) -> None:
        """Push an explicit coast-early-stop setpoint to the TRV.

        NOT the room's target: the dial stays what the user set. This
        low value exists to close the valve BEFORE the room's coast
        overshoots — the coast itself lands the room on the dial."""
        if not self._trv_entity or self.heater_control == "manual":
            return
        try:
            await self.hass.services.async_call(
                "climate", "set_temperature",
                {"entity_id": self._trv_entity, "temperature": float(sp)},
                blocking=False,
            )
            self._last_pushed_sp = sp
            self._debug("coast", f"{self._zone_name()}: early-stop "
                        f"{sp:.1f} °C ({reason})")
        except Exception:  # noqa: BLE001
            _LOGGER.debug("coast push failed", exc_info=True)

    async def _push_setpoint_to_trv(self, reason: str = "") -> None:
        if not self._trv_entity or self.heater_control == "manual":
            return
        try:
            sp = self.effective_setpoint()
            # No-op suppression: skip re-sends of values the TRV already
            # holds, compared ON ITS OWN rounding grid (0.5/1.0 °C). Every
            # avoided push saves a zigbee write + a motor wake.
            st = self._trv_state()
            if st is not None:
                try:
                    step = float((st.attributes or {}).get("target_temp_step", 0.5))
                except (TypeError, ValueError):
                    step = 0.5
                live = (st.attributes or {}).get("temperature")
                if (
                    isinstance(live, (int, float))
                    and step > 0
                    and 0 < sp - float(live) < step * 0.9
                ):
                    # Only a HALF-STEP-OR-LESS *upward* re-send can round to
                    # the same TRV state and be skipped. Downward pushes must
                    # ALWAYS go through — without the lower bound every
                    # setback/cooldown was silently swallowed (rooms kept
                    # heating to stale targets, gas wasted).
                    _LOGGER.debug(
                        "%s: TRV already at %.2f (grid %.2f), skip push",
                        self._zone_name(), float(live), step,
                    )
                    return
            await self.hass.services.async_call(
                "climate",
                "set_temperature",
                {
                    "entity_id": self._trv_entity,
                    "temperature": sp,
                },
                blocking=False,
            )
            # Real TRV action for the debug screen: room + target + trigger.
            valve = (
                f", valve {self._valve_pct:.0f}%"
                if isinstance(self._valve_pct, (int, float))
                else ""
            )
            self._debug(
                "trv",
                f"{self._zone_name()}: TRV {self._trv_entity} target → "
                f"{sp:.1f} °C{valve}"
                + (f" ({reason})" if reason else ""),
            )
            # Echo tracking: the TRV state change this write causes will be
            # recognised as ours by the readback (no adoption of ourself).
            self._last_pushed_sp = sp
        except Exception:  # noqa: BLE001
            _LOGGER.debug("TRV setpoint push failed for %s", self._trv_entity)

    def _trv_ext_select_entity(self) -> str | None:
        """The TRV's temperature-source select (TRVZB: local_temperature
        | remote_temperature | remote_source_offline)."""
        if getattr(self, "_ext_select_checked", False):
            return self._ext_select_entity
        self._ext_select_entity = None
        try:
            if not self._trv_entity or self.hass is None:
                return None
            from homeassistant.helpers import entity_registry as _er

            ent_reg = _er.async_get(self.hass)
            entry = ent_reg.async_get(self._trv_entity)
            if entry is None or not entry.device_id:
                return None
            for other in ent_reg.entities.values():
                if (other.device_id == entry.device_id
                        and other.entity_id.startswith("select.")
                        and "temperature_sensor" in other.entity_id):
                    self._ext_select_entity = other.entity_id
                    break
        except Exception:  # noqa: BLE001
            _LOGGER.debug("ext select discovery failed", exc_info=True)
        if self._ext_select_entity:
            self._ext_select_checked = True   # latch positives only
        return self._ext_select_entity

    def _trv_ext_input_entity(self) -> str | None:
        """The TRV's external-temperature input number entity (TRVZB:
        HCC feeds the room temperature here every cycle)."""
        if getattr(self, "_ext_input_checked", False):
            return self._ext_input_entity
        self._ext_input_entity = None
        try:
            if not self._trv_entity or self.hass is None:
                return None
            from homeassistant.helpers import entity_registry as _er

            ent_reg = _er.async_get(self.hass)
            entry = ent_reg.async_get(self._trv_entity)
            if entry is None or not entry.device_id:
                return None
            for other in ent_reg.entities.values():
                if (other.device_id == entry.device_id
                        and other.entity_id.startswith("number.")
                        and "external_temperature_input" in other.entity_id):
                    self._ext_input_entity = other.entity_id
                    break
        except Exception:  # noqa: BLE001
            _LOGGER.debug("ext input discovery failed", exc_info=True)
        if self._ext_input_entity:
            self._ext_input_checked = True   # latch positives only
        return self._ext_input_entity

    def _trv_calibration_entity(self) -> str | None:
        """The TRV's local-temperature-calibration number entity, found
        once on the TRV's own device (Sonoff TRVZB exposes one)."""
        if getattr(self, "_calib_entity_checked", False):
            return self._calib_entity
        self._calib_entity = None
        try:
            if not self._trv_entity or self.hass is None:
                return None
            from homeassistant.helpers import entity_registry as _er

            ent_reg = _er.async_get(self.hass)
            entry = ent_reg.async_get(self._trv_entity)
            if entry is None or not entry.device_id:
                return None
            for other in ent_reg.entities.values():
                if (other.device_id == entry.device_id
                        and other.entity_id.startswith("number.")
                        and "local_temperature_calibration" in other.entity_id):
                    self._calib_entity = other.entity_id
                    _LOGGER.info(
                        "%s: TRV calibration entity %s — external-sensor "
                        "offset tracking enabled",
                        self._zone_name(), self._calib_entity,
                    )
                    break
        except Exception:  # noqa: BLE001
            _LOGGER.debug("calibration entity discovery failed", exc_info=True)
        if self._calib_entity:
            # latch positives only — see _trv_closing_entity (boot race)
            self._calib_entity_checked = True
        return self._calib_entity

    async def _push_trv_calibration(self, reason: str = "") -> None:
        """Sonoff TRV + external temperature sensor, done properly.

        A TRV's own control loop acts on the temperature AT THE RADIATOR —
        2–5 °C above the room — so with a wall sensor the room drifts.
        The proper fix is not pretending: HCC keeps the TRV's internal
        reading aligned with the room sensor by writing the offset into
        the TRV's local-temperature-calibration. The TRV then tracks the
        room, and HCC's setpoint push lands where intended.

        Throttled: at most one zigbee write per 10 minutes (hard), and
        never a no-op write — the offset must have moved ≥ 0.05 °C since
        the last one."""
        import time as _time

        # The remote-temperature drive feeds the room DIRECTLY into the
        # TRV (external_temperature_input): no offset exists there to
        # correct, and a calibration write would only fight the feed.
        if getattr(self, "_trv_drive_ext_mode", None) == "remote":
            return

        calib = self._trv_calibration_entity()
        if not calib or not self._temp_sensor:
            return
        st = self._trv_state()
        room = self._current_temp
        if st is None or room is None:
            return
        internal = (st.attributes or {}).get("current_temperature")
        if not isinstance(internal, (int, float)):
            return
        # CONTINUOUS ALIGNMENT — the offset is condition-dependent (the
        # heating state, the flow temp, the weather all move it), so it is
        # not a static mounting offset to be captured once. Its job is to
        # make the TRV's internal sensor READ the room temperature, always:
        # the TRV's own loop then acts on the true room temp with HCC's
        # setpoint, in every condition. The write is a measurement
        # correction, not a control action — it adds no loop gain.
        offset = round(float(room) - float(internal), 2)
        cal_st = self.hass.states.get(calib)
        if cal_st is None:
            return
        attrs = cal_st.attributes or {}
        lo = attrs.get("min")
        hi = attrs.get("max")
        try:
            lo = float(lo) if lo is not None else -10.0
            hi = float(hi) if hi is not None else 10.0
        except (TypeError, ValueError):
            lo, hi = -10.0, 10.0
        offset = min(hi, max(lo, offset))
        now = _time.time()
        last = getattr(self, "_last_calib_written", None)
        # HARD 10-minute throttle (OR semantics would let a fast-moving
        # offset write on every sensor update during transients — the
        # zigbee write storm the docstring promises against). The 0.05 °C
        # dead-band below stops no-op writes once the throttle allows one.
        if (self._last_calib_ts is not None
                and now - self._last_calib_ts < 600):
            return
        if last is not None and abs(offset - last) < 0.05:
            return
        try:
            await self.hass.services.async_call(
                "number",
                "set_value",
                {"entity_id": calib, "value": offset},
                blocking=False,
            )
            self._last_calib_written = offset
            self._last_calib_ts = now
            self._debug(
                "trv",
                f"{self._zone_name()}: TRV local calibration → {offset:+.2f} °C "
                f"(room {room:.1f}, internal {internal:.1f})"
                + (f" ({reason})" if reason else ""),
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("TRV calibration push failed for %s", calib)

    async def _push_hvac_to_trv(self, mode: HVACMode, reason: str = "") -> None:
        if not self._trv_entity or self.heater_control == "manual":
            return
        try:
            st = self._trv_state()
            if st is not None and str(st.state or "").lower() == str(mode).lower():
                return  # already there
            await self.hass.services.async_call(
                "climate",
                "set_hvac_mode",
                {"entity_id": self._trv_entity, "hvac_mode": mode},
                blocking=False,
            )
            self._debug(
                "trv",
                f"{self._zone_name()}: TRV {self._trv_entity} mode → "
                f"{str(mode).upper()}"
                + (f" ({reason})" if reason else ""),
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("TRV mode push failed for %s", self._trv_entity)
