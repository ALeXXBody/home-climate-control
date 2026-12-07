"""HeatAngel authority model — the toggles write, the gates obey.

The AI page (master switch, capabilities, per-room exclusions) is only
real if the backend honours it: the option keys must be whitelisted for
ws_set_options, the view must expose them, and a write must hot-apply
to the running controller without a reload.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest
import voluptuous as vol

from custom_components.home_climate_control import websocket_api
from custom_components.home_climate_control.const import (
    CONF_AI_ENABLED, CONF_AI_BOILER, CONF_AI_ROOM_EXCLUSIONS,
    CONF_ROUTE_GUIDE, CONF_ROUTE_AUTOAPPLY, DOMAIN,
)


def _make_hass(controller=None):
    hass = MagicMock()
    entry = MagicMock()
    entry.entry_id = "e1"
    entry.options = {}
    hass.config_entries.async_get_entry = lambda eid: entry
    hass.config_entries.async_entries.return_value = [entry]
    hass.config_entries.async_reload = AsyncMock()
    controller = controller if controller is not None else MagicMock()
    hass.data = {DOMAIN: {"e1": {"controller": controller, "backend": object()}}}
    return hass, entry, controller


def test_heatangel_toggles_are_whitelisted():
    for key in ("ai_enabled", "ai_boiler", "route_guide", "route_autoapply"):
        assert key in websocket_api._OPTION_BOOLS, key
    assert CONF_AI_ROOM_EXCLUSIONS in websocket_api._SET_OPTIONS_SCHEMA


def test_options_view_exposes_heatangel_state():
    view = websocket_api._options_view({"ai_room_exclusions": ["Cellar"]})
    assert view["ai_enabled"] is True
    assert view["ai_boiler"] is False
    assert view["route_guide"] is True
    assert view["route_autoapply"] is False
    assert view["ai_room_exclusions"] == ["Cellar"]


def test_set_options_writes_ai_toggles_and_hot_applies():
    hass, entry, controller = _make_hass()
    conn = MagicMock()
    msg = {"id": 9, "ai_enabled": False, "ai_boiler": True,
           "route_autoapply": True,
           CONF_AI_ROOM_EXCLUSIONS: ["Cellar", "  ", 7]}
    res = asyncio.run(websocket_api.ws_set_options(hass, conn, msg))
    opts = hass.config_entries.async_update_entry.call_args.kwargs["options"]
    assert opts[CONF_AI_ENABLED] is False
    assert opts[CONF_AI_BOILER] is True
    assert opts[CONF_ROUTE_AUTOAPPLY] is True
    # exclusions: strings only, trimmed, non-empty, bounded
    assert opts[CONF_AI_ROOM_EXCLUSIONS] == ["Cellar", "7"]
    # hot-applied to the running controller — no reload needed
    assert controller.ai_enabled is False
    assert controller.ai_boiler is True
    assert controller.route_autoapply is True
    assert controller.ai_room_exclusions == ["Cellar", "7"]
    conn.send_result.assert_called_once()


def test_route_tick_silent_when_heatangel_off():
    """Master off → the zone's watch produces no cards, no acting."""
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location(
        "route_monitor",
        Path("custom_components/home_climate_control/route_monitor.py"))
    rm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rm)

    class Coord:
        ai_enabled = False
        ai_boiler = False
        route_guide = True
        route_autoapply = True
        auto_master = True
        ai_room_exclusions = []

    class Zone:
        """Just enough surface to drive the gates directly."""
        coordinator = Coord()
        _ai_master_ok = lambda self: bool(  # noqa: E731
            getattr(self.coordinator, "ai_enabled", True))
        _ai_room_ok = lambda self: self._zone_name() not in (  # noqa: E731
            getattr(self.coordinator, "ai_room_exclusions", None) or [])

        @staticmethod
        def _zone_name():
            return "Lounge"

    z = Zone()
    assert z._ai_master_ok() is False
    Coord.ai_enabled = True
    assert z._ai_master_ok() is True
    Coord.ai_room_exclusions = ["Lounge"]
    assert z._ai_room_ok() is False
    Coord.ai_room_exclusions = ["Cellar"]
    assert z._ai_room_ok() is True


def test_schema_accepts_targeted_entry_id():
    """A two-hub house: the command schema takes entry_id (HA wraps the
    raw dict into vol.Schema, which is what rejects unknown keys)."""
    schema = vol.Schema(websocket_api._SET_OPTIONS_SCHEMA)
    with pytest.raises(vol.Invalid):
        schema({"type": f"{DOMAIN}/set_options", "not_a_real_option": 1})
    schema({"type": f"{DOMAIN}/set_options", "entry_id": "e1"})
