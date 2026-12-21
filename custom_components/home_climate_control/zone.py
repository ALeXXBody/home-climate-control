"""RoomClimateEntity: one heated room.

Architecture:
  HCS device  →  boiler gateway only (not part of any room)
  Room        →  one TRV climate entity + optional external temp sensor
                 If no external sensor is set, the TRV's own temperature is used.

HCC owns the room setpoint and drives boiler demand. The TRV is the actuator
in the room (and temperature source when no wall sensor is present).
"""

from __future__ import annotations

import datetime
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
from homeassistant.core import HomeAssistant
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.storage import Store

from .const import CONF_ZONE_CO2_SENSOR, CONF_ZONE_HUMIDITY_SENSOR, CONF_ZONE_LUX_SENSOR, CONF_ZONE_RADIATOR_KW, CONF_ZONE_TRV_POSITION, DEFAULT_MAX_ROOM_TEMP, DEFAULT_MIN_ROOM_TEMP, DEFAULT_TARGET_STEP, DEFAULT_ZONE_SETPOINT, HEAT_CONTROL_FLOOR, HEAT_CONTROL_VALVE, PID_INTEGRAL_CLAMP, PID_KI, PID_KP, ZONE_PRESETS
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



from .zone_valve import ZoneValveMixin
from .zone_schedule import ZoneScheduleMixin
from .zone_sensors import ZoneSensorMixin


class ZoneClimateEntity(ZoneValveMixin, ZoneScheduleMixin,
        ZoneSensorMixin, ClimateEntity, RestoreEntity):
    # RestoreEntity MUST stay in the bases: the mode/setpoint restore reads
    # async_get_last_state(), which lives on RestoreEntity. The 2026-12-21
    # split dropped it from the MRO and every restart reset the rooms to
    # off + the creation-time setpoints, masked by the best-effort swallow
    # below. The MRO gate (tests/test_restore_entity_gate.py) pins this.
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
            # A missing method here means RestoreEntity left the bases —
            # exactly the 2026-12-21 split regression that reset every
            # room to off + config-default setpoints. Name it, never mask.
            _LOGGER.warning(
                "%s: state restore failed — the mode/setpoint will reset "
                "(RestoreEntity missing from the bases?)", self._zone_name(),
                exc_info=True,
            )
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

    def _schedule_now(self) -> datetime.datetime:
        return (self._schedule_clock or datetime.datetime.now)()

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

    SEEP_SWEEPS_PER_DAY = 4
    SEEP_DAY_S = 86400.0
    SEEP_FALLBACK_K = 0.3   # K/h per K of indoor-outdoor, unlearned rooms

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

    def _async_persist_coast(self) -> None:
        """Persist the learned coast with the balance data."""
        try:
            self._async_persist_balance()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("coast persist failed", exc_info=True)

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

    TRV_KEEP_FEED_MIN_S = 60.0        # feed write cadence (on movement)
    TRV_KEEP_FEED_DELTA = 0.1         # only when the value moves ≥ this
    TRV_KEEP_FEED_KEEPALIVE_S = 300.0  # re-write even when stable ≤ every 5 min
    TRV_KEEP_SELECT_MIN_S = 600.0     # select guardian cadence
    TRV_KEEP_DRIFT_C = 2.0            # TRV-vs-room divergence that matters
    TRV_KEEP_DRIFT_S = 900.0          # ...sustained this long → flag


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

