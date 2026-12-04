"""WS get_meter_comparison — payload assembly (2026-12-04)."""
import asyncio
from unittest.mock import MagicMock

from custom_components.home_climate_control.const import DOMAIN


def _hass(with_meter=True, estimated=None, metered=None, calib=1.0):
    hass = MagicMock()
    hass.data = {DOMAIN: {"e1": {}}}
    entry_data = hass.data[DOMAIN]["e1"]
    controller = MagicMock()
    controller.gas.calibration = calib
    stats = MagicMock()
    stats.days_list = MagicMock(return_value=[
        {"day": d, "gas_kwh": v} for d, v in (estimated or {}).items()
    ])
    controller.stats = stats
    entry_data["controller"] = controller
    if with_meter:
        from custom_components.home_climate_control.gascal import (
            GasMeterComparator,
        )
        cmp_ = GasMeterComparator(None)
        for day, v in (metered or {}).items():
            cmp_.history[day] = v
        entry_data["meter_comparator"] = cmp_
    return hass


def test_without_meter_sensor_marks_unavailable():
    from custom_components.home_climate_control import websocket_api as ws

    hass = _hass(with_meter=False)
    conn = MagicMock()
    asyncio.run(ws.ws_get_meter_comparison(
        hass, conn, {"id": 1, "type": "home_climate_control/get_meter_comparison"}))
    res = conn.send_result.call_args.args[1]
    assert res["available"] is False


def test_comparison_assembles_days_and_suggestion():
    from custom_components.home_climate_control import websocket_api as ws

    estimated = {f"2026-12-{i:02d}": 100.0 for i in range(1, 7)}
    # metered last-readings history: cumulative, 80/day except one odd day
    history = {"2026-11-30": 1000.0}
    running = 1000.0
    for i in range(1, 7):
        running += 80.0 if i != 6 else 160.0
        history[f"2026-12-{i:02d}"] = running
    hass = _hass(estimated=estimated, metered=history, calib=1.0)
    conn = MagicMock()
    asyncio.run(ws.ws_get_meter_comparison(
        hass, conn, {"id": 1, "type": "home_climate_control/get_meter_comparison"}))
    res = conn.send_result.call_args.args[1]
    assert res["available"] is True
    assert res["enough_data"] is True
    assert res["suggested"] == 0.8
    assert res["current_calibration"] == 1.0
    day1 = [d for d in res["days"] if d["day"] == "2026-12-01"][0]
    assert day1["estimated"] == 100.0 and day1["metered"] == 80.0
    assert day1["ratio"] == 0.8
