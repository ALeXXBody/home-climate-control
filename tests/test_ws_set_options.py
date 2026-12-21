"""Editable settings via home_climate_control/set_options."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
import voluptuous as vol

from custom_components.home_climate_control import websocket_api
from custom_components.home_climate_control.const import DOMAIN


def _make_hass():
    hass = MagicMock()
    entry = MagicMock()
    entry.entry_id = "e1"
    entry.options = {"min_flow_temp": 25.0, "max_flow_temp": 75.0}
    hass.config_entries.async_get_entry = lambda eid: entry
    hass.config_entries.async_entries.return_value = []
    hass.config_entries.async_reload = AsyncMock()
    controller = MagicMock()
    hass.data = {DOMAIN: {"e1": {"controller": controller, "backend": object()}}}
    return hass, entry


def test_set_options_writes_and_returns_status():
    hass, entry = _make_hass()
    conn = MagicMock()
    msg = {"id": 5, "curve_coeff": 1.4, "wind_entity": "weather.home",
           "wind_compensation": True, "wind_max_delta": 2.5}
    res = asyncio.run(websocket_api.ws_set_options(hass, conn, msg))
    updated = hass.config_entries.async_update_entry.call_args
    assert updated.args[0] is entry
    opts = updated.kwargs["options"]
    assert opts["curve_coeff"] == 1.4
    assert opts["wind_entity"] == "weather.home"
    assert opts["wind_compensation"] is True
    assert opts["wind_max_delta"] == 2.5
    assert opts["min_flow_temp"] == 25.0  # untouched keys preserved
    hass.config_entries.async_reload.assert_awaited_once_with("e1")
    conn.send_result.assert_called_once()
    body = conn.send_result.call_args.args[1]
    assert body["ok"] is True
    assert "status" in body


def test_set_options_rejects_unknown_key():
    hass, _ = _make_hass()
    conn = MagicMock()
    asyncio.run(websocket_api.ws_set_options(
        hass, conn, {"id": 1, "nuclear_option": True}))
    conn.send_error.assert_called_once()
    assert conn.send_error.call_args.args[1] == "unknown_option"
    hass.config_entries.async_update_entry.assert_not_called()


def test_set_options_rejects_bad_entity_prefix():
    hass, _ = _make_hass()
    conn = MagicMock()
    asyncio.run(websocket_api.ws_set_options(
        hass, conn, {"id": 2, "wind_entity": "sensor.not_a_weather"}))
    conn.send_error.assert_called_once()
    assert conn.send_error.call_args.args[1] == "invalid_entity"


def test_set_options_rejects_out_of_range():
    hass, _ = _make_hass()
    conn = MagicMock()
    asyncio.run(websocket_api.ws_set_options(
        hass, conn, {"id": 3, "wind_max_delta": 99}))
    assert conn.send_error.call_args.args[1] == "invalid_value"


def test_set_options_empty_entity_clears_key():
    hass, entry = _make_hass()
    entry.options = {"wind_entity": "weather.home", "min_flow_temp": 25.0}
    conn = MagicMock()
    asyncio.run(websocket_api.ws_set_options(
        hass, conn, {"id": 4, "wind_entity": ""}))
    opts = hass.config_entries.async_update_entry.call_args.kwargs["options"]
    assert "wind_entity" not in opts


def test_set_options_min_max_validation():
    hass, _ = _make_hass()
    conn = MagicMock()
    asyncio.run(websocket_api.ws_set_options(
        hass, conn, {"id": 6, "min_flow_temp": 80, "max_flow_temp": 60}))
    assert conn.send_error.call_args.args[1] == "min_flow_above_max"


def test_options_view_in_status():
    hass, entry = _make_hass()
    entry.options = {"curve_coeff": 1.8, "wind_entity": "weather.home"}
    view = websocket_api._options_view(entry.options)
    assert view["curve_coeff"] == 1.8
    assert view["wind_compensation"] is True  # derived: entity picked, flag absent
    assert view["duty_cycle_enabled"] is True  # default
    assert view["rated_heat_input_kw"] == 24.0  # default


def test_settings_payload_passes_websocket_envelope_schema():
    """The real panel payload must pass HA's envelope validation.

    In real HA the command schema is extended with the BASE envelope
    (id + type required) before dispatch — the test mirrors that merge
    (L1: the command schema no longer re-declares id)."""
    payload = {
        "type": f"{DOMAIN}/set_options",
        "outdoor_sensor": "",
        "wind_entity": "",
        "wind_max_delta": 3,
        "id": 58,
    }
    validated = vol.Schema({
        vol.Required("id"): int,
        **websocket_api._SET_OPTIONS_SCHEMA,
    })(payload)
    assert validated["wind_max_delta"] == 3
    assert validated["outdoor_sensor"] == ""


def test_set_options_preset_temps():
    hass, entry = _make_hass()
    conn = MagicMock()
    asyncio.run(websocket_api.ws_set_options(
        hass, conn,
        {"id": 9, "preset_temps": {"comfort": 22.0, "eco": 18.5, "away": 15}}))
    opts = hass.config_entries.async_update_entry.call_args.kwargs["options"]
    assert opts["preset_temps"] == {"comfort": 22.0, "eco": 18.5, "away": 15.0}
    # controller merges with defaults for missing keys
    from custom_components.home_climate_control.const import DEFAULT_PRESET_TEMPS
    merged = {**DEFAULT_PRESET_TEMPS, **opts["preset_temps"]}
    assert merged["boost"] == 23.0


def test_set_options_preset_temps_rejects_bad():
    hass, _ = _make_hass()
    conn = MagicMock()
    asyncio.run(websocket_api.ws_set_options(
        hass, conn, {"id": 10, "preset_temps": {"night": 18}}))
    assert conn.send_error.call_args.args[1] == "invalid_value"
    asyncio.run(websocket_api.ws_set_options(
        hass, conn, {"id": 11, "preset_temps": {"eco": 99}}))
    assert conn.send_error.call_args.args[1] == "invalid_value"


def test_zone_uses_absolute_preset_temps():
    from custom_components.home_climate_control.zone import ZoneClimateEntity

    class _Coord:
        curve_coeff = 1.2
        setbacks = None
        preset_temps = {"comfort": 22.0, "eco": 18.5, "away": 15.0, "boost": 23.0}

        def register_zone(self, z): pass

    z = ZoneClimateEntity.__new__(ZoneClimateEntity)
    ZoneClimateEntity.__init__(z, MagicMock(), _Coord(), MagicMock(),
                              {"name": "R", "setpoint": 21.0})
    z.hass = None
    z._current_temp = 20.0
    # active preset = absolute target, regardless of the room's own target
    z._preset = "eco"
    assert z.effective_setpoint() == pytest.approx(18.5)
    z._preset = "comfort"
    assert z.effective_setpoint() == pytest.approx(22.0)
    # no preset → the room's own target
    z._preset = "none"
    assert z.effective_setpoint() == pytest.approx(21.0)


def test_set_options_preserves_zones():
    hass, entry = _make_hass()
    rooms = [{"name": "Office", "heat_control": "smart"}]
    entry.options = {
        "min_flow_temp": 25.0,
        "max_flow_temp": 75.0,
        "zones": rooms,
    }
    conn = MagicMock()
    asyncio.run(websocket_api.ws_set_options(
        hass, conn, {"id": 12, "auto_master": True}))
    opts = hass.config_entries.async_update_entry.call_args.kwargs["options"]
    assert opts["zones"] == rooms
    assert opts["auto_master"] is True
    hass.config_entries.async_reload.assert_not_called()


def test_set_options_auto_master_hot_applies():
    hass, entry = _make_hass()
    controller = hass.data[DOMAIN]["e1"]["controller"]
    conn = MagicMock()
    asyncio.run(websocket_api.ws_set_options(
        hass, conn, {"id": 13, "auto_master": True, "balance_autocap": True}))
    assert controller.auto_master is True
    assert controller.balance_autocap is True
    hass.config_entries.async_reload.assert_not_called()


def test_set_options_duty_cycle_hot_applies():
    hass, entry = _make_hass()
    controller = hass.data[DOMAIN]["e1"]["controller"]
    controller.dutycycle = MagicMock(enabled=False)
    conn = MagicMock()
    asyncio.run(websocket_api.ws_set_options(
        hass, conn, {"id": 15, "duty_cycle_enabled": True}))
    # The toggle must reach the actual DutyCycler, not a nonexistent attr.
    assert controller.dutycycle.enabled is True
    hass.config_entries.async_reload.assert_not_called()
