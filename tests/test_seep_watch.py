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
    z._trv_opening_limit = lambda: 100.0
    z._trv_closing_limit = lambda: 100.0
    z._coast_deg = 0.0
    z._coast_pushed_sp = None
    z.hass = MagicMock()
    return z


DAY = 86400.0


def test_seep_signature_pulls_the_sweep_in():
    z = _zone_now(20.8)
    z._seep_start = (0.0, 20.2)        # +0.6 K over 50 min while satisfied
    z.route_tick(3000.0)
    assert z._valve_last_exercise == 0.0, "the sweep must be scheduled now"
    assert z._seep_sweeps_today == 1
    log = z.coordinator.ha_log_add.call_args.args[1]
    assert "passing heat" in log and "0.6" in log and "1/4" in log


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


def test_seep_needs_a_heat_call_in_the_house():
    z = _zone_now(20.8, flow=None)
    z._seep_start = (0.0, 20.2)
    z.route_tick(3000.0)
    assert z._seep_start is None
    z.coordinator.ha_log_add.assert_not_called()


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
