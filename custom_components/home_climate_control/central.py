"""CentralController: demand aggregation + gas-optimal boiler command.

Control loop (every CONTROL_LOOP_SECONDS):
1. Gather zone demands (each zone reports error and requested flow temp).
2. Boiler flow setpoint = max(requested flow) across demanding zones,
   raised by the worst-zone PID contribution.
3. No demand anywhere -> CH off.
4. Demo backend: advance simulated boiler + room temperatures.
"""

from __future__ import annotations

import logging
import math
import time as _time_mod
from collections import deque
from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_track_time_interval


def _as_unix(now) -> float:
    """Control loop passes monotonic float; unit tests pass datetime."""
    ts = getattr(now, "timestamp", None)
    return ts() if callable(ts) else float(now)

from .boiler.base import BoilerBackend
from .calibrate import RoomCalibrator
from .const import (
    UNDERFLOOR_MAX_FLOW_DEFAULT,
    BALANCE_AUTOCAP_INTERVAL_S,
    BALANCE_AUTOCAP_MIN_PCT,
    BALANCE_CAP_RELEASE_BELOW_PCT,
    BALANCE_CAP_RELEASE_BELOW_SHARE,
    CAP_GAP_CLEAR_C,
    CAP_GAP_WARN_C,
    CAP_GAP_WARN_TICKS,
    CONTROL_LOOP_SECONDS,
    CURVE_RING_POINTS,
    DEFAULT_BOILER_MIN_MODULATION,
    DOMAIN,
    DUTY_CYCLE_MIN_OFF_SECONDS,
    DUTY_CYCLE_MIN_ON_SECONDS,
    FAILSAFE_BLOCK_STATES,
    FLOWCAP_INTERVAL_S,
    FLOWCAP_SHARE,
    FLOWCAP_FLOOR_MARGIN_C,
    FLOWCAP_STEP_C,
    FLOWCAP_WINDOW_SAMPLES,
    NO_OUTDOOR_FALLBACK_C,
    RETEST_MIN_VERSION,
    OUTDOOR_STALE_AFTER_SECONDS,
)
from .condense import as_dict_snapshot as condense_snapshot, condense_pull
from .dutycycle import DutyCycler
from .radiators import radiator_output_kw
from .health import FLOW_NEAR_MAX_K, RoomHealthMonitor
from .heating_curve import clamp, flow_for_outdoor

_LOGGER = logging.getLogger(__name__)


