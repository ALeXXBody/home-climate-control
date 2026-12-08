"""Gates for the seep detector (the Master Bedroom climb signature)."""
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
    z.effective_setpoint = lambda: 20.0   # the dial: the schedule machine stays out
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


def test_seep_signature_pulls_the_sweep_in():
    z = _zone_now(20.8)
    z._seep_start = (0.0, 20.2)        # +0.6 K over 50 min while satisfied
    z.route_tick(3000.0)               # route_tick's tail runs the watch
    assert z._valve_last_exercise == 0.0, "the sweep must be scheduled now"
    assert z._seep_sweep_ts == 3000.0
    log = z.coordinator.ha_log_add.call_args.args[1]
    assert "passing heat" in log and "0.6" in log


def test_seep_resets_when_the_room_calls():
    z = _zone_now(20.2, wants=True)
    z._seep_start = (0.0, 20.2)
    z.route_tick(3000.0)
    assert z._seep_start is None, "a calling room is not seep"
    z.coordinator.ha_log_add.assert_not_called()


def test_seep_needs_a_heat_call_in_the_house():
    z = _zone_now(20.8, flow=None)     # nothing circulates → not seep
    z._seep_start = (0.0, 20.2)
    z.route_tick(3000.0)
    assert z._seep_start is None
    z.coordinator.ha_log_add.assert_not_called()


def test_seep_escalates_instead_of_repeating_after_a_failed_sweep():
    z = _zone_now(21.1)
    z._seep_start = (0.0, 20.5)        # +0.6 again…
    z._seep_sweep_ts = 2000.0          # …22 min after a sweep that failed
    z.route_tick(3600.0)               # now − sweep_ts = 1600 s < 48 h
    assert z._valve_last_exercise == 12345.0, \
        "never re-sweep inside the cooldown — batteries over a lost cause"
    log = z.coordinator.ha_log_add.call_args.args[1]
    assert "physical service" in log
