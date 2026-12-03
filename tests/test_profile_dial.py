"""User-selected profiles drive the dial (2026-12-03 behaviour decision).

Selecting a profile writes the profile's absolute temperature into the
room's setpoint; the +/- buttons then fine-tune from there (a nudge off
the preset grid drops the profile to none via the existing align logic).
Schedule- and occupancy-applied presets deliberately do NOT move the
dial — the setback model keeps the user's base setpoint.
"""
from unittest.mock import MagicMock

from homeassistant.components.climate import HVACMode

from custom_components.home_climate_control.zone import ZoneClimateEntity


def _zone(preset="none", target=22.5, temps=None):
    hass = MagicMock()
    coord = MagicMock()
    coord.curve_coeff = 1.2
    coord.flow_setpoint = 45.0
    coord.preset_temps = temps if temps is not None else {
        "comfort": 21.0, "eco": 19.0, "away": 16.0, "boost": 23.0}
    coord.setbacks = None
    coord.calibration = None
    entry = MagicMock()
    entry.entry_id = "e1"
    z = ZoneClimateEntity(hass, coord, entry,
                          {"name": "R", "trv_climates": ["climate.r_trv"]})
    z.hass = MagicMock()
    z._hvac_mode = HVACMode.HEAT
    z._preset = preset
    z._target_temp = target
    z._current_temp = 20.0
    z.async_write_ha_state = MagicMock()
    z._push_setpoint_to_trv = MagicMock()
    z._push_setpoint_to_trv = __import__("asyncio").coroutine if False else None
    import asyncio
    async def _push(*a, **k):
        return None
    z._push_setpoint_to_trv = _push
    return z


def test_user_eco_moves_dial_to_preset_temp():
    z = _zone()
    asyncio = __import__("asyncio")
    asyncio.run(z.async_set_preset_mode("eco"))
    assert z._preset == "eco"
    assert z._target_temp == 19.0


def test_user_comfort_and_away_move_dial():
    z = _zone()
    asyncio = __import__("asyncio")
    asyncio.run(z.async_set_preset_mode("comfort"))
    assert z._target_temp == 21.0
    asyncio.run(z.async_set_preset_mode("away"))
    assert z._target_temp == 16.0


def test_user_none_leaves_dial():
    z = _zone(preset="eco", target=19.0)
    asyncio = __import__("asyncio")
    asyncio.run(z.async_set_preset_mode("none"))
    assert z._preset == "none"
    assert z._target_temp == 19.0


def test_schedule_preset_does_not_move_dial():
    z = _zone(target=22.5)
    assert z.apply_schedule_preset("eco") is True
    assert z._preset == "eco"
    assert z._target_temp == 22.5   # setback model: dial untouched


def test_plus_override_drops_preset_to_none():
    """Eco selected (dial 19); user presses + to 19.5 — off the preset
    grid, so the profile drops and the manual target rules."""
    z = _zone(preset="eco", target=19.0)
    asyncio = __import__("asyncio")
    asyncio.run(z.async_set_temperature(**{"temperature": 19.5}))
    assert z._target_temp == 19.5
    assert z._preset == "none"


def test_dial_on_preset_grid_reselects_profile():
    """Eco active; user dials 21.0 — exactly the comfort temp, so the
    comfort profile auto-selects."""
    z = _zone(preset="eco", target=19.0)
    asyncio = __import__("asyncio")
    asyncio.run(z.async_set_temperature(**{"temperature": 21.0}))
    assert z._target_temp == 21.0
    assert z._preset == "comfort"