class CentralController:
    """Coordinates zones and drives the boiler backend."""

    # Minimum spacing between CH re-asserts (mismatch path) and the periodic
    # heartbeat cadence while CH is commanded on (both monotonic seconds).
    CH_REASSERT_MIN_S = 180.0
    CH_HEARTBEAT_S = 300.0

    def __init__(
        self,
        hass: HomeAssistant,
        backend: BoilerBackend,
        *,
        curve_coeff: float,
        design_outdoor: float,
        min_flow: float,
        max_flow: float,
        autotune=None,
        outdoor_sensor: str | None = None,
        outdoor_stale_s: float = OUTDOOR_STALE_AFTER_SECONDS,
        min_modulation_pct: float = DEFAULT_BOILER_MIN_MODULATION,
        duty_cycle_enabled: bool = True,
        wind_entity: str | None = None,
        wind_enabled: bool = False,
        wind_max_delta: float = 3.0,
        preset_temps: dict | None = None,
        balance_autocap: bool = False,
        route_guide: bool = True,
        route_autoapply: bool = False,
        ai_enabled: bool = True,
        ai_boiler: bool = False,
        ai_room_exclusions: list | None = None,
        auto_master: bool = True,
        auto_flowcap: bool = True,
        rated_power_kw: float = 24.0,
    ) -> None:
        self.hass = hass
        self.backend = backend
        self.curve_coeff = curve_coeff
        self.rated_power_kw = max(1.0, float(rated_power_kw))
        self.design_outdoor = design_outdoor
        self.min_flow = min_flow
        self.max_flow = max_flow
        self.autotune = autotune
        self.outdoor_sensor = (outdoor_sensor or "").strip() or None
        self.outdoor_stale_s = float(outdoor_stale_s)
        self._stopping = False
        self.setbacks = None
        self.gas = None
        self.stats = None
        self.deadtime = None
        self.insulation = None
        self.datalogger = None
        self.warnings = None  # proactive warnings (warnings.HccWarnings)
        self.learner = None
        self.schedule = None
        self.occupancy = None
        from .cycleguard import CycleGuard

        self.cycleguard = CycleGuard()
        self.dutycycle = DutyCycler(
            min_mod_pct=min_modulation_pct,
            min_on_s=DUTY_CYCLE_MIN_ON_SECONDS,
            min_off_s=DUTY_CYCLE_MIN_OFF_SECONDS,
            enabled=duty_cycle_enabled,
        )
        self.calibration = RoomCalibrator()
        self.health = RoomHealthMonitor()

        self.zones: list = []

        self.flow_setpoint: float | None = None
        self.total_demand: float = 0.0
        self.active_zone_names: list[str] = []
        # the write-only estimated_gas_percent attribute was deleted (the
        # re-audit: zero readers across the package and the panel)
        self.outdoor_source: str | None = None  # boiler | ha | design
        self.wind_trim_c: float = 0.0
        self._condense_pull_c: float = 0.0
        # True only in the tick that actually ran the demand branch — the
        # flowcap window must not sample a stale condense flag (re-audit)
        self._condense_fresh: bool = False
        self._condense_active: bool = False

        # Curve chart ring: one operating point per 5th tick (5 min) —
        # 24 h of (epoch, outdoor, flow, setpoint-used) for the panel chart.
        self._curve_ring = deque(maxlen=CURVE_RING_POINTS)
        self._curve_i = 0

        # Editable preset offsets (°C vs room target); user overrides win.
        from .const import DEFAULT_PRESET_TEMPS

        self.preset_temps = {
            **DEFAULT_PRESET_TEMPS,
            **(preset_temps or {}),
        }
        self.balance_autocap = bool(balance_autocap)
        # HeatAngel's own log: every decision it makes — cards fired,
        # gates that blocked an action, actions taken — lands here so
        # the HeatAngel page can show WHY it did (or didn't) act.
        self.ha_log: list = []
        # HeatAngel's persistent memory: the append-only trace file; the
        # ring is restored from its tail so the panel's history survives
        # restarts (the owner asked: trace any action, a source of
        # debug and improvement).
        try:
            from .heatangel_store import HeatAngelPersist
            self.ha_persist = HeatAngelPersist(hass)
            for e in self.ha_persist.tail(200):
                self.ha_log.append({
                    "ts": float(e.get("ts", 0.0)),
                    "room": str(e.get("room", "")),
                    "msg": str(e.get("msg", ""))[:300],
                })
        except Exception:
            _LOGGER.debug("heatangel restore failed", exc_info=True)
        self._ha_warn_seen: set = set()      # warnings already logged
        self._ha_link_state: str | None = None   # HCS link, deduped
        self.route_guide = bool(route_guide)
        self.route_autoapply = bool(route_autoapply)
        # HeatAngel authority model: the master switch, the boiler
        # capability, and rooms the user excluded from the AI entirely.
        self.ai_enabled = bool(ai_enabled)
        self.ai_boiler = bool(ai_boiler)
        self.ai_room_exclusions = list(ai_room_exclusions or [])
        # Auto-Optimize master gate: verified healthy-writes-first-off.
        # Everything analysis-only runs regardless; the *writers* (currently
        # the balance auto-cap and the flow-cap trim) also require this flag.
        self.auto_master = bool(auto_master)
        # Auto-flow-cap: condensing trim of self.max_flow (RAM-only; logs
        # recover the history, the option keeps the configured max).
        self.auto_flowcap = bool(auto_flowcap)
        self._flowcap_res: deque[bool] = deque(maxlen=FLOWCAP_WINDOW_SAMPLES)
        self._flowcap_last_ts: float | None = None
        self._flowcap_suggestion: dict | None = None
        # Learned-ceiling gap watch: the wire value deliberately ignores the
        # cap (the board clamps + probes), so a stale ceiling shows up here
        # as wire want far above the learned cap while rooms stay cold.
        self._cap_gap_ticks = 0
        self._cap_gap_active = False
        self._cap_gap_info: dict = {}

        from .windtrim import WindTrimmer

        self.windtrim = WindTrimmer(
            hass, wind_entity, enabled=wind_enabled, max_delta=wind_max_delta
        )

        self._unsub_loop = None
        self._ch_on: bool = False
        # Self-healing CH tracking: commands are non-retained, so a board
        # reboot (OTA, crash, MQTT resume) silently loses our last CH
        # state while this controller keeps believing it is applied.
        self._ch_mismatch = 0
        self._last_ch_cmd = 0.0
        self._warned_no_outdoor = False
        self._warned_no_return = False
        self._tick_running = False
        # Secret debug screen: rolling in-memory event log (tail shown in the
        # panel). Kept small — plain dicts, newest last, trimmed to DEBUG_MAX.
        self._debug_log: list = []
        self._learner_ring: list = []

    # ---------------------------------------------------------------- debug
    DEBUG_MAX = 400
    LEARNER_RING_MAX = 120  # AI lines keep a dedicated ring — tick chatter
                            # must not bury the shadow-comparison trail

    def debug_log(self, kind: str, text: str) -> None:
        """Append one line to the in-memory debug feed (secret panel screen)."""
        from datetime import datetime

        entry = {
            "t": datetime.now().isoformat(timespec="seconds"),
            "k": kind,
            "m": text,
        }
        self._debug_log.append(entry)
        if len(self._debug_log) > self.DEBUG_MAX:
            del self._debug_log[: len(self._debug_log) - self.DEBUG_MAX]
        if kind == "learner":
            self._learner_ring.append(entry)
            if len(self._learner_ring) > self.LEARNER_RING_MAX:
                del self._learner_ring[: len(self._learner_ring) - self.LEARNER_RING_MAX]

    def _debug_tick(self) -> None:
        def _f(v, nd=1):
            return f"{v:.{nd}f}" if isinstance(v, (int, float)) else "n/a"

        self.debug_log(
            "tick",
            "CH %s · flow setpoint %s°C · demand %s%% · zones %s · "
            "out %s°C · return %s°C · flame %s"
            % (
                "on" if self._ch_on else "off",
                _f(self.flow_setpoint),
                _f(self.total_demand * 100, 0),
                ", ".join(self.active_zone_names) or "none",
                _f(getattr(self.backend, "outdoor_temp", None)),
                _f(getattr(self.backend, "return_temp", None)),
                "yes" if getattr(self.backend, "flame_on", False) else "no",
            ),
        )

    async def async_start(self) -> None:
        if self._unsub_loop is not None:
            _LOGGER.debug("Central controller already started — ignoring restart")
            return
        # a stop→start on the same instance must re-arm the tick guard
        # (the stop flag is a landmine otherwise — second audit C3)
        self._stopping = False
        await self.backend.async_start()
        if self.schedule is not None:
            try:
                self.schedule.bind_zones(self.zones)
                self.schedule.async_start()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("schedule start failed", exc_info=True)
        if self.occupancy is not None:
            try:
                self.occupancy.bind_zones(self.zones)
                self.occupancy.set_schedule(self.schedule)
                self.occupancy.async_start()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("occupancy start failed", exc_info=True)
        self._unsub_loop = async_track_time_interval(
            self.hass, self._async_control_tick, timedelta(seconds=CONTROL_LOOP_SECONDS)
        )
        await self.async_control_step()
        _LOGGER.info("Central controller started (%d zones)", len(self.zones))

    async def async_stop(self) -> None:
        # Gate the control loop: a tick in flight must not issue boiler
        # commands after the controller is stopped (reload races).
        self._stopping = True
        if self._unsub_loop:
            self._unsub_loop()
            self._unsub_loop = None
        if self.schedule is not None:
            try:
                self.schedule.async_stop()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("best-effort step failed", exc_info=True)
                pass
        if self.occupancy is not None:
            try:
                self.occupancy.async_stop()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("best-effort step failed", exc_info=True)
                pass
        if getattr(self, "learner", None) is not None:
            try:
                self.learner.async_stop()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("best-effort step failed", exc_info=True)
                pass
        if self._ch_on:
            await self.backend.async_set_ch_enabled(False)
            self._ch_on = False
        await self.backend.async_stop()

    def register_zone(self, zone) -> None:
        if zone not in self.zones:
            self.zones.append(zone)
            self._sync_known_rooms()
            ensure = getattr(self.backend, "ensure_room", None)
            if callable(ensure):
                name = getattr(zone, "name", None) or "Zone"
                _t = getattr(zone, "native_current_temperature", None)
                ensure(name, _t if _t is not None else 18.0)

    def _sync_known_rooms(self) -> None:
        """Feed the learner the current room names so ghost keys from old
        corpus rows / renamed rooms can be pruned on the next retrain."""
        if getattr(self, "learner", None) is not None:
            try:
                self.learner.known_rooms = {
                    z.name for z in self.zones
                } or None
            except (AttributeError, TypeError):
                # the ghost-key prune silently never running would leave
                # stale corpus keys learning against renamed rooms
                _LOGGER.debug("learner known-rooms sync skipped",
                              exc_info=True)

    def _ha_outdoor(self) -> float | None:
        """Read optional HA outdoor sensor entity (sensor.* or weather.*)."""
        if not self.outdoor_sensor or self.hass is None:
            return None
        st = self.hass.states.get(self.outdoor_sensor)
        if st is None or st.state in ("unknown", "unavailable", "none", ""):
            return None
        # weather.* exposes temperature as an attribute
        raw = st.state
        if self.outdoor_sensor.startswith("weather."):
            raw = st.attributes.get("temperature", raw)
        try:
            v = float(raw)
        except (TypeError, ValueError):
            return None
        return v if math.isfinite(v) else None

    def outdoor_temp(self) -> float | None:
        """Boiler outdoor first; HA sensor when missing/stale; else None.

        Sets ``outdoor_source`` to ``boiler`` / ``ha`` / ``None`` for diagnostics.
        """
        be = self.backend.outdoor_temp
        age_raw = getattr(self.backend, "outdoor_age_s", None)
        try:
            age = float(age_raw) if age_raw is not None else None
        except (TypeError, ValueError):
            age = None  # MagicMock / non-numeric backends → treat as unknown

        if be is not None and (age is None or age <= self.outdoor_stale_s):
            self.outdoor_source = "boiler"
            return be
        ha = self._ha_outdoor()
        if ha is not None:
            self.outdoor_source = "ha"
            return ha
        if be is not None:
            # Stale boiler value still better than nothing for the curve.
            self.outdoor_source = "boiler_stale"
            return be
        self.outdoor_source = None
        return None

    # ------------------------------------------------------------ calibration
    def _find_zone(self, zone_name: str):
        for z in self.zones:
            if getattr(z, "name", None) == zone_name:
                return z
        return None

    # ---------------------------------------------------------- zone admin
    def forget_zone_learning(self, name: str) -> None:
        """A removed room's learned history must not resurrect later if the
        same name is re-added: purge every per-room store key now."""
        for store in (self.setbacks, self.deadtime, self.insulation):
            if store is None:
                continue
            rooms = getattr(store, "rooms", None)
            if rooms and rooms.pop(name, None) is not None:
                persist = getattr(store, "_persist", None)
                if callable(persist):
                    persist()
        if self.health is not None:
            self.health.rooms.pop(name, None)
        if getattr(self, "learner", None) is not None:
            try:
                self.learner.forget_room(name)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("best-effort step failed", exc_info=True)
                pass
        self._sync_known_rooms()

    def rename_zone_learning(self, old: str, new: str) -> None:
        """Carry every learned coefficient over when a room is renamed.

        Setback offsets, dead-time and insulation scores take days or weeks
        to mature — a rename must never throw that history away.
        """
        for store in (self.setbacks, self.deadtime, self.insulation):
            if store is None:
                continue
            rooms = getattr(store, "rooms", None)
            if rooms and old in rooms and new not in rooms:
                rooms[new] = rooms.pop(old)
            persist = getattr(store, "_persist", None)
            if callable(persist):
                persist()
        if self.deadtime is not None:
            est = self.deadtime.estimates
            if old in est and new not in est:
                est[new] = est.pop(old)
            self.deadtime._persist()
        if old in self.health.rooms and new not in self.health.rooms:
            self.health.rooms[new] = self.health.rooms.pop(old)
        if getattr(self, "learner", None) is not None:
            # The self-learning model follows the same per-room schema as
            # every other learned coefficient: it must migrate on rename,
            # never orphan the old key.
            self.learner.rename_room(old, new)
        if self.calibration.active_zone == old:
            # A session cannot survive the entity reload anyway.
            self.calibration.cancel()

    async def async_start_calibration(self, zone_name: str) -> dict:
        """Bootstrap a room's heat-rate: boost its target, time the climb.

        The boosted setpoint guarantees the room actually calls for heat;
        the calibrator measures °C/h from live sensor updates and
        finish_calibration() restores everything afterwards.
        """
        zone = self._find_zone(zone_name)
        if zone is None:
            raise ValueError(f"unknown zone '{zone_name}'")
        if self.calibration.active():
            raise RuntimeError(
                f"calibration already running for '{self.calibration.active_zone}'"
            )
        cur = getattr(zone, "native_current_temperature", None)
        if cur is None:
            cur = getattr(zone, "_current_temp", None)
        if cur is None:
            raise ValueError(f"no temperature reading for '{zone_name}' yet")

        entity_id = getattr(zone, "entity_id", None)
        if not entity_id:
            raise ValueError(f"zone '{zone_name}' has no climate entity yet")

        original = getattr(zone, "_target_temp", None)
        boosted = round(max(cur + 2.0, original or 0.0), 1)
        self._calib_restore = {
            "entity_id": entity_id,
            "temperature": original,
            "prev_hvac": str(getattr(zone, "hvac_mode", "off")),
        }
        self.calibration.start(zone_name, temp=cur)

        try:
            await self.hass.services.async_call(
                "climate",
                "set_temperature",
                {"entity_id": entity_id, "temperature": boosted},
                blocking=True,
            )
            if str(getattr(zone, "hvac_mode", "heat")) != "heat":
                await self.hass.services.async_call(
                    "climate",
                    "set_hvac_mode",
                    {"entity_id": entity_id, "hvac_mode": "heat"},
                    blocking=True,
                )
        except Exception:
            # MEDIUM (2026-12-21 re-audit): the session was armed BEFORE
            # the boost write — a failed write left a live session with no
            # boost applied: the room never calls, the session idles to
            # the 90-min timeout, and start raises "already running" until
            # then. Roll the session back so the user can retry at once.
            self.calibration.cancel()
            self._calib_restore = None
            raise
        _LOGGER.info(
            "Calibration: '%s' target %.1f → %.1f °C (from %.1f °C room temp)",
            zone_name,
            original if original is not None else -99.0,
            boosted,
            cur,
        )
        return {"ok": True, "zone": zone_name, "boosted_to": boosted}

    async def async_cancel_calibration(self) -> dict:
        res = self.calibration.cancel()
        await self._restore_after_calibration()
        return {"ok": True, **res}

    async def finish_calibration(self, result: dict) -> None:
        """Called when the calibrator closes a session (done/partial/failed)."""
        await self._restore_after_calibration()
        rate = result.get("rate_cph")
        if result.get("status") in ("done", "partial") and rate and self.setbacks:
            self.setbacks.inject_warm_rate(result["zone"], rate)

    async def _restore_after_calibration(self) -> None:
        restore = getattr(self, "_calib_restore", None)
        if not restore:
            return
        self._calib_restore = None
        try:
            if restore.get("temperature") is not None:
                await self.hass.services.async_call(
                    "climate",
                    "set_temperature",
                    {
                        "entity_id": restore["entity_id"],
                        "temperature": restore["temperature"],
                    },
                    blocking=True,
                )
            prev_hvac = restore.get("prev_hvac")
            if prev_hvac:
                await self.hass.services.async_call(
                    "climate",
                    "set_hvac_mode",
                    {
                        "entity_id": restore["entity_id"],
                        "hvac_mode": prev_hvac,
                    },
                    blocking=True,
                )
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Restoring setpoint after calibration failed")

    def _calibration_tick(self, _now: float) -> None:
        """Expire stale sessions; runs inside the control tick."""
        import time as _time

        res = self.calibration.maybe_expire(_time.time())
        if res is not None and self.hass is not None:
            self.hass.async_create_task(self.finish_calibration(res))

    async def _async_control_tick(self, _now=None) -> None:
        try:
            await self.async_control_step()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Control tick failed")

    async def async_control_step(self) -> None:
        """Run one control pass; skip if the previous pass is still running.

        The 60 s interval and ad-hoc callers (startup, diagnostics) can race;
        re-entrant passes would double-integrate gas and stampede the backend.
        """
        if self._tick_running:
            _LOGGER.debug("Control tick skipped — previous tick still running")
            return
        self._tick_running = True
        try:
            await self._async_control_step_locked()
        finally:
            self._tick_running = False

    def ha_log_add(self, room: str, msg: str) -> None:
        """One HeatAngel decision, timestamped — capped ring, UI-facing,
        and PERSISTED: the append-only file is the trace the owner asked
        for; the ring restores from its tail across restarts."""
        import time as _t

        ts = _t.time()
        self.ha_log.append({"ts": ts, "room": room, "msg": str(msg)[:300]})
        if len(self.ha_log) > 200:
            del self.ha_log[: len(self.ha_log) - 200]
        persist = getattr(self, "ha_persist", None)
        if persist is not None:
            persist.append(ts, room, msg)

    # ha_log_clear was DELETED (re-audit LOW): zero callers, and clearing
    # only the memory ring resurrected the entries on the next restart's
    # tail(200) restore — the semantics never worked.


    async def _async_control_step_locked(self) -> None:
        import time as _time

        if getattr(self, "_stopping", False):
            return
        if not getattr(self.backend, "is_bound", True):
            # No board is linked: HCC is intentionally inert. Do not command
            # anything, including switching heating off.
            self.flow_setpoint = None
            self.active_zone_names = []
            self.total_demand = 0.0
            self._ch_on = False
            return
        now = _time.monotonic()

        # Calibration sessions can time out; check on every tick.
        self._calibration_tick(now)

        # Gas accounting: integrate burner kW x dt from live telemetry.
        # Prefers modulation; falls back to flow/return ΔT when available.
        if self.gas is not None:
            try:
                self.gas.feed(
                    now=_time.time(),
                    flame_on=bool(getattr(self.backend, "flame_on", False) or False),
                    modulation=getattr(self.backend, "modulation_level", None),
                    flow_temp=getattr(self.backend, "flow_temp", None),
                    return_temp=getattr(self.backend, "return_temp", None),
                )
            except Exception:  # noqa: BLE001
                _LOGGER.exception("gas feed failed")

        # Outdoor temperature is needed by stats, the weather-compensated flow
        # target and the training row — read it once per tick (it sets the
        # diagnostic outdoor_source; repeated reads re-run backend/HA lookups).
        outdoor_raw = self.outdoor_temp()

        # Long-lived statistics: daily gas / heat-demand / outdoor buckets.
        if self.stats is not None:
            try:
                self.stats.observe(
                    outdoor=outdoor_raw,
                    total_demand=self.total_demand,
                    burner_on=bool(getattr(self.backend, "flame_on", False) or False),
                    ch_on=self._ch_on,
                    flow_setpoint=self.flow_setpoint,
                    latest_max_demand=(
                        max((z.demand_level() for z in self.zones), default=None)
                        if self.zones else None
                    ),
                )
            except Exception:  # noqa: BLE001
                _LOGGER.exception("stats observe failed")

        # Schedule / occupancy → preset (listeners do the heavy lifting;
        # tick is a safety net if entities changed while we were offline).
        if self.schedule is not None:
            try:
                self.schedule.bind_zones(self.zones)
                self.schedule.apply(force=False)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("schedule tick failed")
        if self.occupancy is not None:
            try:
                self.occupancy.bind_zones(self.zones)
                self.occupancy.set_schedule(self.schedule)
                self.occupancy.apply(force=False)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("occupancy tick failed")
        # Wind trim: bounded infiltration correction on what the curve (and
        # load-based helpers) see. Raw outdoor stays for display/logging.
        try:
            self.windtrim.refresh()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("wind trim refresh failed")
        outdoor = self.windtrim.effective(outdoor_raw)
        self.wind_trim_c = self.windtrim.trim_c
        # the RAW reading (pre-wind-trim, pre-fallback) for the curve chart:
        # the chart's outdoor point must not impersonate a sensor reading
        # when the value is trimmed or the 0.0 fallback (re-audit).
        self._raw_outdoor = outdoor_raw
        # Per-tick zone snapshot: wants_heat / demand / effective setpoint /
        # current temperature are recomputed repeatedly in the flow path below
        # (each redundant call re-runs _update_preheat and the setback learner).
        # Compute once and reuse for this tick's demand/flow work.
        snap = {}
        import time as _hist_t
        _hist_now = _hist_t.time()
        for z in self.zones:
            # HIGH-3 (2026-12-21 re-audit): ONE zone raising used to kill
            # the WHOLE tick — CH/flow/health/dispatch froze for every
            # room, the diagnosis buried in the HA log and the ring deaf.
            # A failing zone drops out of the snapshot for this tick and
            # the failure lands in HeatAngel BY NAME.
            try:
                if z.wants_heat() and not z.paused():
                    # LOW (re-audit): `or` treats a genuine 0.0 °C reading
                    # (frost) as missing — explicit None checks.
                    cur = getattr(z, "native_current_temperature", None)
                    if cur is None:
                        cur = getattr(z, "_current_temp", None)
                    snap[z] = (True, z.demand_level(), z.effective_setpoint(), cur)
                else:
                    cur = getattr(z, "native_current_temperature", None)
                    if cur is None:
                        cur = getattr(z, "_current_temp", None)
                    snap[z] = (False, 0.0, None, cur)
            except Exception:  # noqa: BLE001
                _LOGGER.exception(
                    "zone tick failed for %s — the room drops out of this "
                    "tick's snapshot", getattr(z, "_zone_name", lambda: "?")())
                try:
                    self.ha_log_add(
                        getattr(z, "_zone_name", lambda: "?")(),
                        "zone tick failed — the room is excluded this tick "
                        "(see the HA log for the traceback)")
                except Exception:  # noqa: BLE001
                    pass
        # Per-room temperature history (the card sparkline / room chart /
        # time-on-target data): one sample per room per tick spacing.
        hist = getattr(self, "room_history", None)
        if hist is not None:
            try:
                changed = False
                for z in self.zones:
                    cur = snap[z][3]
                    if cur is not None:
                        changed = hist.observe(z.name, cur, _hist_now) or changed
                if changed:
                    hist.maybe_persist()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("room history observe failed", exc_info=True)

        # Route monitor: every room's trajectory watch, on the same tick.
        # flow_pinned lags one tick (the flow computation happens later in
        # this same tick) — a 1-cycle-old pin is fine for a 45-min signal.
        if self.route_guide and self.ai_enabled:
            # CALL the method — getattr alone handed route_tick the
            # bound METHOD object, and the seep watch's `temp > outdoor`
            # died on it: the fault finder was dead for the three
            # first-floor rooms (the ring named the TypeError)
            route_outdoor = self.outdoor_temp()
            route_pinned = (self.flow_setpoint or 0.0) >= self.max_flow - 1.0
            for z in self.zones:
                try:
                    z.route_tick(_hist_now, outdoor=route_outdoor,
                                 flow_pinned=route_pinned,
                                 flow_cap=self.max_flow)
                except Exception as exc:
                    # THE READABLE FAILURE: a route-tick abort kills the
                    # seep + landing watches for that room, silently, at
                    # debug level — the Master's overnight climb went
                    # unwitnessed behind it. The owner reads THIS ring.
                    _ha = getattr(self, "ha_log_add", None)
                    if _ha:
                        _ha(getattr(z, "_zone_name", lambda: "?")(),
                            f"the fault finder failed to run: "
                            f"{type(exc).__name__}: {exc}")
                    _LOGGER.warning("route tick failed for %s",
                                    getattr(z, "_zone_name", lambda: "?")(),
                                    exc_info=True)
        demanding = [z for z in self.zones if snap[z][0]]
        raw_demand = sum(snap[z][1] for z in demanding) if demanding else 0.0

        # Low-load duty cycle: when aggregate demand would need less than the
        # boiler's min modulation, PWM CH with long on/off slices instead of
        # letting the boiler short-cycle or overshoot at its floor. When the
        # demanding rooms have radiator sizes configured, compute required
        # modulation in kW (water temp intentionally excluded — the curve
        # already tracks it and duty only needs the load fraction).
        total_kw = 0.0
        kw_rooms = 0
        for z in demanding:
            kw = getattr(z, "radiator_kw", None)
            if isinstance(kw, (int, float)) and kw > 0:
                total_kw += float(kw) * min(1.0, (snap[z][1] or 0.0) * 3.0)
                kw_rooms += 1
        kw_mod = (
            min(100.0, total_kw / max(1.0, self.rated_power_kw) * 100.0)
            if kw_rooms and kw_rooms == len(demanding) else None
        )
        duty_want, duty_reason = self.dutycycle.apply(
            want_heat=bool(demanding),
            total_demand=raw_demand,
            now=now,
            required_mod_pct=kw_mod,
        )

        # CycleGuard owns the final CH on/off decision: min burn length +
        # adaptive rest window on top of duty-cycle / thermostat demand.
        desired_ch = duty_want
        ch_state, _reason = self.cycleguard.decide(desired_ch, self._ch_on, now)
        sent_now = False
        if ch_state != self._ch_on:
            # HIGH-2 (2026-12-21 re-audit): a tick that entered before
            # async_stop kept commanding the boiler AFTER the stop sent
            # CH off — re-check before EVERY backend write.
            if self._stopping:
                return
            await self.backend.async_set_ch_enabled(ch_state)
            self.cycleguard.record(ch_state, now)
            self._ch_on = ch_state
            self._last_ch_cmd = now
            self._ch_mismatch = 0
            sent_now = True
            if ch_state:
                why = _reason if _reason != "start" else duty_reason
                _LOGGER.info("CH on (%s)", why)
                self.debug_log(
                    "boiler",
                    "CH ON (%s) — zones %s → flow %s°C"
                    % (
                        why,
                        ", ".join(self.active_zone_names) or "n/a",
                        f"{self.flow_setpoint:.1f}"
                        if isinstance(self.flow_setpoint, (int, float))
                        else "n/a",
                    ),
                )
                # Dead-time stopwatches: rooms demanding at this instant are
                # timed until their temperature starts to move.
                if self.deadtime is not None:
                    import time as _time

                    temps = {}
                    for z in demanding:
                        t = snap[z][3]
                        if t is not None:
                            temps[z.name] = t
                    self.deadtime.arm(
                        [z.name for z in demanding],
                        ts=_time.time(),
                        temps=temps,
                    )
            else:
                why = _reason if _reason != "stop" else duty_reason
                _LOGGER.info("CH off (%s)", why)
                self.debug_log("boiler", f"CH OFF ({why})")
                if self.deadtime is not None:
                    self.deadtime.disarm_all()

        # Reconcile commanded CH state against the boiler's own CH-active
        # telemetry (plant ground truth). Two consecutive disagreeing ticks
        # ⇒ re-deliver the command; additionally re-assert the commanded
        # state every few minutes as a cheap heartbeat. This heals the
        # lost-CH-after-board-reboot desync (heating demand with a cold
        # boiler) without touching CycleGuard's burn/rest bookkeeping.
        board_ch = getattr(self.backend, "ch_active", None)
        # Skip counting on the tick that just sent something: the plant
        # legitimately lags the command, so its stale state is not evidence.
        if not sent_now:
            if isinstance(board_ch, bool) and board_ch != self._ch_on:
                self._ch_mismatch += 1
            else:
                self._ch_mismatch = 0
        mismatch_fire = (
            self._ch_mismatch >= 2
            and now - self._last_ch_cmd >= self.CH_REASSERT_MIN_S
        )
        heartbeat_fire = (
            self._ch_on and now - self._last_ch_cmd >= self.CH_HEARTBEAT_S
        )
        if mismatch_fire or heartbeat_fire:
            if mismatch_fire:
                _LOGGER.info(
                    "Re-asserting CH %s — boiler reports ch_active=%s"
                    " (command lost after reboot/reconnect?)",
                    "on" if self._ch_on else "off",
                    board_ch,
                )
            else:
                _LOGGER.debug("CH heartbeat re-assert (%s)", self._ch_on)
            await self.backend.async_set_ch_enabled(self._ch_on)
            # The board also loses the flow setpoint on reboot (commands are
            # non-retained); the HA-side dedup cache stays warm and would
            # otherwise suppress the re-send. Force it through with the CH.
            if self._ch_on and self.flow_setpoint is not None:
                if self._stopping:
                    return
                await self.backend.async_set_flow_setpoint(
                    self.flow_setpoint, force=True
                )
            self._last_ch_cmd = now
            self._ch_mismatch = 0

        self.total_demand = raw_demand

        # Proactive warnings run on EVERY tick (own 60 s throttle): the
        # situations they describe — a window dumped open, a sensor gone
        # dark — REMOVE the demand, so gating them behind the demand
        # branch meant the engine never ran exactly when it mattered
        # (2026-12 audit H4).
        if self.warnings is not None:
            try:
                await self.warnings.check(self)
                # HeatAngel mirrors the warning engine into its console —
                # the whole app's health speaks in one window.
                act = getattr(self.warnings, "active", None) or []
                seen = set()
                for w in act:
                    key = w.get("key") or w.get("title") or ""
                    if not key:
                        continue
                    seen.add(key)
                    if key not in self._ha_warn_seen:
                        self._ha_warn_seen.add(key)
                        self.ha_log_add("app", f"warning: {w.get('title', key)}")
                for k in list(self._ha_warn_seen):
                    if k not in seen:
                        self._ha_warn_seen.discard(k)
                        self.ha_log_add("app", f"warning cleared: {k}")
            except Exception:  # noqa: BLE001
                _LOGGER.debug("warnings check failed", exc_info=True)

        # The HCS link: a connected board going dark is the app's own
        # emergency — HeatAngel logs it entering and leaving.
        try:
            link = "up"
            backend = getattr(self, "backend", None)
            if backend is not None and not self._system_healthy_for_auto():
                link = "down"
            if link != self._ha_link_state:
                self.ha_log_add(
                    "app",
                    "HCS board link " + ("restored" if link == "up"
                                         else "LOST — boiler control inert"),
                )
                self._ha_link_state = link
        except Exception:  # noqa: BLE001
            _LOGGER.debug("best-effort step failed", exc_info=True)
            pass

        if not ch_state and not self._ch_on:
            # Fully at rest: no demand honoured this tick.
            if not demanding or not duty_want:
                self.flow_setpoint = None
                self.active_zone_names = []
            else:
                # MEDIUM (2026-12-21 re-audit): a CycleGuard rest window
                # with LIVE demand kept the PREVIOUS tick's zone names on
                # the home card while nothing was commanded — cached value
                # posing as live state. The names are current even at rest.
                self.active_zone_names = [z.name for z in demanding]
        elif demanding and ch_state:
            # Burner allowed to fire and zones want heat: compute the flow
            # target. (If demand vanished mid-min-on-floor we deliberately
            # keep the previous setpoint: the burner finishes its short
            # minimum burn at low fire while TRVs throttle.)
            # Floor rooms must not drive the radiator flow curve: their loops
            # are capped at UNDERFLOOR_MAX_FLOW_DEFAULT (50 C) and a 58 C
            # radiator demand would trip the
            # floor flow cap over and over while the boiler stays hot. Use the
            # non-floor setpoints when any exist; a floor-only house demands at
            # the 45 C loop cap instead.
            non_floor = [
                z for z in demanding
                if getattr(z, "heater_control", "smart") != "floor"
            ]
            if non_floor:
                max_setpoint = max(snap[z][2] for z in non_floor)
            else:
                max_setpoint = UNDERFLOOR_MAX_FLOW_DEFAULT
            if outdoor is None:
                # Hold the last real outdoor. Substituting 0 °C made the
                # curve jump to full load every time a reading blipped,
                # which is what the card showed as "stopped working".
                outdoor = getattr(self, "_last_outdoor", None)
                if outdoor is None:
                    if not self._warned_no_outdoor:
                        _LOGGER.warning(
                            "No outdoor temperature available (boiler and HA "
                            "sensor both missing/stale) — using %.1f °C "
                            "fallback; flow will be approximate until a "
                            "source returns",
                            NO_OUTDOOR_FALLBACK_C,
                        )
                        self._warned_no_outdoor = True
                    outdoor = NO_OUTDOOR_FALLBACK_C
            else:
                self._last_outdoor = outdoor
                self._warned_no_outdoor = False
            # The board learns the boiler's real CH ceiling from TSet
            # write-ACK echoes and publishes it as tset_cap. Planning and
            # display stay within it (flow_max_eff) — but the value on the
            # wire deliberately does NOT: the board clamps every write to
            # the cap and re-probes above it every ~5 min, so a stale cap
            # self-heals as soon as the boiler accepts a higher setpoint.
            # Clamping here as well dead-ends the probe — the board only
            # ever sees requests at/below the cap and no echo can clear it
            # (2026-11-14 field evidence: ID-49 boiler bound 80 °C, hub and
            # board pinned at 55 for days while rooms starved).
            cap = getattr(self.backend, "tset_cap", None)
            flow_max_eff = self.max_flow
            if cap is not None and float(cap) >= self.min_flow:
                flow_max_eff = min(self.max_flow, float(cap))
            self.flow_max_eff = flow_max_eff
            # the condense freshness marker: cleared here, set True only
            # if the demand branch (condense_pull) runs below
            self._condense_fresh = False
            base_flow = flow_for_outdoor(
                max_setpoint,
                outdoor,
                self.curve_coeff,
                self.min_flow,
                self.max_flow,
                self.design_outdoor,
            )
            # Floor rooms don't drive the radiator flow curve — their loop
            # is capped at UNDERFLOOR_MAX_FLOW_DEFAULT (50 °C) and a 48 °C
            # radiator demand would fight it.
            worst_pid_extra = max(
                (z.pid_flow_contribution() for z in demanding
                 if getattr(z, "heater_control", "smart") != "floor"),
                default=0.0,
            )
            target_flow = clamp(base_flow + worst_pid_extra, self.min_flow, self.max_flow)

            # THE DEMAND-AWARE FLOW (the owner's request, redesigned
            # after their question exposed the dilution flaw): TWO regimes.
            # (a) A room calls above the curve — its PID raises the extra:
            #     the flow delivers the FULL call, no trim. The room's
            #     own controller is the struggle detector; the flow must
            #     never dilute a room's call for heat.
            # (b) Every room is within reach (no PID call): the
            #     maintenance trim — the flow sinks toward the minimum as
            #     the worst deficit shrinks, dropping the return into
            #     condensing mode. Re-evaluated every tick.
            worst_pid_call = worst_pid_extra > 0.5
            if worst_pid_call:
                self._demand_trim_c = 0.0
            else:
                worst_def_demand = max(
                    (snap[z][2] - snap[z][3] for z in demanding
                     if getattr(z, "heater_control", "smart") != "floor"
                     and snap[z][3] is not None),
                    default=None)
                if worst_def_demand is not None:
                    design_def = 3.0
                    frac = max(0.0, min(1.0,
                                        worst_def_demand / design_def))
                    curve_part = target_flow   # already clamped ≥ min_flow
                    demand_flow = (self.min_flow
                                   + (curve_part - self.min_flow) * frac)
                    if demand_flow < target_flow:
                        self._demand_trim_c = round(
                            target_flow - demand_flow, 2)
                        target_flow = round(demand_flow, 1)

            # Curve chart ring (panel Diagnostics): 1 point per 5th tick.
            # The re-audit: the stored "o" was the EFFECTIVE (wind-trimmed
            # or fallback 0.0) outdoor — indistinguishable from a real
            # sensor reading on the chart. Store the raw reading and the
            # trim separately so the chart tells the truth.
            self._curve_i += 1
            if self._curve_i % 5 == 0:
                self._curve_ring.append({
                    "t": int(_time_mod.time()),
                    "o": round(self._raw_outdoor if self._raw_outdoor is not None
                               else outdoor, 2),
                    "wt": round(outdoor - (self._raw_outdoor if self._raw_outdoor is not None
                                           else outdoor), 2),
                    "f": round(target_flow, 1),
                    "s": round(max_setpoint, 1),
                })

            # Condensing pull-down: if return water is above dew-point, shave
            # flow so the boiler can stay in condensing mode (comfort first).
            # The floor rooms are EXCLUDED (mirroring the curve/PID/trim
            # exclusions): a capped floor loop sitting short means "loop
            # throttled", not "needs hotter water" — including it pinned
            # the house at full flow and the pull-down never engaged.
            worst_def = None
            for z in demanding:
                if getattr(z, "heater_control", "") == "floor":
                    continue
                cur = snap[z][3]
                if cur is not None:
                    d = snap[z][2] - cur
                    worst_def = d if worst_def is None else max(worst_def, d)
            ret = getattr(self.backend, "return_temp", None)
            if ret is None and not self._warned_no_return:
                # Condensing pull-down + auto-flow-cap both need the return
                # temperature. Without it they silently no-op, so flag it once
                # so "optimising gas" is never silently off.
                _LOGGER.warning(
                    "No boiler return temperature available — condensing "
                    "pull-down and auto-flow-cap are inactive until the HCS "
                    "board publishes return_temp"
                )
                self._warned_no_return = True
            elif ret is not None:
                self._warned_no_return = False
            # the DHW state: when the boiler diverts to domestic hot
            # water, the return reading is the DHW circuit's — the
            # condensing pull must not use it to shave the CH flow.
            dhw_on = False
            try:
                for eid in self.hass.states.async_entity_ids("water_heater"):
                    s = self.hass.states.get(eid)
                    if s is not None and str(s.state or "").lower() in (
                            "on", "heat", "high", "eco_on"):
                        dhw_on = True
                        break
            except Exception:
                # HIGH-1 (2026-12-21 re-audit): a silent DHW-scan failure
                # turned the DHW gate off invisibly — condense_pull then
                # acts on the plate exchanger's return as if it were CH
                # return and shaves the flow. Name it.
                _LOGGER.warning(
                    "DHW state scan failed — treating the DHW gate as OFF "
                    "this tick", exc_info=True)
                dhw_on = False
            target_flow, pull = condense_pull(
                target_flow,
                ret,
                min_flow=self.min_flow,
                worst_deficit_c=worst_def,
                dhw_active=dhw_on,
            )
            self._condense_pull_c = pull
            self._condense_active = pull > 0.05
            self._condense_fresh = True

            if self._stopping:
                return
            await self.backend.async_set_flow_setpoint(target_flow)

            self.flow_setpoint = target_flow
            self._maybe_cap_gap_tick(target_flow)
            self.active_zone_names = [z.name for z in demanding]

            # Auto-tune: feed aggregate comfort error, maybe learn a better
            # curve coefficient (gas mission: no chronic cold, no overshoot).
            # The *write* sits behind the Auto-Optimize master gate; with the
            # gate off the learner stays in observe mode and only records the
            # suggestion it would have applied.
            if self.autotune is not None:
                errs = []
                weights = []
                for z in demanding:
                    # Floor rooms are loop-capped by design: their deficit
                    # says "the loop is throttled", not "the curve is too
                    # weak". Including them ratcheted the radiator curve
                    # (and radiator gas) on every floor-heavy demand.
                    if getattr(z, "heater_control", "smart") == "floor":
                        continue
                    cur = snap[z][3]
                    if cur is not None:
                        errs.append(snap[z][2] - cur)
                        kw = getattr(z, "radiator_kw", None)
                        weights.append(float(kw) if isinstance(kw, (int, float)) and kw > 0 else 1.0)
                if errs:
                    total_w = sum(weights)
                    if total_w > 0 and total_w != len(errs):
                        mean_err = sum(e * w for e, w in zip(errs, weights)) / total_w
                    else:
                        mean_err = sum(errs) / len(errs)
                    self.autotune.observe(mean_err, True)
                    if self.auto_master and getattr(self.autotune, "enabled", False):
                        learned = self.autotune.step()
                        if learned is not None and learned != self.curve_coeff:
                            self.curve_coeff = learned
                            for z in self.zones:
                                rescale = getattr(z, "rescale_pid_for_curve", None)
                                if callable(rescale):
                                    rescale(learned)
                    else:
                        self.autotune.step(probe=True)
                else:
                    self.autotune.observe(None, False)

            _LOGGER.debug(
                "tick: outdoor=%s flow=%.1f (base %.1f + pid %.1f) zones=%s",
                f"{outdoor:.1f}" if outdoor is not None else "?",
                target_flow,
                base_flow,
                worst_pid_extra,
                self.active_zone_names,
            )

        # Health watch: a room that demands heat with a large deficit while
        # flow runs saturated is struggling (undersized/blocked radiator or
        # stuck TRV). Feed every room each tick so flags can also clear.
        flow_now = self.flow_setpoint
        flow_saturated = bool(
            self._ch_on
            and flow_now is not None
            and flow_now >= getattr(self, "flow_max_eff", self.max_flow) - FLOW_NEAR_MAX_K
        )
        for z in self.zones:
            dem = bool(z.wants_heat() and not z.paused())
            cur = getattr(z, "native_current_temperature", None)
            if cur is None:
                cur = getattr(z, "_current_temp", None)
            sp = z.effective_setpoint()
            deficit = (sp - cur) if cur is not None else None
            # TRV-head satisfaction signal for the airflow-blockage watch:
            # the internal sensor reading ~ at target while the room is not.
            trv_int = None
            try:
                trv_int = z._trv_current_temp()
            except Exception:  # noqa: BLE001
                # HIGH-1: the airflow-blockage watch loses its input
                # silently — say so (debug: per-room, per-tick cadence).
                _LOGGER.debug(
                    "%s: TRV internal temp read failed — the airflow "
                    "watch skips this tick", getattr(z, "_zone_name", lambda: "?")(),
                    exc_info=True)
                trv_int = None
            trv_near = (
                trv_int is not None and sp is not None and (
                    trv_int >= sp - 0.2
                )
            ) if sp is not None else False
            try:
                self.health.feed(
                    z.name,
                    now,
                    demanding=dem,
                    deficit_c=deficit,
                    flow_at_max=flow_saturated,
                    tick_s=CONTROL_LOOP_SECONDS,
                    outdoor=outdoor,
                    design_outdoor=self.design_outdoor,
                    trv_near_target=trv_near,
                )
            except Exception:  # noqa: BLE001
                _LOGGER.debug("health feed failed", exc_info=True)

        # ── Radiator metering + TRV balancing feed ──────────────
        # ── Valve-direct closed loop (rooms with a number valve) ─
        be_flow = getattr(self.backend, "flow_temp", None)
        be_ret = getattr(self.backend, "return_temp", None)
        healthy = self._system_healthy_for_auto()
        for z in self.zones:
            # Per-room health/learning state → HA sensor (name-matched).
            rs_map = (self.hass.data.get(DOMAIN, {}) or {}).get(
                getattr(self, "entry_id", None) or "", {}
            ).get("room_sensors", {}) or {}
            rs = rs_map.get(getattr(z, "name", None))
            if rs is not None:
                rs_fn = getattr(rs, "refresh", None)
                if callable(rs_fn):
                    try:
                        rs_fn(z)
                    except (AttributeError, TypeError):
                        # the sensor-refresh hook is per-room optional — a
                        # room without it is normal, not an error
                        _LOGGER.debug("room-sensor refresh unavailable for a room",
                                      exc_info=True)
            if getattr(z, "radiator_kw", None):
                z._radiator_kw_est = radiator_output_kw(
                    z.radiator_kw, be_flow, be_ret, z.native_current_temperature
                )
            valve = getattr(z, "_valve_pct", None)
            if valve is not None:
                below = (
                    z.native_current_temperature is not None
                    and z.effective_setpoint() - z.native_current_temperature > 0.1
                )
                z.balance.sample(valve, below)
            if (getattr(z, "floor_active", None) and callable(
                getattr(z, "floor_active")
            ) and z.floor_active()):
                # Underfloor rooms: slow, hysteresis-only loop on the loop
                # entity + optional mixer. No TRV/valve involvement.
                try:
                    await z.floor_tick(now, self.hass, outdoor)
                except Exception:  # noqa: BLE001
                    self._floor_warned_at = getattr(
                        self, "_floor_warned_at", 0.0
                    )
                    if now - self._floor_warned_at > 3600.0:
                        self._floor_warned_at = now
                        _LOGGER.warning(
                            "floor tick failed for %s", getattr(z, "name", "?"),
                            exc_info=True,
                        )
            else:
                await self._zone_dispatch_tick(z, now, healthy)

        # The owner-requested audit watch (2026-12-08): a compact evidence
        # line per watched room every 15 min into the HeatAngel log,
        # until the "Conservatory not reaching 22 / Master Bedroom not
        # dropping to 20" question is closed with 12 h of data.
        try:
            self._audit_watch_tick(now)
        except Exception:
            _LOGGER.warning("audit watch failed", exc_info=True)

        # Auto-flow-cap feed: sample the hot-return signal each tick
        # (True only when the condensing pull was actually active), and
        # trim max_flow when a whole window agrees — behind the gate.
        self._maybe_flowcap_tick(be_ret, now)

        # Training-data log: one compact snapshot per control tick (60 s).
        if self.datalogger is not None:
            try:
                self.datalogger.feed(self._training_row())
            except Exception:  # noqa: BLE001
                _LOGGER.debug("training feed failed", exc_info=True)

        # Per-house self-learning: weekly local retrain when due, plus the
        # rotating shadow log (one prediction-vs-actual per room per hour).
        if self.learner is not None:
            try:
                self._learner_tick(now)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("learner tick failed", exc_info=True)

        # Solar fallback: rooms without a lux sensor take HA's sun
        # position as a conservative proxy.
        self._solar_sun_tick()

        # Demo physics + push simulated room temps into zones.
        simulate = getattr(self.backend, "simulate_step", None)
        if callable(simulate):
            simulate(self.zones)
            get_room = getattr(self.backend, "get_room_temp", None)
            if callable(get_room):
                for zone in self.zones:
                    name = getattr(zone, "name", None)
                    if not name:
                        continue
                    temp = get_room(name)
                    if temp is not None and hasattr(zone, "on_sensor_update"):
                        zone.on_sensor_update(temp, None)

        self._debug_tick()

    def _learner_tick(self, now: float) -> None:
        """Cheap per-tick learner bookkeeping (dispatches run in executor)."""
        self.learner.tick_seen(now)
        # The weekly throttle compares epoch timestamps from trained_at —
        # the tick's monotonic clock must NOT be passed through (mixed
        # clocks made this check permanently inert).
        self.learner.maybe_train()
        # Shadow validation: one modeled room per minute — the learner keeps
        # the previous sample per room and returns the realised delta line.
        names = sorted(n for n in self.learner.model)
        if not names:
            return
        name = names[int(now // 60) % len(names)]
        z = self._find_zone(name)
        if z is None:
            return
        cur = getattr(z, "native_current_temperature", None)
        outdoor = self.outdoor_temp()
        try:
            demand = min(1.0, max(0.0, float(z.demand_level())))
        except Exception:  # noqa: BLE001
            # HIGH-1: the shadow-comparison trail for this room silently
            # stopped — name it (debug: per-room tick cadence).
            _LOGGER.debug(
                "%s: learner shadow demand read failed",
                getattr(z, "_zone_name", lambda: "?")(), exc_info=True)
            return
        if not isinstance(cur, (int, float)) or not isinstance(
            outdoor, (int, float)
        ):
            return
        line = self.learner.shadow_compare(
            name, demand, float(outdoor) - float(cur), float(cur), now
        )
        if line:
            self.debug_log("learner", line)

    def _solar_sun_tick(self) -> None:
        """Feed HA's sun elevation to rooms that have no lux sensor."""
        try:
            st = self.hass.states.get("sun.sun")
            elev = (st.attributes or {}).get("elevation") if st else None
        except (AttributeError, TypeError):
            return
        if not isinstance(elev, (int, float)):
            return
        for z in self.zones:
            if getattr(z, "_lux_sensor", None):
                continue
            solar = getattr(z, "solar", None)
            upd = getattr(solar, "update_sun", None) if solar else None
            if callable(upd):
                try:
                    upd(float(elev))
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("best-effort step failed", exc_info=True)
                    pass

    def _training_row(self) -> dict:
        """Flat, ML-friendly snapshot of the whole system for this tick."""
        from datetime import datetime, timezone

        zones_out = []
        for z in self.zones:
            cur = (
                getattr(z, "native_current_temperature", None)
                or getattr(z, "_current_temp", None)
            )
            zr = {
                "name": getattr(z, "name", None),
                "floor": getattr(z, "floor", 0),
                "heat_control": getattr(z, "heater_control", "smart"),
                "temp": cur,
                "target": getattr(z, "_target_temp", None),
                "effective_setpoint": z.effective_setpoint(),
                "preset": getattr(z, "_preset", None),
                "demand": z.demand_level(),
                "wants_heat": bool(z.wants_heat() and not z.paused()),
                "hvac_action": str(getattr(z, "hvac_action", "")),
                "window_open": bool(z.paused()),
                "health_flag": self.health.flag_for(getattr(z, "name", "")),
            }
            if self.setbacks is not None:
                st = self.setbacks.rooms.get(zr["name"])
                if st is not None:
                    zr["warm_rate"] = st.warm_ema
                    zr["cool_rate"] = st.cool_ema
            if self.deadtime is not None:
                zr["dead_time_s"] = self.deadtime.seconds_for(zr["name"])
            lead = getattr(z, "lead_time_s", None)
            if callable(lead):
                try:
                    ls = lead(to_comfort=zr.get("preset") in ("away", "eco"))
                except Exception:  # noqa: BLE001
                    ls = None
                if ls is not None:
                    zr["lead_time_s"] = round(ls, 0)
            # Supply-side truth for the learner: the valve opening the room
            # actually got and any cap clamping it. Without these columns a
            # model cannot tell "slow room" from "starved room" — the exact
            # blindness behind the 2026-11-14 diagnosis (LivingRoom pinned
            # at a 31 % cap while 2.9 ° short looked like room sluggishness).
            vpct = getattr(z, "_valve_pct", None)
            try:
                zr["valve_pct"] = round(float(vpct), 1) if vpct is not None else None
            except (TypeError, ValueError):
                zr["valve_pct"] = None
            zr["valve_cap_pct"] = None
            cap_ent = getattr(z, "_trv_position_entity", None)
            if cap_ent and str(cap_ent).startswith("number."):
                try:
                    st = self.hass.states.get(cap_ent) if self.hass else None
                    zr["valve_cap_pct"] = float(st.state) if st else None
                except (AttributeError, TypeError, ValueError):
                    zr["valve_cap_pct"] = None
            if getattr(z, "_preheat_active", False):
                zr["preheat"] = True
            if self.insulation is not None:
                sc = self.insulation.score_for(zr["name"])
                if sc is not None:
                    zr["insulation_k"] = round(sc[1], 5)
            zones_out.append(zr)

        backend = self.backend
        return {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "outdoor": self.outdoor_temp(),
            "ch_on": self._ch_on,
            "flow_setpoint": self.flow_setpoint,
            "curve_coeff": self.curve_coeff,
            "boiler": {
                "flame": bool(getattr(backend, "flame_on", False)),
                "modulation": getattr(backend, "modulation_level", None),
                "return_t": getattr(backend, "return_temp", None),
                "flow_t": getattr(backend, "flow_temp", None),
            },
            "zones": zones_out,
        }

    def curve_data(self) -> dict:
        """Operating-point ring + reference curve line for the panel chart."""
        from .heating_curve import flow_for_outdoor
        from .const import DEFAULT_PRESET_TEMPS

        ref = self._curve_ring[-1].get("s") if self._curve_ring else None
        if ref is None:
            ref = max(
                (
                    z.effective_setpoint()
                    for z in self.zones
                    # the paused() check mirrors every other curve consumer:
                    # a window-open room must not set the reference line
                    if z.wants_heat() and not z.paused()
                    and z.native_current_temperature is not None
                ),
                default=DEFAULT_PRESET_TEMPS.get("comfort", 21.0),
            )
        lo = self.design_outdoor
        hi = 25.0
        steps = 16
        line = []
        for i in range(steps + 1):
            o = lo + (hi - lo) * i / steps
            line.append({
                "o": round(o, 1),
                "f": round(flow_for_outdoor(
                    ref, o, self.curve_coeff, self.min_flow,
                    getattr(self, "flow_max_eff", self.max_flow),
                    self.design_outdoor,
                ), 2),
            })
        return {
            "params": {
                "coeff": round(self.curve_coeff, 3),
                "design": self.design_outdoor,
                "min_flow": self.min_flow,
                "max_flow": getattr(self, "flow_max_eff", self.max_flow),
                "ref_setpoint": round(float(ref), 2),
            },
            "line": line,
            "points": list(self._curve_ring),
        }

    async def _zone_dispatch_tick(self, z, now: float, healthy: bool) -> None:
        """Per-room dispatch: valve drive, TRV keeper and balance auto-cap.

        Kept as its own method so tests can exercise the WIRING — which
        branch a room actually lands in during a control tick — instead of
        invoking the auto-cap or drive methods directly (the field incident
        lived exactly in that gap: the cap writer existed, the wiring never
        reached it).

        * valve-direct or actively-failing rooms: pin + failover + drive
          own the position — the auto-cap must not fight the closed loop;
        * smart rooms with a writable valve the TRV supervises: the TRV
          owns the valve, the balance auto-cap is HCC's input here;
        * other smart rooms: the external-temperature keeper;
        * anything else with a valve reading: the auto-cap (legacy path).
        """
        valve = getattr(z, "_valve_pct", None)
        def _direct(z) -> bool:
            # LOW (re-audit): the old expression called the method TWICE
            # per zone per tick — call once.
            fn = getattr(z, "valve_direct_active", None)
            return bool(fn()) if callable(fn) else False

        def _failover(z) -> bool:
            elig = getattr(z, "valve_failover_eligible", None)
            act = getattr(z, "valve_failover_active", None)
            return bool(elig()) and bool(act()) if callable(elig) and callable(act) else False

        if (
            (_direct(z) or _failover(z))
        ):
            # Valve-driving rooms and rooms actually under stuck-valve
            # failover: pin + failover + drive own the position this
            # tick — the auto-cap must not fight the closed loop.
            try:
                await z.valve_pin_tick(now)
                # TRVZB setpoint drive: safe WITHOUT board supervision —
                # it writes a setpoint to an autonomous TRV (its own loop
                # and frost protection own the valve; HCC holds no motor,
                # no position). A board outage only blinds HCC to the
                # boiler — it never makes a TRV setpoint unsafe. Plain
                # position actuators and the board-gated machinery
                # (failover, keeper, exercise) still wait for healthy.
                if getattr(z, "_trv_closing_entity", lambda: None)() or healthy:
                    z.valve_apply(now, self.hass)
                if healthy:
                    await z.valve_failover_tick(now, self.hass)
                    await z.trv_keeper_tick(now, self.hass)
                    await z.maybe_exercise(now)
                else:
                    # Supervision lost (backend diagnostics down,
                    # device offline…): never leave a latched
                    # opening serving an unsupervised room.
                    self.hass.async_create_task(
                        z.valve_close_for_outage()
                    )
            except Exception:  # noqa: BLE001
                _LOGGER.debug("valve drive failed", exc_info=True)
        elif getattr(z, "valve_failover_eligible", lambda: False)():
            # Smart rooms with a writable valve the TRV supervises
            # (failover candidate but not failing): the TRV owns the
            # valve, so the balance auto-cap is HCC's input here —
            # cap an oversized room, release a starving one
            # (2026-11-14 field evidence: LivingRoom pinned at 31 %).
            if healthy:
                try:
                    await z.trv_keeper_tick(now, self.hass)
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("trv keeper failed", exc_info=True)
                try:
                    await self._async_maybe_autocap(z, now)
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("auto-cap failed", exc_info=True)
        elif getattr(z, "heater_control", None) == "smart" and healthy:
            # Smart rooms that are not valve-direct still need the
            # external-temperature feed. The keeper no-ops without a
            # TRV input entity.
            try:
                await z.trv_keeper_tick(now, self.hass)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("trv keeper failed", exc_info=True)
        elif valve is not None:
            try:
                await self._async_maybe_autocap(z, now)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("auto-cap failed", exc_info=True)

    async def _async_maybe_autocap(self, z, now) -> None:
        """Write the suggested opening-degree cap to an oversized
        room's TRV number entity (only when the user turned it on).

        Guards: `number.` entity assigned, oversupplied verdict with a
        suggestion, current opening above the suggestion, and at most one
        adjustment per hour per room.

        Release path: a cap written in milder weather must not starve a
        room that is now persistently cold — when the verdict is no longer
        oversupplied, the room is mostly below target across the window,
        and it is actively calling for heat, the cap is released back to
        100 %. If the radiator is truly oversized the tighten path re-caps
        it later, so the loop self-corrects in both directions instead of
        ratcheting shut (2026-11-14 field evidence: LivingRoom pinned at
        31 % while 2.9 °C short, verdict "ok", nothing ever released it).

        Additional Auto-Optimize guardrails: the master gate must be on, and
        the system must be healthy — backend connected, OpenTherm valid, and
        the HCS failsafe entity not in HOLD/ON. When unhealthy, adjust nothing.
        """
        if not (self.auto_master and self.balance_autocap):
            return
        if not self._system_healthy_for_auto():
            return
        ent = getattr(z, "_trv_position_entity", None)
        if not ent or not str(ent).startswith("number."):
            return
        rep = z.balance.report()
        state = rep.get("state")
        if state not in ("oversupplied", "ok", "undersupplied"):
            return  # still learning — touch nothing
        last = getattr(z, "_cap_last_ts", None)
        # Persisted cooldown must use wall-clock time (not the monotonic tick
        # clock) — a monotonic value survives a restart as a huge number and
        # the negative delta would disable auto-cap for days.
        if last is not None and (_time_mod.time() - last) < BALANCE_AUTOCAP_INTERVAL_S:
            return
        try:
            st = self.hass.states.get(ent)
            cur = float(st.state) if st else None
        except (AttributeError, TypeError, ValueError):
            cur = None
        if state == "oversupplied":
            cap = rep.get("suggested_cap_pct")
            if cap is None:
                return
            if cur is None or cur <= cap + 4.0:
                return  # already capped (or lower) — nothing to write
            await self._async_write_valve_cap(
                z, ent, max(float(cap), BALANCE_AUTOCAP_MIN_PCT), cur)
            return
        # Release path — never opens a valve that isn't capped, and never
        # beyond fully open.
        if (
            cur is not None
            and cur < BALANCE_CAP_RELEASE_BELOW_PCT
            and rep.get("below_share", 0.0) > BALANCE_CAP_RELEASE_BELOW_SHARE
            and str(getattr(z, "hvac_action", "")).lower() == "heating"
        ):
            await self._async_write_valve_cap(z, ent, 100, cur)

    async def _async_write_valve_cap(self, z, ent: str, cap: float, cur: float) -> None:
        """Write one opening-degree value to the TRV number entity.

        MEDIUM (2026-12-21 re-audit): blocking=False reported success and
        stamped the cooldown even when the entity was missing/unavailable —
        a write path whose failure was invisible (and logged only at
        DEBUG). One write per hour: await it, stamp only after it lands."""
        try:
            await self.hass.services.async_call(
                "number", "set_value",
                {"entity_id": ent, "value": float(cap)},
                blocking=True,
            )
        except Exception:  # noqa: BLE001
            _LOGGER.warning(
                "%s: valve cap write to %s FAILED — the cooldown is NOT "
                "armed, the next tick retries", getattr(z, "_zone_name",
                lambda: "?")(), ent, exc_info=True)
            try:
                self.ha_log_add(
                    getattr(z, "_zone_name", lambda: "?")(),
                    f"valve cap write failed ({ent}) — will retry next tick")
            except Exception:  # noqa: BLE001
                pass
            return
        try:
            z._cap_last_ts = _time_mod.time()
            try:
                z.hass.async_create_task(z._async_persist_balance())
            except AttributeError:
                pass  # z.hass is None in unit tests
            _LOGGER.info(
                "%s: balance auto-cap → TRV %s opening capped at %s%% (was %.0f%%)",
                z.name, ent, cap, cur,
            )
            self.debug_log(
                "valve-cap",
                f"{z.name}: TRV valve {ent} opening capped to {cap}% (was {cur:.0f}%)",
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("balance auto-cap write failed", exc_info=True)

    def _system_healthy_for_auto(self) -> bool:
        """True when automatic writes are safe: backend link up, OpenTherm
        valid, failsafe not in HOLD/ON. Callers treat False as 'do nothing'.
        """
        be = self.backend
        if getattr(be, "connected", None) is False:
            return False
        if getattr(be, "ot_valid", None) is False:
            return False
        # Failsafe state lives on the per-entry FailsafeSensor entity; the
        # controller reaches it through the data registry (entry id unknown
        # here, so scan the DOMAIN buckets — normally exactly one).
        try:
            for data in (self.hass.data.get(DOMAIN) or {}).values():
                fs = data.get("failsafe_sensor") if isinstance(data, dict) else None
                cur = getattr(fs, "native_value", None)
                if cur in FAILSAFE_BLOCK_STATES:
                    return False
        except (AttributeError, TypeError):
            # MEDIUM (re-audit): a broken failsafe scan degraded silently
            # to "healthy" and every auto-writer proceeded with the
            # failsafe state UNKNOWN — say so (still True: the scan is a
            # belt, its absence must not block heating).
            _LOGGER.debug("failsafe-state scan failed — treating as healthy",
                          exc_info=True)
        return True

    # ── The owner-requested audit watch (2026-12-08) ────────────────────
    AUDIT_WATCH_ROOMS = ("Conservatory", "Master Bedroom")
    AUDIT_WATCH_PERIOD_S = 900.0

    def _audit_watch_tick(self, now: float) -> None:
        """A compact evidence line per watched room, every 15 minutes,
        into the HeatAngel log — until the "Conservatory not reaching
        22 / Master Bedroom not dropping to 20" question is closed with
        12 h of data. Every field is what the chain actually holds at
        that moment; failures log, never break the tick.

        The throttle runs on WALL CLOCK: the tick's `now` is monotonic
        (it resets on every HA restart — the b22 first-tick delay) and
        the drive's write timestamp is wall clock — mixing them
        produced a throttled watch and garbage minutes.

        MEDIUM (2026-12-21 re-audit): the watch had NO close condition —
        it wrote to the ring + the JSONL forever. Self-expires after 48 h
        (4× the 12 h the docstring asks for) and logs its own closure."""
        import time as _t
        wnow = _t.time()
        started = getattr(self, "_audit_watch_started", None)
        if started is None:
            self._audit_watch_started = wnow
            started = wnow
        elif wnow - started > 48 * 3600.0:
            if not getattr(self, "_audit_watch_closed", False):
                self._audit_watch_closed = True
                _LOGGER.info("audit watch closed after 48 h of evidence")
            return
        last = getattr(self, "_audit_watch_last", None)
        if last is not None and wnow - last < self.AUDIT_WATCH_PERIOD_S:
            return
        self._audit_watch_last = wnow
        be = getattr(self, "backend", None)
        flow = getattr(be, "flow_temp", None)
        mod = getattr(be, "modulation_level", None)
        sp_cmd = getattr(self, "flow_setpoint", None)
        for z in self.zones:
            try:
                name = z._zone_name()
                if name not in self.AUDIT_WATCH_ROOMS:
                    continue
                trv = z._trv_state()
                attrs = (trv.attributes if trv is not None else {}) or {}
                op = self.hass.states.get(z._trv_opening_entity() or "")
                cl = self.hass.states.get(z._trv_closing_entity() or "")
                lw = getattr(z, "_trv_drive_last_write_ts", None)
                lw_txt = f"{(wnow - lw) / 60:.0f} min ago" if lw else "never"
                msg = (
                    f"[audit] room {z._current_temp} → dial {z.effective_setpoint()} "
                    f"| want {z._valve_pct}% | drive sp {getattr(z, '_trv_drive_sp', None)} "
                    f"(TRV holds {attrs.get('temperature')}) "
                    f"| TRV local {attrs.get('current_temperature')} {attrs.get('hvac_action')} "
                    f"| endpoints {getattr(op, 'state', '?')}/{getattr(cl, 'state', '?')} "
                    f"| ext mode {getattr(z, '_trv_drive_ext_mode', '?')} "
                    f"fed {getattr(z, '_trv_ext_fed_val', '?')} "
                    f"| boiler flow {flow} mod {mod} (app cmd {sp_cmd}) "
                    f"| last drive write {lw_txt}"
                )
                self.ha_log_add(name, msg)
            except Exception:
                _LOGGER.warning(
                    "audit watch line failed for %s",
                    getattr(z, "name", "?"), exc_info=True,
                )

    # ── Auto-flow-cap (condensing trim) ─────────────────────────────────

    def _maybe_cap_gap_tick(self, wire_flow: float | None) -> None:
        """Raise the alarm when the learned ceiling starves the house.

        The wire value ignores the cap by design, so `wire - cap` is the
        heat the boiler would deliver if the ceiling were not there. When
        that gap stays wide while the burner runs, the ceiling is stale
        (2026-11-14: 17 °C gap for days, boiler bound 80, cap 55) — raise
        one persistent notification with the one-click re-test attached.
        Heals automatically when the gap closes or the cap moves.
        """
        cap = getattr(self.backend, "tset_cap", None)
        gap = None
        if (
            cap is not None
            and wire_flow is not None
            and self._ch_on
            and self._system_healthy_for_auto()
        ):
            try:
                gap = float(wire_flow) - float(cap)
            except (TypeError, ValueError):
                gap = None
        if gap is not None and gap >= CAP_GAP_WARN_C:
            self._cap_gap_ticks += 1
            self._cap_gap_info = {
                "want_c": float(wire_flow),
                "cap_c": float(cap),
                "ticks": self._cap_gap_ticks,
            }
        elif gap is None or gap < CAP_GAP_CLEAR_C:
            self._cap_gap_ticks = 0
            if self._cap_gap_active:
                self._cap_gap_active = False
                self._cap_gap_info = {}
                self._cap_gap_dismiss()
                _LOGGER.info("Cap-gap alarm cleared (gap closed or cap moved)")
        if not self._cap_gap_active and self._cap_gap_ticks >= CAP_GAP_WARN_TICKS:
            self._cap_gap_active = True
            want = self._cap_gap_info.get("want_c", 0.0)
            capv = self._cap_gap_info.get("cap_c", 0.0)
            _LOGGER.warning(
                "Boiler ceiling gap: curve wants %.0f °C but the learned "
                "ceiling holds flow at %.0f °C for %d ticks — rooms will "
                "stay cold until the ceiling is re-tested",
                want, capv, self._cap_gap_ticks,
            )
            self.debug_log(
                "cap-gap",
                f"curve wants {want:.0f} °C, learned ceiling {capv:.0f} °C "
                f"for {self._cap_gap_ticks} ticks",
            )
            self._cap_gap_notify(want, capv)

    def _cap_gap_notify(self, want: float, cap: float) -> None:
        try:
            from homeassistant.components import persistent_notification

            persistent_notification.async_create(
                self.hass,
                f"The heating curve wants {want:.0f} °C but the boiler's "
                f"learned ceiling holds flow at {cap:.0f} °C "
                f"({self._cap_gap_ticks} ticks). Rooms will stay cold until "
                f"the ceiling is re-tested: open the Home Climate panel → "
                f"Device tab → Re-test boiler ceiling.",
                title="Home Climate Control — boiler ceiling gap",
                notification_id=f"{DOMAIN}_cap_gap",
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("cap-gap notification failed", exc_info=True)

    def _cap_gap_dismiss(self) -> None:
        try:
            from homeassistant.components import persistent_notification

            persistent_notification.async_dismiss(
                self.hass, f"{DOMAIN}_cap_gap"
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("cap-gap dismiss failed", exc_info=True)

    def _maybe_flowcap_tick(self, ret, now) -> None:
        """Sample the hot-return signal and maybe trim self.max_flow.

        The hot-return signal is sampled where condense_pull already runs,
        so this writer never issues a conflicting second opinion. Rule: over
        the last FLOWCAP_WINDOW_SAMPLES burner-ticks, ≥ FLOWCAP_SHARE were
        "return hot while the condensing pull was active" — the persistent
        signature of a too-high hardware max. With the master gate on +
        auto_flowcap + system healthy, trim FLOWCAP_STEP_C off max_flow,
        never below min_flow + FLOWCAP_FLOOR_MARGIN_C, ≥ FLOWCAP_INTERVAL_S
        between moves. With the gate off the same rule yields a
        suggestion, exposed via diagnostics("flow_cap").

        RAM-only by design: a reload restores the configured max; every move
        goes to the HA log.
        """
        if self._ch_on and ret is not None:
            # Fresh this tick: condense_pull ran in the demand branch.
            # MEDIUM (re-audit): when demand vanished mid-burn the flag
            # still held the PREVIOUS tick's value — a mixed-tick sample
            # in the window. `_condense_fresh` is True only in the tick
            # that ran the demand branch; sample only then.
            if self._condense_fresh:
                self._flowcap_res.append(self._condense_active)
        else:
            self._flowcap_res.clear()

        n = len(self._flowcap_res)
        if n < FLOWCAP_WINDOW_SAMPLES:
            self._flowcap_suggestion = None
            return
        share = sum(self._flowcap_res) / n
        if share < FLOWCAP_SHARE:
            self._flowcap_suggestion = None
            return
        floor = self.min_flow + FLOWCAP_FLOOR_MARGIN_C
        desired = round(max(floor, self.max_flow - FLOWCAP_STEP_C), 1)
        if desired >= self.max_flow - 0.5:
            self._flowcap_suggestion = None  # already at floor
            self._flowcap_last_ts = _as_unix(now)
            return
        if self.auto_master and self.auto_flowcap:
            last = self._flowcap_last_ts
            if last is None or (_as_unix(now) - last) >= FLOWCAP_INTERVAL_S:
                if self._system_healthy_for_auto():
                    _LOGGER.info(
                        "Auto-Optimize flow cap: trim max %.1f → %.1f °C "
                        "(hot return in %.0f%% of a %d-tick window)",
                        self.max_flow, desired, share * 100,
                        FLOWCAP_WINDOW_SAMPLES,
                    )
                    self.max_flow = desired
                    self._flowcap_last_ts = _as_unix(now)
                    self._flowcap_res.clear()
                self._flowcap_suggestion = None
        else:
            self._flowcap_suggestion = {
                "suggested_max": desired, "share": round(share, 2),
            }

    def diagnostics(self) -> dict:
        data = {
            "flow_setpoint": self.flow_setpoint,
            "total_demand": round(self.total_demand, 2),
            "active_zones": self.active_zone_names,
            "curve_coeff": self.curve_coeff,
            "design_outdoor": self.design_outdoor,
            "min_flow": self.min_flow,
            "max_flow": self.max_flow,
        }
        cap = getattr(self.backend, "tset_cap", None)
        if cap is not None:
            data["tset_cap"] = float(cap)
        ot_map = getattr(self.backend, "ot_map", None)
        if ot_map:
            data["ot_map"] = dict(ot_map)
        if self._cap_gap_active:
            data["cap_gap"] = {
                "active": True,
                "want_c": round(self._cap_gap_info.get("want_c", 0.0), 1),
                "cap_c": round(self._cap_gap_info.get("cap_c", 0.0), 1),
                "gap_c": round(
                    self._cap_gap_info.get("want_c", 0.0)
                    - self._cap_gap_info.get("cap_c", 0.0), 1),
                "since_tick_min": self._cap_gap_info.get("ticks", 0),
                "retest_min_version": RETEST_MIN_VERSION,
            }
        nodes = getattr(self.backend, "diagnostics", None)
        nodes_data: dict = {}
        if callable(nodes):
            try:
                # ONE diagnostics call per status: the second data.update()
                # below re-ran the whole backend poll for the same values
                # (second audit C4)
                nodes_data = nodes() or {}
            except Exception:  # noqa: BLE001
                # HIGH-1: a backend diagnostics failure rendered as empty
                # panel fields with nothing in the log — name it.
                _LOGGER.warning(
                    "backend diagnostics() failed — the panel's backend "
                    "fields are empty this poll", exc_info=True)
                nodes_data = {}
        data["backend_nodes"] = nodes_data
        if self.autotune is not None:
            data["autotune"] = self.autotune.as_dict()
        if self.warnings is not None:
            data["warnings"] = self.warnings.as_list()
        if self._flowcap_suggestion:
            data["flow_cap"] = {
                "suggestion": True,
                "suggested_max": self._flowcap_suggestion["suggested_max"],
                "current_max": self.max_flow,
                "share": self._flowcap_suggestion["share"],
            }
        else:
            data["flow_cap"] = {"suggestion": False}
        if self.setbacks is not None:
            data["setbacks"] = self.setbacks.as_dict()
        if self.deadtime is not None:
            data["deadtime"] = self.deadtime.as_dict()
        if self.insulation is not None:
            data["insulation"] = self.insulation.as_dict()
        if self.datalogger is not None:
            data["datalogger"] = self.datalogger.stats()
        if self.learner is not None:
            data["learner"] = {
                "trained_at": self.learner.trained_at,
                "rooms": sorted(self.learner.model),
                "room_detail": {
                    name: {
                        "n": (m or {}).get("n"),
                        "rmse": (m or {}).get("rmse"),
                    }
                    for name, m in self.learner.model.items()
                },
                "training": self.learner.training,
                "last_attempt_ts": self.learner.last_attempt or None,
                "last_error": self.learner.last_error,
                "skip_reason": self.learner.skip_reason,
                "tick_count": self.learner.tick_count,
                "scores": self.learner.shadow_scores(),
            }
        data["calibration"] = self.calibration.as_dict()
        data["health"] = self.health.as_dict()
        if self.gas is not None:
            data["gas"] = self.gas.as_dict()
        data["cycle_guard"] = self.cycleguard.as_dict()
        data["duty_cycle"] = self.dutycycle.as_dict()
        data["outdoor_source"] = self.outdoor_source
        data["outdoor_sensor"] = self.outdoor_sensor
        data["wind_trim"] = self.windtrim.as_dict()
        data["outdoor_effective"] = self.windtrim.effective(
            self.outdoor_temp()
        )
        if self.schedule is not None:
            data["schedule"] = self.schedule.as_dict()
        if self.occupancy is not None:
            data["occupancy"] = self.occupancy.as_dict()
        data["condense"] = condense_snapshot(
            return_c=getattr(self.backend, "return_temp", None),
            pull_c=self._condense_pull_c,
            active=self._condense_active,
        )
        data.update(nodes_data)  # same call, merged (was: second full poll)
        data["boiler_connected"] = getattr(self.backend, "connected", True)
        # OT bus link is separate from MQTT board reachability.
        data["ot_valid"] = getattr(self.backend, "ot_valid", None)
        data["hcs_node"] = getattr(self.backend, "active_node", None)
        return data
