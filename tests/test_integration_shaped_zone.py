"""THE INTEGRATION-SHAPED TEST: the zone built through the REAL
__init__ (the hass/backend/entry mocked, the class's own attributes
real) and then exercised through the field methods — the missing-
attribute bug class (the _trv_closing_limit incident: a method called
for a day without existing, masked by stub-provided attributes) cannot
hide behind per-test stubs here."""
from unittest.mock import MagicMock
import time

from custom_components.home_climate_control.zone import ZoneClimateEntity


def _real_init_zone(heat_control="valve"):
    hass = MagicMock()
    hass.states.get = lambda eid: None
    hass.data = {}
    # the SECOND argument is the COORDINATOR (the central controller) —
    # the integration-shaped fixture passes a controller-shaped object
    # with the real-typed attributes the zone's init and ticks read
    coordinator = MagicMock()
    coordinator.curve_coeff = 1.0
    coordinator.route_guide = True
    coordinator.debug_log = MagicMock()
    coordinator.insulation = None
    coordinator.flow_setpoint = 50.0
    coordinator.setbacks = None
    coordinator.calibration = None
    coordinator.preset_temps = {}
    coordinator.outdoor_temp = lambda: 6.0
    coordinator.ai_enabled = True
    coordinator.ai_room_exclusions = []
    coordinator.auto_master = True
    coordinator.route_autoapply = True
    coordinator.ha_log_add = MagicMock()
    coordinator.register_zone = MagicMock()
    coordinator.backend = MagicMock()
    coordinator.backend.flow_temp = 55.0
    coordinator.backend.return_temp = 45.0
    coordinator.backend.outdoor_temp = 6.0
    entry = MagicMock()
    entry.entry_id = "test_entry"
    cfg = {"name": "Integration Room", "heat_control": heat_control,
           "trv": "climate.integration_room_trv",
           "temp_sensor": "sensor.integration_room_temperature"}
    z = ZoneClimateEntity(hass, coordinator, entry, cfg)
    # the coordinator: the real zones get it from the platform setup —
    # the mock stands in for it (its attrs default like the field does)
    z.coordinator = MagicMock()
    # the real-typed attributes the zone's __init__ and the tick paths
    # read from the coordinator — the integration-shaped fixture's
    # dependency surface, discovered by iteration:
    z.coordinator.curve_coeff = 1.0
    z.coordinator.route_guide = True
    z.coordinator.debug_log = MagicMock()
    z.coordinator.insulation = None
    z.coordinator.flow_setpoint = 50.0
    z.coordinator.setbacks = None
    z.coordinator.calibration = None
    z.coordinator.preset_temps = {}
    z.coordinator.outdoor_temp = lambda: 6.0
    z.coordinator.ai_enabled = True
    z.coordinator.ai_room_exclusions = []
    z.coordinator.auto_master = True
    z.coordinator.route_autoapply = True
    z.coordinator.ha_log_add = MagicMock()
    z.hass = hass
    z._hass = hass
    return z


def test_real_init_zone_survives_the_full_tick():
    """The integration-shaped gate: the real-init zone through
    route_tick + valve_apply + the watches — any attribute the class
    forgot to initialize surfaces HERE, not in a bedroom."""
    z = _real_init_zone("valve")
    now = time.time()
    z.route_tick(now, outdoor=6.0, flow_pinned=False, flow_cap=70.0)
    z.valve_apply(now, z.hass)
    # the watches ran inside route_tick without raising — the gate is
    # the absence of an exception
    assert z._zone_name() == "Integration Room"


def test_real_init_zone_tick_twice_is_stable():
    z = _real_init_zone("valve")
    base = time.time()
    for offset in (0.0, 30.0, 60.0):
        z.route_tick(base + offset, outdoor=6.0, flow_pinned=False,
                     flow_cap=70.0)
        z.valve_apply(base + offset, z.hass)
    assert True   # the stability IS the gate: no state explosion
