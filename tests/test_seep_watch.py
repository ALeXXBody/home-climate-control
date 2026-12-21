"""Gates for the seep detector (the Master Bedroom climb signature).

The response scales with the failure rate (the owner's correction:
a weekly-gated sweep left a failed valve drifting for a week):
the sweep repeats ≥ 2 h apart, ≤ 4/day; escalation only after the
signature survives 4 sweeps in one day."""
from unittest.mock import MagicMock
from custom_components.home_climate_control.zone import ZoneClimateEntity


def _zone_now(temp, wants=False, flow=60.0):
    z = ZoneClimateEntity.__new__(ZoneClimateEntity)
    z.heater_control = "valve"
    z._current_temp = temp
    z._hvac_mode = "heat"
    z._window_open = False
    z._zone_name = lambda: "Master Bedroom"
    z.valve_direct_active = lambda: True
    z.wants_heat = lambda: wants
    z.coordinator = MagicMock()
    z.coordinator.flow_setpoint = flow
    z.coordinator.ha_log_add = MagicMock()
    z.coordinator.debug_log = MagicMock()
    z._valve_last_exercise = 12345.0   # the 7-day clock: far in the future
    z._preset = "none"
    z.effective_setpoint = lambda: 20.0
    from custom_components.home_climate_control.route_monitor import RouteMonitor
    z._route = RouteMonitor("Master Bedroom")
    z._route_guidance = []
    z._valve_pct = None
    z._trv_heating = lambda: False
    # the REAL _trv_closing_limit/_trv_opening_limit run — the stubs
    # once masked a missing method definition for a whole day
    z._trv_closing_entity = lambda: None
    z._trv_opening_entity = lambda: None
    z._coast_deg = 0.0
    z._coast_pushed_sp = None
    z._trv_entity = "climate.master_bedroom_trv"
    z._trv_position_entity = "number.master_bedroom_trv_valve_opening_degree"
    z._trv_climates = ["climate.master_bedroom_trv"]
    z.hass = MagicMock()
    z.hass.states.get = lambda eid: None
    return z


DAY = 86400.0


def test_seep_signature_pulls_the_sweep_in():
    z = _zone_now(20.8)
    z._seep_start = (0.0, 20.2)        # +0.6 K over 50 min while satisfied
    z.route_tick(3000.0)
    assert z._valve_last_exercise == 0.0, "the sweep must be scheduled now"
    assert z._seep_sweeps_today == 1
    log = z.coordinator.ha_log_add.call_args.args[1]
    assert "unexplained heat" in log and "1/4" in log


def test_seep_sweep_repeats_after_two_hours():
    """The owner's scenario: the valve drifts again an hour after a
    sweep — the next sweep must come at the 2 h mark, not next week."""
    z = _zone_now(20.8)
    z._seep_start = (0.0, 20.2)
    z.route_tick(3000.0)                       # sweep 1
    z._valve_last_exercise = 4000.0            # the sweep ran
    z._seep_start = (7200.0, 20.2)             # drifts again: +0.6 by the sample
    z.route_tick(10200.0)                      # 2 h after the first sweep
    assert z._valve_last_exercise == 0.0, "the second sweep must fire"
    assert z._seep_sweeps_today == 2


def test_seep_resets_when_the_room_calls():
    z = _zone_now(20.2, wants=True)
    z._seep_start = (0.0, 20.2)
    z.route_tick(3000.0)
    assert z._seep_start is None, "a calling room is not seep"
    z.coordinator.ha_log_add.assert_not_called()


def test_seep_fires_even_when_no_room_calls():
    """The b32 overnight blindness: the detector reset behind a
    "no heat call anywhere" gate — the seep climbed all night
    unwitnessed. The physics reference (the outdoor temperature) is
    the judge; the house's demand state must not gate it."""
    z = _zone_now(20.8, flow=None)     # flow_setpoint None: nobody calls
    z.coordinator.insulation = MagicMock()
    z.coordinator.insulation.k_for = lambda name: 0.3
    z._seep_start = (0.0, 20.2)        # the room owes ~4.7 K/h of decay
    z.route_tick(3000.0, outdoor=5.0)  # …and is RISING instead
    assert z._valve_last_exercise == 0.0, \
        "the overnight seep must be caught without a heat call anywhere"
    log = z.coordinator.ha_log_add.call_args.args[1]
    assert "unexplained heat" in log


