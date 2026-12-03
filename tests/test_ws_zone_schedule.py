"""WS set_zone_schedule: validation, overlap rejection, options+reload."""
import asyncio
from unittest.mock import AsyncMock, MagicMock

from custom_components.home_climate_control.const import CONF_ZONES, DOMAIN

DAY_WIN = {"days": [0, 1, 2, 3, 4], "start": "07:00", "end": "22:00", "temp": 21.5}
NIGHT_WIN = {"days": [0, 1, 2, 3, 4], "start": "22:00", "end": "06:00", "temp": 18.5}


def _hass(zones):
    hass = MagicMock()
    entry = MagicMock()
    entry.entry_id = "e1"
    entry.options = {CONF_ZONES: [dict(z) for z in zones]}
    hass.data = {DOMAIN: {}}
    hass.config_entries.async_get_entry = lambda eid: entry
    hass.config_entries.async_entries = MagicMock(return_value=[entry])
    hass.config_entries.async_update_entry = MagicMock()
    hass.config_entries.async_reload = AsyncMock()
    return hass, entry


def _conn():
    c = MagicMock()
    return c


def _msg(schedule, zone="Office"):
    return {"id": 1, "type": "home_climate_control/set_zone_schedule",
            "zone": zone, "schedule": schedule}


def test_save_writes_options_and_reloads():
    from custom_components.home_climate_control import websocket_api as ws

    hass, entry = _hass([{"name": "Office"}])
    conn = _conn()
    asyncio.run(ws.ws_set_zone_schedule(hass, conn, _msg([dict(DAY_WIN)])))
    opts = hass.config_entries.async_update_entry.call_args.kwargs["options"]
    assert opts[CONF_ZONES][0]["schedule"] == [{**DAY_WIN, "temp": 21.5}]
    assert hass.config_entries.async_reload.await_count == 1
    assert conn.send_result.called


def test_empty_schedule_clears_the_program():
    from custom_components.home_climate_control import websocket_api as ws

    hass, entry = _hass([{"name": "Office", "schedule": [dict(DAY_WIN)]}])
    conn = _conn()
    asyncio.run(ws.ws_set_zone_schedule(hass, conn, _msg([])))
    opts = hass.config_entries.async_update_entry.call_args.kwargs["options"]
    assert "schedule" not in opts[CONF_ZONES][0]


def test_overlapping_windows_rejected():
    from custom_components.home_climate_control import websocket_api as ws

    hass, _ = _hass([{"name": "Office"}])
    conn = _conn()
    late = {"days": [0, 1, 2, 3, 4], "start": "21:00", "end": "23:00", "temp": 20.0}
    asyncio.run(ws.ws_set_zone_schedule(
        hass, conn, _msg([dict(DAY_WIN), late])))  # 21:00-22:00 overlaps the day window
    assert conn.send_error.called
    assert not hass.config_entries.async_update_entry.called


def test_all_garbage_rejected():
    from custom_components.home_climate_control import websocket_api as ws

    hass, _ = _hass([{"name": "Office"}])
    conn = _conn()
    asyncio.run(ws.ws_set_zone_schedule(
        hass, conn, _msg([{"days": "mon", "start": "x"}])))
    assert conn.send_error.called


def test_unknown_room_rejected():
    from custom_components.home_climate_control import websocket_api as ws

    hass, _ = _hass([{"name": "Office"}])
    conn = _conn()
    asyncio.run(ws.ws_set_zone_schedule(
        hass, conn, _msg([dict(DAY_WIN)], zone="Ghost")))
    err = conn.send_error.call_args
    assert err.args[1] == "not_found"
