"""Repairs watch — evaluator matrix + watcher registry behaviour (2026-12-04).

The evaluator is pure (plain values in, RepairSpec list out). The watcher
keeps the issue registry in step: create on appear, delete on resolve.
"""
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.home_climate_control.repairs_watch import (
    RepairsWatch,
    evaluate_repairs,
)


# ── evaluator ────────────────────────────────────────────────────────────
def test_no_issues_when_all_is_well():
    specs = evaluate_repairs(
        board_last_rx_age=10.0, board_ever_online=True, deaf_threshold_s=900.0,
        ch_on=True, outdoor_temp=5.0,
        rooms=[("R", True, None), ("M", False, "manual")],
    )
    assert specs == []


def test_board_silence_raises_an_error_issue():
    specs = evaluate_repairs(
        board_last_rx_age=1200.0, board_ever_online=True, deaf_threshold_s=900.0,
        ch_on=True, outdoor_temp=5.0, rooms=[],
    )
    assert [(s.issue_id, s.severity) for s in specs] == [
        ("board_telemetry_stalled", "error")]


def test_board_that_never_spoke_only_flags_when_heating():
    # never arrived + CH off → nothing (the board may simply be off)
    specs = evaluate_repairs(
        board_last_rx_age=None, board_ever_online=False, deaf_threshold_s=900.0,
        ch_on=False, outdoor_temp=5.0, rooms=[],
    )
    assert specs == []
    # never arrived + heating on → the loop is flying blind
    specs = evaluate_repairs(
        board_last_rx_age=None, board_ever_online=False, deaf_threshold_s=900.0,
        ch_on=True, outdoor_temp=5.0, rooms=[],
    )
    assert [s.issue_id for s in specs] == ["board_telemetry_stalled"]


def test_missing_outdoor_while_heating():
    specs = evaluate_repairs(
        board_last_rx_age=10.0, board_ever_online=True, deaf_threshold_s=900.0,
        ch_on=True, outdoor_temp=None, rooms=[],
    )
    assert [(s.issue_id, s.severity) for s in specs] == [
        ("outdoor_temperature_missing", "warning")]
    # not heating → the curve is parked, not a problem
    specs = evaluate_repairs(
        board_last_rx_age=10.0, board_ever_online=True, deaf_threshold_s=900.0,
        ch_on=False, outdoor_temp=None, rooms=[],
    )
    assert specs == []


def test_blind_room_raises_per_room_warning():
    specs = evaluate_repairs(
        board_last_rx_age=10.0, board_ever_online=True, deaf_threshold_s=900.0,
        ch_on=True, outdoor_temp=5.0,
        rooms=[("Office", True, "no_temperature"),
               ("Attic", True, "manual"),
               ("Cellar", False, "no_temperature")],
    )
    assert [(s.issue_id, s.placeholders.get("room")) for s in specs] == [
        ("room_temperature_missing_Office", "Office")]
    assert all(s.severity == "warning" for s in specs)


# ── watcher ──────────────────────────────────────────────────────────────
def _watch(board_age=10.0, outdoor=5.0, blocked=("Office", True, None)):
    c = MagicMock()
    c._ch_on = True
    c.outdoor_temp = MagicMock(return_value=outdoor)
    zone = MagicMock()
    zone.name = blocked[0]
    zone._hvac_mode = "heat" if blocked[1] else "off"
    from homeassistant.components.climate import HVACMode
    zone._hvac_mode = HVACMode.HEAT if blocked[1] else HVACMode.OFF
    zone.heater_control = "smart"
    zone.heating_blocked_by = MagicMock(return_value=blocked[2])
    c.zones = [zone]
    backend = MagicMock()
    node = MagicMock()
    node.last_rx = None if board_age is None else __import__("time").monotonic() - board_age
    node.online = True
    backend._state = MagicMock(return_value=node)
    return RepairsWatch(MagicMock(), c, backend)


def test_watcher_creates_and_then_deletes():
    w = _watch()
    with patch("custom_components.home_climate_control.repairs_watch.ir") as ir:
        ir.async_create_issue = MagicMock()
        ir.async_delete_issue = MagicMock()
        import asyncio
        asyncio.run(w.async_tick())
        assert ir.async_create_issue.call_count == 0  # all well
        assert ir.async_delete_issue.call_count == 0

    # board goes silent → issue appears
    w = _watch(board_age=2000.0)
    with patch("custom_components.home_climate_control.repairs_watch.ir") as ir:
        ir.async_create_issue = MagicMock()
        ir.async_delete_issue = MagicMock()
        import asyncio
        asyncio.run(w.async_tick())
        assert ir.async_create_issue.call_count == 1
        assert "board_telemetry_stalled" in w._active

    # board returns → issue is deleted
    w2 = _watch(board_age=5.0)
    w2._active = dict(w._active)
    with patch("custom_components.home_climate_control.repairs_watch.ir") as ir:
        ir.async_create_issue = MagicMock()
        ir.async_delete_issue = MagicMock()
        import asyncio
        asyncio.run(w2.async_tick())
        assert ir.async_delete_issue.call_count == 1
        assert w2._active == {}


