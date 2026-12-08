"""AUDIT: does route_tick produce the travel card for a valve room?"""
import pytest
from unittest.mock import MagicMock
from custom_components.home_climate_control.zone import ZoneClimateEntity


def _valve_zone():
    z = ZoneClimateEntity.__new__(ZoneClimateEntity)
    z.coordinator = MagicMock()
    z.coordinator.route_guide = True
    z.coordinator.debug_log = MagicMock()
    from custom_components.home_climate_control.route_monitor import RouteMonitor
    z._route = RouteMonitor("Office")
    z._route_guidance = []
    # attributes __init__ sets on real zones (route_tick's reach)
    z._valve_pct = None
    z._opening_checked = False
    z._closing_entity = None
    z._closing_checked = False
    z._last_pushed_sp = None
    z._temp_sensor = "sensor.office_sensor_temperature"
    z._humidity_sensor = None
    z._preset = "none"
    z._preset_source = "user"
    z._balance_samples_to_save = 0
    z._preheat_active = False
    z._ha_logged = set()
    z.heater_control = "valve"
    z._trv_entity = "climate.office_trv"
    z._trv_position_entity = "number.office_trv_valve_opening_degree"
    z._trv_climates = ["climate.office_trv"]
    z._hvac_mode = "heat"
    z._window_open = False
    z.demand_level = lambda: 0.0
    z._valve_last_write = 0.0
    z._valve_pin_at = 0.0
    z._valve_exercising = False
    z._demand = 0.0
    z._zone_name = lambda: "Office"
    z.effective_setpoint = lambda: 21.0
    z._current_temp = 21.5
    z._coast_deg = 0.0
    z._coast_pushed_sp = None
    z._trv_opening_limit = lambda: 0.0
    z._trv_closing_limit = lambda: 100.0
    z.valve_direct_active = lambda: True
    z._trv_heating = lambda: False
    z.hass = MagicMock()
    z.hass.states.get = lambda eid: MagicMock(state="0", attributes={"temperature": 40.0}) \
        if "opening" in str(eid) else None
    z._hass = z.hass
    return z


def test_route_tick_produces_the_travel_card():
    z = _valve_zone()
    import time
    z.route_tick(time.time(), outdoor=6.2, flow_pinned=False, flow_cap=75)
    g = getattr(z, "_route_guidance", None) or []
    ids = [c.get("id") for c in g]
    assert "travel" in ids, f"the travel card must fire for opening=0; got {ids}"