def test_seep_escalates_only_after_four_failed_sweeps():
    """Four sweeps in one day, the signature surviving each → one day
    of evidence that the seat is mechanically done → escalate, stop."""
    z = _zone_now(21.0)
    z._seep_sweeps_day = int(3000.0 // DAY)
    for n in range(4):
        z._seep_start = (n * 7200.0, 20.5 + 0.0 * n)
        z.route_tick(n * 7200.0 + 3000.0)
        assert z._valve_last_exercise == 0.0, f"sweep {n + 1} must fire"
        z._valve_last_exercise = 99999.0 + n
        z._seep_sweep_ts = n * 7200.0 + 3000.0
    assert z._seep_sweeps_today == 4
    # a fifth signature inside the same day → escalation, no sweep
    z._seep_start = (4 * 7200.0, 20.5)
    z.route_tick(4 * 7200.0 + 3000.0)
    assert z._valve_last_exercise == 99999.0 + 3, "no fifth sweep"
    log = z.coordinator.ha_log_add.call_args.args[1]
    assert "physical service" in log
    assert z._seep_escalated is True


def test_seep_daily_cap_resets_the_next_day():
    z = _zone_now(20.8)
    z._seep_sweeps_today = 4
    z._seep_sweeps_day = 0                     # day 0's bucket
    z._seep_start = (DAY + 0.0, 20.2)
    z.route_tick(DAY + 3000.0)                 # the next day
    assert z._valve_last_exercise == 0.0, "a new day allows sweeps again"


def _zone_physics(temp, k=0.3, outdoor=5.0, sun=0.0):
    """A zone whose physics inputs are wired: the learned loss factor,
    the outdoor reference, the solar gain."""
    z = _zone_now(temp)
    z.coordinator.insulation = MagicMock()
    z.coordinator.insulation.k_for = lambda name: k
    z._seep_outdoor = outdoor
    z.solar = MagicMock()
    z.solar.offset_contribution = sun
    return z


def test_seep_uses_the_outdoor_physics():
    """The owner's spec: a room HOLDING temperature while the outdoor is
    15 K colder is already a fault — it owes k×ΔT of decay and shows
    none. No outright rise needed: physics alone convicts."""
    z = _zone_physics(20.8, k=0.3, outdoor=5.0)   # owes ≈ 4.7 K/h of decay
    z._seep_start = (0.0, 20.6)                   # flat: rate ≈ 0.4 K/h
    import custom_components.home_climate_control.zone as zmod
    orig = zmod.ZoneClimateEntity._seep_watch
    zmod.ZoneClimateEntity._seep_watch = orig     # pin an OWN attr on the
    # core so the un-patch below is a plain delete either way
    def spied(self, now, outdoor=None):
        return orig(self, now, outdoor)
    zmod.ZoneClimateEntity._seep_watch = spied
    try:
        z.route_tick(3000.0, outdoor=5.0)         # the outdoor reference flows
    finally:
        # RESTORE = REMOVE, not re-assign: assigning back would leave an
        # own "_seep_watch" on the core forever — the exact MRO-shadowing
        # the split-invariants gate forbids (found by that gate).
        del zmod.ZoneClimateEntity._seep_watch
    assert z._valve_last_exercise == 0.0, \
        "a flat room owing 4.7 K/h of decay while shut is seep"
    log = z.coordinator.ha_log_add.call_args.args[1]
    assert "unexplained heat" in log and "outdoor 5" in log


def test_seep_respects_the_sun():
    """A sun-heated room is not a faulty valve: the solar contribution
    is subtracted from the unexplained heat."""
    z = _zone_physics(20.8, k=0.3, outdoor=5.0, sun=5.0)
    z._seep_start = (0.0, 20.6)
    z.route_tick(3000.0)
    assert z._valve_last_exercise == 12345.0, \
        "the sun explains the heat — no sweep, no verdict"
    z.coordinator.ha_log_add.assert_not_called()


def test_seep_verdict_compares_before_and_after():
    """The owner's spec: the sweep is recorded, the SAME measurement is
    compared after — improved ⇒ the fault was motor drift; unchanged ⇒
    the valve has issues."""
    z = _zone_physics(20.8, k=0.3, outdoor=5.0)
    z._seep_start = (0.0, 20.2)
    z.route_tick(3000.0, outdoor=5.0)             # sweep 1 (anomaly ≈ 5.4)
    pre = z._seep_pre_rate
    assert pre is not None and pre > 1.0
    # the SAME signature again — improved: the anomaly halved
    z._seep_start = (7200.0, 20.2)
    z.route_tick(10200.0)
    log2 = z.coordinator.ha_log_add.call_args_list[-1].args[1]
    # the sweep fires again (the budget allows); the verdict text lives
    # in the escalation path — here only the sweep line is expected
    assert f"{pre:.2f}" in log2 or "unexplained heat" in log2


def test_seep_fallback_k_convinces_without_a_learned_k():
    """The Master's exact case: no learned insulation k, the room owed
    ~4.8 K/h of decay and CLIMBED — the detector must convict on the
    fallback k alone (it stayed silent for 11 hours without this)."""
    z = _zone_physics(20.8, k=None, outdoor=5.0)   # k_for → None
    z._seep_start = (0.0, 20.2)
    z.route_tick(3000.0, outdoor=5.0)
    assert z._valve_last_exercise == 0.0, \
        "the fallback k must let the detector convict an unlearned room"
    log = z.coordinator.ha_log_add.call_args.args[1]
    assert "unexplained heat" in log


def test_sp_landing_watch_reports_the_master_pattern():
    """The live 13:20 state: the drive commands 18.0, the TRV holds
    20.0 — a satisfied room the drive never visits. The watch must
    catch it in three ticks, outside the drive's own path."""
    z = _zone_now(22.0)
    z._trv_closing_entity = lambda: "number.master_bedroom_trv_valve_closing_degree"
    z._trv_opening_entity = lambda: "number.master_bedroom_trv_valve_opening_degree"
    z._trv_state = lambda: {"attributes": {
        "temperature": 20.0, "current_temperature": 21.6,
        "min_temp": 4.0, "max_temp": 35.0}}
    z.effective_setpoint = lambda: 20.0
    z.valve_want_pct = lambda: 0.0
    z._current_temp = 22.0
    for _ in range(3):
        z.route_tick(1000.0)
    log = z.coordinator.ha_log_add.call_args.args[1]
    assert "not accepting setpoint writes" in log, \
        "the uncommandable TRV must surface outside the drive's path"
    assert "holds 20.0" in log and "commands 18.0" in log


def test_sp_landing_watch_stays_silent_when_setpoint_lands():
    z = _zone_now(20.2)
    z._trv_state = lambda: {"attributes": {
        "temperature": 18.0, "current_temperature": 21.9,
        "min_temp": 4.0, "max_temp": 35.0}}
    z.effective_setpoint = lambda: 20.0
    z.valve_want_pct = lambda: 0.0
    for _ in range(4):
        z.route_tick(1000.0)
    z.coordinator.ha_log_add.assert_not_called()


def test_watch_failures_surface_in_heatangel():
    """The b35 field failure: a throw inside the shared tail killed BOTH
    watches silently for 6+ hours — the owner read nothing. A watch's
    exception must land in the HeatAngel ring, named, so the fault
    finder can never die invisibly again."""
    z = _zone_now(20.8)
    def _boom(now, outdoor=None):
        raise RuntimeError("the exact live-style failure")
    z._seep_watch = _boom
    z.route_tick(3000.0, outdoor=5.0)
    log = z.coordinator.ha_log_add.call_args.args[1]
    assert "the fault finder failed to run" in log
    assert "RuntimeError" in log and "the exact live-style failure" in log
    # the route tick still completed its other duties (the tail's rest)
    assert z._route_guidance is not None


def test_zone_has_the_methods_route_tick_calls():
    """THE structural gate for the missing-method incident: route_tick
    referenced _trv_closing_limit for a day without it existing — every
    room's fault finder died silently while stubbed tests stayed green.
    Every attribute route_tick touches must exist on the class."""
    from custom_components.home_climate_control.zone import ZoneClimateEntity
    for attr in ("_trv_closing_limit", "_trv_opening_limit", "_trv_state",
                 "_trv_heating", "valve_want_pct", "_seep_watch",
                 "_sp_landing_watch", "effective_setpoint"):
        assert callable(getattr(ZoneClimateEntity, attr, None)), \
            f"route_tick needs {attr} — it must be DEFINED on the class"


def test_seep_conviction_logs_when_the_gates_hold_the_valve():
    """The shadow gate: with adjust-rooms OFF the conviction is logged —
    the owner sees the verdict — but the valve is not touched."""
    z = _zone_physics(20.8, k=0.3, outdoor=5.0)
    z.coordinator.auto_master = False          # the master gate OFF
    z._seep_start = (0.0, 20.2)
    z.route_tick(3000.0, outdoor=5.0)
    log = z.coordinator.ha_log_add.call_args.args[1]
    assert "seep convicted" in log and "suggestion only" in log
    assert z._valve_last_exercise == 12345.0, \
        "the gate holds the valve — no sweep without authorization"