def test_watcher_stop_clears_its_issues():
    w = _watch(board_age=2000.0)
    with patch("custom_components.home_climate_control.repairs_watch.ir") as ir:
        ir.async_create_issue = MagicMock()
        ir.async_delete_issue = MagicMock()
        import asyncio
        asyncio.run(w.async_tick())
        assert w._active
        asyncio.run(w.async_stop())
        assert w._active == {}
        assert ir.async_delete_issue.call_count == 1


def test_room_issue_created_and_cleared():
    w = _watch(blocked=("Garage", True, "no_temperature"))
    with patch("custom_components.home_climate_control.repairs_watch.ir") as ir:
        ir.async_create_issue = MagicMock()
        ir.async_delete_issue = MagicMock()
        import asyncio
        asyncio.run(w.async_tick())
        args, kwargs = ir.async_create_issue.call_args
        assert args[2] == "room_temperature_missing_Garage"
        assert kwargs["translation_key"] == "room_temperature_missing"
        assert kwargs["translation_placeholders"] == {"room": "Garage"}
        # room recovers
        w2 = _watch(blocked=("Garage", True, None))
        w2._active = dict(w._active)
        asyncio.run(w2.async_tick())
        assert ir.async_delete_issue.call_count == 1


def _watch_full(diag_state=None, fault_text=None, pressure=None):
    """Watcher whose node state carries the boiler-health fields."""
    w = _watch()
    node = w._backend._state()
    node.diag_state = diag_state
    node.fault_text = fault_text
    node.pressure = pressure
    w._hass.async_create_task = lambda coro: coro.close()  # no warnings
    return w


def test_active_boiler_fault_raises_error_issue():
    w = _watch_full(diag_state="fault",
                    fault_text="low water pressure; boiler diagnostic code 42")
    with patch("custom_components.home_climate_control.repairs_watch.ir") as ir:
        ir.async_create_issue = MagicMock()
        ir.async_delete_issue = MagicMock()
        import asyncio
        asyncio.run(w.async_tick())
        ids = [c.args[2] for c in ir.async_create_issue.call_args_list]
        assert "boiler_fault_active" in ids
        spec = [c for c in ir.async_create_issue.call_args_list
                if c.args[2] == "boiler_fault_active"][0]
        assert spec.kwargs["translation_placeholders"]["detail"] == \
            "low water pressure; boiler diagnostic code 42"
    # verdict "ok" clears it
    w2 = _watch_full(diag_state="ok", fault_text=None)
    w2._active = dict(w._active)
    w2._pressure = w._pressure
    with patch("custom_components.home_climate_control.repairs_watch.ir") as ir:
        ir.async_create_issue = MagicMock()
        ir.async_delete_issue = MagicMock()
        import asyncio
        asyncio.run(w2.async_tick())
        deleted = [c.args[2] for c in ir.async_delete_issue.call_args_list]
        assert "boiler_fault_active" in deleted


def test_fallback_text_only_fault_counts():
    """Older firmware: no diag_state, but a non-empty fault text."""
    w = _watch_full(diag_state=None, fault_text="gas or flame fault")
    with patch("custom_components.home_climate_control.repairs_watch.ir") as ir:
        ir.async_create_issue = MagicMock()
        import asyncio
        asyncio.run(w.async_tick())
        assert "boiler_fault_active" in [c.args[2] for c in ir.async_create_issue.call_args_list]


def test_low_pressure_raises_error_issue():
    w = _watch_full(pressure=0.6)
    with patch("custom_components.home_climate_control.repairs_watch.ir") as ir:
        ir.async_create_issue = MagicMock()
        import asyncio
        asyncio.run(w.async_tick())
        ids = [c.args[2] for c in ir.async_create_issue.call_args_list]
        assert "boiler_pressure_low" in ids
        spec = [c for c in ir.async_create_issue.call_args_list
                if c.args[2] == "boiler_pressure_low"][0]
        assert spec.kwargs["translation_placeholders"]["pressure"] == "0.6"


def test_topup_pattern_raises_warning_after_history():
    w = _watch_full(pressure=1.1)
    import asyncio, datetime as dt
    with patch("custom_components.home_climate_control.repairs_watch.ir") as ir:
        ir.async_create_issue = MagicMock()
        d0 = dt.date.fromisoformat("2026-11-04")
        # the static-floor semantics: the DAILY MINIMA step up ≥0.3 bar
        # and HOLD — a sustained step is a refill; raw swings are not
        for i, bar in enumerate([1.05, 1.05, 1.05, 1.05, 1.05,
                                 1.45, 1.45, 1.45]):
            day = (d0 + dt.timedelta(days=i)).isoformat()
            w._pressure.days[day] = bar
            # the same CH temperature throughout — the same-temp rule
            w._pressure.floortemps[day] = 18.0
        w._pressure._latest = 1.45
        asyncio.run(w.async_tick())
        ids = [c.args[2] for c in ir.async_create_issue.call_args_list]
        assert "boiler_pressure_topups" in ids
