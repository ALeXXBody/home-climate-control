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






class ZoneValveMixin:
    """The valve members of ZoneClimateEntity (extracted
    verbatim from zone.py — the same methods, the same self;
    the entity inherits this mixin)."""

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

    async def _raise_opening(self, ent: str, value: float) -> None:
        try:
            await self.hass.services.async_call(
                "number", "set_value",
                {"entity_id": ent, "value": value},
                blocking=False,
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("opening limit write failed", exc_info=True)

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

    _KEEP_SELECT_VALID = frozenset(
        {"remote_temperature", "local_temperature", "remote_source_offline"}
    )

    @staticmethod
    def trv_select_offends(state: str | None) -> bool:
        """States the guardian must correct: the vendor-quirk signature
        (unknown) plus every retired option name. Valid user choices and
        'unavailable' (device offline) are left alone."""
        s = (state or "").strip().lower()
        if s in ("unavailable",):
            return False
        return s not in ZoneValveMixin._KEEP_SELECT_VALID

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

