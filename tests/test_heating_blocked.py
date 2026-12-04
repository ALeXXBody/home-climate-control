"""heating_blocked_by — the structured per-room block reason (2026-12-04).

The tokens mirror wants_heat() checks in the same order: off, window,
manual, no_temperature. Floor rooms are exempt from no_temperature (the
loop is their only control mechanism). None means heating is possible.
"""
from unittest.mock import MagicMock

from homeassistant.components.climate import HVACMode

from custom_components.home_climate_control.zone import ZoneClimateEntity


def _zone(heater_control="smart"):
    hass = MagicMock()
    coord = MagicMock()
    coord.curve_coeff = 1.2
    coord.flow_setpoint = 45.0
    coord.preset_temps = {"comfort": 21.0, "eco": 19.0, "away": 16.0,
                          "boost": 23.0}
    coord.setbacks = None
    coord.calibration = None
    entry = MagicMock()
    entry.entry_id = "e1"
    z = ZoneClimateEntity(hass, coord, entry,
                          {"name": "R", "trv_climates": ["climate.r_trv"]})
    z.hass = MagicMock()
    z._hvac_mode = HVACMode.HEAT
    z._window_open = False
    z._target_temp = 21.0
    z._current_temp = 20.0
    z._temp_from_trv = False
    z._trv_state = MagicMock(return_value=None)
    z._trv_requests_heat = MagicMock(return_value=False)
    z.heater_control = heater_control or "smart"
    return z


def test_normal_room_is_not_blocked():
    z = _zone()
    assert z.heating_blocked_by() is None


def test_off_room_reports_off():
    z = _zone()
    z._hvac_mode = HVACMode.OFF
    assert z.heating_blocked_by() == "off"


def test_window_reports_window_before_manual():
    z = _zone(heater_control="manual")
    z._window_open = True
    # window outranks manual — the room is paused right now
    assert z.heating_blocked_by() == "window"


def test_manual_room_reports_manual():
    z = _zone(heater_control="manual")
    assert z.heating_blocked_by() == "manual"


def test_no_temperature_when_blind_and_trv_silent():
    z = _zone()
    z._current_temp = None
    z._temp_from_trv = False
    z._trv_requests_heat = MagicMock(return_value=False)
    assert z.heating_blocked_by() == "no_temperature"


def test_trv_requesting_heat_is_not_blocked():
    z = _zone()
    z._current_temp = None
    z._trv_requests_heat = MagicMock(return_value=True)
    assert z.heating_blocked_by() is None


def test_floor_room_without_reading_is_never_blocked():
    z = _zone(heater_control="floor")
    z._current_temp = None
    z._trv_requests_heat = MagicMock(return_value=False)
    assert z.heating_blocked_by() is None


def test_attribute_exposes_the_token():
    z = _zone()
    z._hvac_mode = HVACMode.OFF
    assert z.extra_state_attributes["heating_blocked_by"] == "off"


def test_attribute_none_when_free_to_heat():
    z = _zone()
    assert z.extra_state_attributes["heating_blocked_by"] is None
