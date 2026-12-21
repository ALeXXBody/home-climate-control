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






class ZoneScheduleMixin:
    """The sched members of ZoneClimateEntity (extracted
    verbatim from zone.py — the same methods, the same self;
    the entity inherits this mixin)."""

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

