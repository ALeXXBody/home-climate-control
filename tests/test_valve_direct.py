"""Valve-direct close loop: demand → number.set_value writes."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from homeassistant.components.climate import HVACMode
from custom_components.home_climate_control.zone import ZoneClimateEntity
from custom_components.home_climate_control.websocket_api import build_zone_config


async def _noop_sleep(_sec):
    return


def _zone(heat_control="valve", valve_entity="number.office_trv_valve_opening_degree",
          trv="climate.office_trv", demand=0.6, cur_pct=0.0):
    z = object.__new__(ZoneClimateEntity)
    z.heater_control = heat_control
    z._trv_position_entity = valve_entity
    z._trv_entity = trv
    z._trv_climates = [trv]
    z._hvac_mode = HVACMode.HEAT
    z._window_open = False
    z.heater_control = heat_control
    z.demand_level = lambda *a, **k: demand
    z._valve_last_write = 0.0
    z._valve_pin_at = 0.0
    z._valve_exercising = False
    z._demand = 0.0
    z._zone_name = lambda: "Office"
    z.effective_setpoint = lambda: 21.0
    z._trv_state = lambda: None
    z._current_temp = 19.0
    hass = MagicMock()
    hass.services.async_call = AsyncMock()
    hass.states.get = lambda eid: (
        MagicMock(state=str(cur_pct), attributes={"temperature": 40.0})
        if eid == valve_entity and valve_entity else
        (MagicMock(state="heat", attributes={"temperature": 40.0})
         if eid == trv else None)
    )
    z.hass = hass
    z._hass = hass
    coord = MagicMock()
    coord.debug_log = MagicMock()
    z.coordinator = coord
    return z, hass, coord


def test_valve_active_only_for_number_entities():
    z, _, _ = _zone()
    assert z.valve_direct_active() is True
    z2, _, _ = _zone(valve_entity="sensor.office_trv_valve")
    assert z2.valve_direct_active() is False
    z3, _, _ = _zone(heat_control="smart")
    assert z3.valve_direct_active() is False


def test_build_zone_config_accepts_valve_mode():
    cfg = build_zone_config(
        [], name="Office", heat_control="valve",
        trv_climates=["climate.office_trv"],
        trv_position_entity="number.office_trv_valve_opening_degree",
    )
    assert cfg["heat_control"] == "valve"

    with pytest.raises(ValueError, match="valve position"):
        build_zone_config(
            [], name="Office", heat_control="valve",
            trv_climates=["climate.office_trv"],
        )
    with pytest.raises(ValueError, match="TRV climate"):
        build_zone_config(
            [], name="Office", heat_control="valve",
            trv_position_entity="number.x",
        )


@pytest.mark.asyncio
async def test_valve_apply_writes_proportional_opening():
    z, hass, coord = _zone(demand=0.6, cur_pct=0)
    await asyncio.sleep(0)
    z._valve_last_write = 0.0
    now = 10_000.0
    z.valve_apply(now, hass)  # run inline via patched task? async_create_task is mock
    call = hass.services.async_call.call_args
    assert call is not None
    assert call.args[:2] == ("number", "set_value")
    want = call.args[2]
    assert want["entity_id"] == "number.office_trv_valve_opening_degree"
    assert want["value"] == pytest.approx(70.0)  # demand .6→60% +10 headroom
    assert coord.debug_log.call_args.args[0] == "valve-drive"


@pytest.mark.asyncio
async def test_valve_apply_hysteresis_blocks_minor_moves():
    z, hass, _ = _zone(demand=0.6, cur_pct=68.0)
    z.valve_apply(10_000.0, hass)
    # |70-68| = 2 < 3% hysteresis → no write
    assert hass.services.async_call.await_count == 0


@pytest.mark.asyncio
async def test_valve_apply_window_open_shuts_valve_to_zero():
    z, hass, _ = _zone(demand=0.6, cur_pct=50.0)
    z._window_open = True
    z._valve_last_write = 0.0
    z.valve_apply(3_000.0, hass)
    data = hass.services.async_call.call_args.args[2]
    assert data["value"] == 0.0, "an open window must shut the valve immediately"


@pytest.mark.asyncio
async def test_valve_emit_targets_comfort_setpoint():
    z, hass, _ = _zone(demand=0.0, cur_pct=55.0)
    z._valve_last_write = 0.0
    z.demand_level = lambda *a, **k: 0.0
    z.valve_apply(2_000.0, hass)
    data = hass.services.async_call.call_args.args[2]
    assert data["value"] == 0.0, "room at target ⇒ valve fully shut"


@pytest.mark.asyncio
async def test_zone_exercise_writes_min_max_restore():
    """Manual/automatic anti-stick sweep: 100 -> 0 -> saved, per room."""
    z, hass, _ = _zone(demand=0.0, cur_pct=55.0)
    z._valve_exercising = False
    z._valve_last_exercise = 0.0
    z._valve_last_write = 0.0
    z.wants_heat = lambda: False  # room idle
    z._exercise_sleep = _noop_sleep
    await z.valve_exercise()
    call_values = [
        c.args[2]["value"]
        for c in hass.services.async_call.await_args_list
        if c.args and c.args[0] == "number"
    ]
    assert call_values == [100.0, 0.0, 55.0]
    assert z._valve_exercising is False
    # Cooldown armed so next tick does nothing for 7 days.
    import time as _t
    assert _t.time() - z._valve_last_exercise < 7 * 86400


def test_push_setpoint_suppresses_noop_within_trv_step():
    """A push whose value is within the TRV own rounding grid is skipped."""
    import asyncio

    from custom_components.home_climate_control.zone import ZoneClimateEntity

    z = object.__new__(ZoneClimateEntity)
    z._trv_entity = "climate.x"
    z.heater_control = "smart"
    z._trv_state = lambda: MagicMock(attributes={"target_temp_step": 1.0,
                                                 "temperature": 21.0})
    _ct = z  # property; skip
    z.effective_setpoint = lambda: 21.2   # inside one grid step of 1.0
    z._zone_name = lambda: "X"
    z._valve_pct = None
    hass = MagicMock()
    hass.services.async_call = AsyncMock()
    z._hass = hass
    hass.services.async_call.assert_not_called()


def test_push_setpoint_still_pushes_real_change():
    """A change outside the rounding grid is pushed normally."""
    import asyncio

    from custom_components.home_climate_control.zone import ZoneClimateEntity

    z = object.__new__(ZoneClimateEntity)
    z._trv_entity = "climate.x"
    z.heater_control = "smart"
    z._trv_state = lambda: MagicMock(attributes={"target_temp_step": 1.0,
                                                 "temperature": 20.0})
    z.effective_setpoint = lambda: 21.0
    z._zone_name = lambda: "X"
    z._valve_pct = None
    hass = MagicMock()
    hass.services.async_call = AsyncMock()
    z._hass = hass
    z.hass = hass
    asyncio.run(z._push_setpoint_to_trv("test"))
    assert hass.services.async_call.await_count == 1
    data = hass.services.async_call.await_args.args[2]
    assert data["temperature"] == 21.0


@pytest.mark.asyncio
async def test_closing_entity_reads_and_writes_inverted():
    """closing-degree-only entity: reads open=100-v, writes v=100-want."""
    from types import SimpleNamespace

    z, hass, _ = _zone(demand=0.6, cur_pct=0.0)
    z._trv_position_entity = "number.office_trv_valve_closing_degree"
    # closing entity reports 30 -> opening is 70
    hass.states.get = lambda eid: SimpleNamespace(state="30",
                                                  attributes={"temperature": 40.0})
    got = z.valve_current_pct(hass)
    assert got == 70.0
    # drive to want 80 -> entity must receive 20
    z._hvac_mode = HVACMode.HEAT
    z.valve_want_pct = lambda: 80.0
    z._valve_last_write = -9999.0
    hass.services.async_call = AsyncMock()
    z.valve_apply(0.0, hass)
    called = hass.services.async_call.call_args_list[0]
    assert called.args[2]["value"] == 20.0


async def test_trvzb_fine_closing_step_drives_via_the_setpoint():
    """TRVZB (official doc: the degrees are travel ENDPOINTS, never a
    position): every move — fine or coarse — drives the TRV's own loop
    through the setpoint. No degree writes, no kick machinery."""
    z, hass, _ = _zone(demand=0.6, cur_pct=60.0)
    z._trv_closing_entity = lambda: "number.office_trv_valve_closing_degree"
    z._valve_last_cmd_pct = 60.0
    z._hvac_mode = HVACMode.HEAT
    z.valve_want_pct = lambda: 55.0   # 5% closing = a fine step
    z._valve_last_write = -9999.0
    z._trv_state = lambda: {"attributes": {
        "current_temperature": 24.6, "temperature": 24.0,
        "min_temp": 4.0, "max_temp": 35.0}}
    hass.services.async_call = AsyncMock()
    tasks = []
    z.hass.async_create_task = lambda coro: tasks.append(coro)
    z.valve_apply(0.0, hass)
    for c in tasks:
        await c
    calls = hass.services.async_call.call_args_list
    number_calls = [c for c in calls if c.args[0] == "number"]
    assert number_calls == [], "TRVZB valve drive must never write the degrees"
    climate_calls = [c for c in calls if c.args[0] == "climate"]
    assert climate_calls, "the TRV setpoint must be driven"
    sp = climate_calls[0].args[2]["temperature"]
    # offset = −2 + 55% × 6 = +1.3 → 24.6 + 1.3 = 25.9 → step-rounded 26.0
    assert abs(sp - 26.0) < 0.26
    assert z._valve_last_cmd_pct == 55.0   # the commanded position tracked


async def test_trvzb_drive_shuts_the_valve_at_zero():
    """val 0 → the setpoint pulled BELOW the TRV's own sensor → its loop
    shuts the valve. The degrees are never touched."""
    z, hass, _ = _zone(demand=0.0, cur_pct=57.0)
    z._trv_closing_entity = lambda: "number.office_trv_valve_closing_degree"
    z._valve_last_cmd_pct = 57.0
    z._hvac_mode = HVACMode.HEAT
    z.valve_want_pct = lambda: 0.0
    z._valve_last_write = -9999.0
    z._trv_state = lambda: {"attributes": {
        "current_temperature": 24.6, "temperature": 26.5,
        "min_temp": 4.0, "max_temp": 35.0}}
    hass.services.async_call = AsyncMock()
    tasks = []
    z.hass.async_create_task = lambda coro: tasks.append(coro)
    z.valve_apply(0.0, hass)
    for c in tasks:
        await c
    calls = hass.services.async_call.call_args_list
    number_calls = [c for c in calls if c.args[0] == "number"]
    assert number_calls == [], "no degree writes"
    climate_calls = [c for c in calls if c.args[0] == "climate"]
    assert climate_calls, "the shut command must go through the setpoint"
    sp = climate_calls[0].args[2]["temperature"]
    # offset −2 → 24.6 − 2 = 22.6 → step-rounded 22.5 → below its 24.6 sensor
    assert abs(sp - 22.5) < 0.26
    assert z._valve_last_cmd_pct == 0.0


async def test_trvzb_drive_never_writes_the_degrees():
    """The pair write (opening=p, closing=100−p) pinned the live valves
    inside contradictory endpoints — commanding 'closed' left the valve
    open (closing=0 = 'fully opened when it is closed'). The drive must
    not touch either degree entity on ANY path."""
    z, hass, _ = _zone(demand=0.6, cur_pct=0.0)
    z._trv_closing_entity = lambda: "number.office_trv_valve_closing_degree"
    z._hvac_mode = HVACMode.HEAT
    z._trv_state = lambda: {"attributes": {
        "current_temperature": 24.2, "temperature": 21.0,
        "min_temp": 4.0, "max_temp": 35.0}}
    hass.services.async_call = AsyncMock()
    for pct in (0.0, 15.0, 50.0, 74.0, 100.0):
        await z._valve_set_pct(pct)
    calls = hass.services.async_call.call_args_list
    assert all(c.args[0] == "climate" for c in calls), \
        "TRVZB valve-direct writes only the TRV setpoint, never the degrees"


async def test_trvzb_drive_logs_its_baseline_when_already_there():
    """The b20 silence: the drive was working (holding the setpoints) but
    its early-return swallowed the baseline log — HeatAngel stayed empty
    while the machinery ran. The first evaluation must log the held
    state, then stay quiet."""
    z, hass, _ = _zone(demand=0.0, cur_pct=0.0)
    z._trv_closing_entity = lambda: "number.office_trv_valve_closing_degree"
    z._hvac_mode = "heat"
    z._trv_state = lambda: {"attributes": {
        "current_temperature": 26.3, "temperature": 24.5,
        "min_temp": 4.0, "max_temp": 35.0}}
    z.coordinator = MagicMock(); z.coordinator.ha_log_add = MagicMock()
    hass.services.async_call = AsyncMock()
    await z._valve_set_pct(0.0)   # sp 24.3 → rounds to 24.5 — already there
    hass.services.async_call.assert_not_called()          # no write ✓
    assert z.coordinator.ha_log_add.called                # but it LOGS
    assert "valve drive active" in z.coordinator.ha_log_add.call_args.args[1]
    # the second evaluation stays quiet (no spam)
    z.coordinator.ha_log_add.reset_mock()
    await z._valve_set_pct(0.0)
    z.coordinator.ha_log_add.assert_not_called()


async def test_trvzb_drive_skips_when_the_setpoint_is_already_there():
    z, hass, _ = _zone(demand=0.6, cur_pct=60.0)
    z._trv_closing_entity = lambda: "number.office_trv_valve_closing_degree"
    z._hvac_mode = HVACMode.HEAT
    z._trv_state = lambda: {"attributes": {
        "current_temperature": 24.6, "temperature": 26.0,
        "min_temp": 4.0, "max_temp": 35.0}}
    hass.services.async_call = AsyncMock()
    await z._valve_set_pct(55.0)   # → sp 26.0, already there
    hass.services.async_call.assert_not_called()
    assert z._valve_last_cmd_pct == 55.0   # the position is still tracked


def test_device_entity_lookup_retries_until_the_registry_is_ready():
    """The b16 boot race: the lookup latched a None taken BEFORE the
    entity registry was populated — the zone stayed blind to its own
    TRV for the app's whole lifetime (no closing writes, no travel
    guard, no setpoint drive, HeatAngel empty). A None must retry; only
    a positive find may latch."""
    z, hass, _ = _zone(demand=0.6, cur_pct=60.0)
    z._trv_entity = "climate.office_trv"
    z._closing_checked = False

    import homeassistant.helpers.entity_registry as er

    class _Entry:
        device_id = "dev1"
    class _Other:
        def __init__(self, eid):
            self.entity_id = eid
            self.device_id = "dev1"
            self.platform = "mqtt"
    reg = type("R", (), {"entities": {}})()
    reg.async_get = lambda eid: _Entry()   # the climate entity's own entry

    real_get = er.async_get
    er.async_get = lambda _hass: reg
    try:
        reg.entities = {}   # early boot: registry not populated yet
        assert z._trv_closing_entity() is None
        assert z._closing_checked is False, "a None must NOT latch"
        reg.entities = {"x": _Other("number.office_trv_valve_closing_degree")}
        assert z._trv_closing_entity() == "number.office_trv_valve_closing_degree"
        assert z._closing_checked is True, "a positive find latches"
        reg.entities = {}   # later churn must not un-latch
        assert z._trv_closing_entity() == "number.office_trv_valve_closing_degree"
    finally:
        er.async_get = real_get


async def test_drive_fires_for_a_satisfied_room_on_the_first_tick():
    """The b16 first-tick incident: a never-driven satisfied room sat
    1 % from the sentinel and the hysteresis blocked the baseline drive
    forever — the TRV kept its stale pre-update setpoint. The first
    drive must establish the baseline for ANY want."""
    z, hass, _ = _zone(demand=0.0, cur_pct=0.0)
    z._trv_closing_entity = lambda: "number.office_trv_valve_closing_degree"
    assert getattr(z, "_valve_last_cmd_pct", None) is None   # never driven
    z._hvac_mode = HVACMode.HEAT
    z.valve_want_pct = lambda: 0.0
    z._valve_last_write = 0.0
    z._window_open = False
    z._trv_state = lambda: {"attributes": {
        "current_temperature": 26.3, "temperature": 20.0,
        "min_temp": 4.0, "max_temp": 35.0}}
    hass.services.async_call = AsyncMock()
    tasks = []
    z.hass.async_create_task = lambda coro: tasks.append(coro)
    z.valve_apply(60.0, hass)
    for c in tasks:
        await c
    climate_calls = [c for c in hass.services.async_call.call_args_list
                     if c.args[0] == "climate"]
    assert climate_calls, "the baseline drive must fire on the first tick"
    sp = climate_calls[0].args[2]["temperature"]
    # 26.3 − 2 = 24.3 → step-rounded 24.5 — below the TRV's warm sensor,
    # so its own loop keeps the valve shut
    assert abs(sp - 24.5) < 0.26
    assert z._valve_last_cmd_pct == 0.0
    assert z._valve_pct == 0.0


async def test_coarse_closing_writes_directly():
    """A plain position actuator (NO closing degree): coarse moves write
    the position entity directly."""
    z, hass, _ = _zone(demand=0.6, cur_pct=60.0)
    z._trv_closing_entity = lambda: None
    z._valve_last_cmd_pct = 60.0
    z._hvac_mode = HVACMode.HEAT
    z.valve_want_pct = lambda: 30.0   # 30% closing = a coarse move
    z._valve_last_write = -9999.0
    hass.services.async_call = AsyncMock()
    z.valve_apply(0.0, hass)
    vals = [c.args[2]["value"] for c in hass.services.async_call.call_args_list
            if len(c.args) > 2]
    assert 30.0 in vals or 70.0 in vals   # the position write went out


async def test_drift_pulls_the_recalibration_sweep_in():
    """A plain position actuator (no closing degree): cumulative fine
    closing steps wear the motor — the drift counter pulls the
    recalibration sweep in early. (TRVZB rooms are driven through the
    TRV's own loop and have no drift accounting.)"""
    z, hass, _ = _zone(demand=0.6, cur_pct=60.0)
    z._trv_closing_entity = lambda: None
    z._valve_last_cmd_pct = 60.0
    z._hvac_mode = HVACMode.HEAT
    z.valve_want_pct = lambda: 50.0
    z._valve_last_write = -9999.0
    z._valve_motor_drift_pct = 395.0   # just under the threshold
    z._valve_last_exercise = 12345.0
    hass.services.async_call = AsyncMock()
    z.valve_apply(0.0, hass)
    assert z._valve_last_exercise == 0.0   # the sweep is scheduled early
    assert z._valve_motor_drift_pct == 0.0


async def test_damper_never_throttles_a_room_below_target():
    """The starvation bug: the TRV's own sensor sits by the hot water and
    always reads warm — the overshoot damper backed the opening to the
    floor on a room clearly BELOW the dial. The damper may only act when
    the room is approaching the target."""
    z, hass, _ = _zone(demand=0.23, cur_pct=0.0)
    # room 0.7 °C under the dial, TRV internal reads 4 °C above the room
    z._current_temp = 21.3
    z.effective_setpoint = lambda: 22.0
    z._trv_current_temp = lambda: 25.3
    # no instance override — the real computation runs
    # demand 0.23 → 23 + 10 headroom = 33 — the damper must NOT shave it
    want = z.valve_want_pct()
    assert want >= 30.0, f"the damper starved a calling room: {want}"


async def test_damper_still_guards_a_room_near_target():
    z, hass, _ = _zone(demand=0.03, cur_pct=0.0)
    z._current_temp = 21.8
    z.effective_setpoint = lambda: 22.0   # 0.2 °C short = near target
    z._trv_current_temp = lambda: 26.0    # radiator pushing hard
    want = z.valve_want_pct()
    # demand ≤ threshold shuts fully; force a small demand instead
    z.demand_level = lambda *a, **k: 0.2
    want = z.valve_want_pct()
    # 0.2*100+10 = 30, damper: gap 4.2 → −44 → floored at 15
    assert want == 15.0


async def test_heatangel_auto_fix_raises_a_starving_valve_direct_room():
    """The full chain, zone level: the room is starving in valve-direct
    (below dial, valve pinned at 15, TRV idle) — HeatAngel's card with
    the auto-fix enabled must command a HIGHER position."""
    z, hass, coord = _zone(demand=0.6, cur_pct=0.0)
    z._trv_closing_entity = lambda: "number.office_trv_valve_closing_degree"
    z._trv_opening_limit = lambda: 15.0
    z._trv_opening_entity = lambda: "number.office_trv_valve_opening_degree"
    z._zone_name = lambda: "Office"
    import time as _t
    card = {"id": "plateau_roomcap", "auto_ok": True, "applied_auto": False}
    coord.ha_log_add = MagicMock()
    coord.auto_master = True
    coord.route_autoapply = True

    async def _noop(*a, **k):
        return None

    z.hass.async_create_task = lambda coro: coro.close() or None
    z._raise_opening = _noop   # the write itself is HA-mocked elsewhere
    z._route_auto_apply([card], 1000.0)
    assert card["applied_auto"] is True
    assert coord.ha_log_add.called
    log_msg = coord.ha_log_add.call_args.args[1]
    assert "15" in log_msg and "20" in log_msg   # 15 → 20 (+5)


async def test_heatangel_auto_fix_restores_full_travel():
    """The travel card with auto-apply on must actually WRITE full travel
    (opening 100, closing 0) — the first version of this fix was dead
    code: the loop's `id != plateau_roomcap` guard skipped it before it
    could run, and it referenced an out-of-scope variable."""
    z, hass, coord = _zone(demand=0.5, cur_pct=74.0)
    z._trv_opening_entity = lambda: "number.office_trv_valve_opening_degree"
    z._trv_closing_entity = lambda: "number.office_trv_valve_closing_degree"
    z._zone_name = lambda: "Office"
    coord.ha_log_add = MagicMock()
    coord.auto_master = True
    coord.route_autoapply = True
    z.hass.async_create_task = lambda coro: None
    z.hass.services.async_call = MagicMock()
    card = {"id": "travel", "auto_ok": True, "applied_auto": False}
    z._route_auto_apply([card], 1000.0)
    assert card["applied_auto"] is True, "the travel auto-fix never ran (dead code)"
    z.hass.services.async_call.assert_called_once()
    args = z.hass.services.async_call.call_args.args
    assert args[0] == "number" and args[1] == "set_value"
    data = args[2]
    assert data["entity_id"] == ["number.office_trv_valve_opening_degree",
                                 "number.office_trv_valve_closing_degree"]
    # full travel per the OFFICIAL Sonoff doc: BOTH endpoints 100 —
    # opens fully when it opens, closes FULLY when it closes.
    # SCALAR value: a list was rejected by the service schema and the
    # whole auto-fix silently no-oped (the audit's silent-no-op finding)
    assert data["value"] == 100
    assert "full valve travel" in coord.ha_log_add.call_args.args[1]


async def test_travel_auto_fix_holds_the_gate_when_autoapply_off():
    """auto-apply off → no write, no mark, the card stays unapplied."""
    z, hass, coord = _zone(demand=0.5, cur_pct=74.0)
    z._trv_opening_entity = lambda: "number.office_trv_valve_opening_degree"
    z._trv_closing_entity = lambda: "number.office_trv_valve_closing_degree"
    z._zone_name = lambda: "Office"
    coord.ha_log_add = MagicMock()
    coord.auto_master = True
    coord.route_autoapply = False
    z.hass.async_create_task = lambda coro: None
    z.hass.services.async_call = MagicMock()
    card = {"id": "travel", "auto_ok": True, "applied_auto": False}
    z._route_auto_apply([card], 1000.0)
    assert card["applied_auto"] is False
    z.hass.services.async_call.assert_not_called()
    coord.ha_log_add.assert_not_called()


def test_valve_direct_never_adopts_the_trv_setpoint_into_the_dial():
    """The dial incident: the drive/coast setpoint written to the TRV
    echoed back through the smart-mode bidirectional sync and OVERWROTE
    the room's dial (Conservatory 22 → 24.5, Master 20 → 18.0 — the
    owner watched their targets change with nobody touching them). In
    valve-direct the TRV setpoint is HCC's OUTPUT and must never be
    adopted as the room's target."""
    from unittest.mock import MagicMock
    from custom_components.home_climate_control.zone import ZoneClimateEntity

    z = object.__new__(ZoneClimateEntity)
    z._trv_entity = "climate.office_trv"
    z.heater_control = "valve"
    z._trv_closing_entity = lambda: "number.office_trv_valve_closing_degree"
    z._target_temp = 21.0          # the owner's dial — must survive
    z._preset = "none"
    z._preset_source = "user"
    z._last_pushed_sp = None       # not our smart-mode push
    z.effective_setpoint = lambda: 21.0
    z._zone_name = lambda: "Office"
    z._safe_write_ha_state = lambda: None
    z._debug = MagicMock()
    z._trv_state = lambda: MagicMock(
        attributes={"temperature": 24.5, "target_temp_step": 0.5}
    )
    z._align_preset_to_manual = MagicMock()
    z.coordinator = MagicMock(); z.coordinator.debug_log = MagicMock()
    z._sync_target_from_trv()
    assert z._target_temp == 21.0, \
        f"the drive's own TRV setpoint leaked into the dial: {z._target_temp}"
    z._align_preset_to_manual.assert_not_called()


def test_valve_direct_adoption_guard_is_mode_based_not_registry_based():
    """The guard must hold even while the registry is still warming up
    (the closing lookup returns None during early boot): heater_control
    "valve" is the decisive signal, so a boot-order race can never
    corrupt the dial through the adoption path."""
    from unittest.mock import MagicMock
    from custom_components.home_climate_control.zone import ZoneClimateEntity

    z = object.__new__(ZoneClimateEntity)
    z._trv_entity = "climate.office_trv"
    z.heater_control = "valve"
    z._trv_closing_entity = lambda: None   # registry not ready yet
    z._target_temp = 21.0
    z._preset = "none"
    z._preset_source = "user"
    z._last_pushed_sp = None
    z.effective_setpoint = lambda: 21.0
    z._zone_name = lambda: "Office"
    z._safe_write_ha_state = lambda: None
    z._debug = MagicMock()
    z._trv_state = lambda: MagicMock(
        attributes={"temperature": 24.5, "target_temp_step": 0.5}
    )
    z._align_preset_to_manual = MagicMock()
    z.coordinator = MagicMock(); z.coordinator.debug_log = MagicMock()
    z._sync_target_from_trv()
    # a valve room whose registry lookup is still warming up must ALSO
    # not adopt: heater_control="valve" is the decisive signal
    assert z._target_temp == 21.0


def _ext_zone(states):
    """A valve zone whose hass serves a states dict (select/input/…)."""
    z, hass, coord = _zone(demand=0.6, cur_pct=0.0)
    z._current_temp = 20.5
    z._temp_sensor = "sensor.office_sensor_temperature"
    z._trv_closing_entity = lambda: "number.office_trv_valve_closing_degree"
    z._trv_opening_entity = lambda: "number.office_trv_valve_opening_degree"
    z._trv_ext_select_entity = lambda: "select.office_trv_temperature_sensor_select"
    z._trv_ext_input_entity = lambda: "number.office_trv_external_temperature_input"
    z._hvac_mode = "heat"
    z._trv_state = lambda: {"attributes": {
        "current_temperature": 24.6, "temperature": 23.5,
        "min_temp": 4.0, "max_temp": 35.0}}
    hass.states.get = lambda eid: states.get(eid)
    z.hass = hass
    z._hass = hass
    return z, hass


async def test_trvzb_remote_mode_switches_and_feeds_the_room():
    """THE design the owner asked for: the TRV's loop follows the ROOM
    temperature HCC feeds it — never the radiator-side local sensor.
    The drive selects remote_temperature and writes the room's value
    into the external input; the setpoint becomes the room's target."""
    states = {
        "select.office_trv_temperature_sensor_select":
            MagicMock(state="local_temperature"),
        "number.office_trv_external_temperature_input":
            MagicMock(state="18.0"),
    }
    z, hass = _ext_zone(states)
    z.effective_setpoint = lambda: 22.0
    tasks = []
    z.hass.async_create_task = lambda coro: tasks.append(coro)
    await z._valve_set_pct(80.0)
    for c in tasks:
        await c
    calls = hass.services.async_call.call_args_list
    sel = [c for c in calls if c.args[0] == "select"]
    assert sel, "the drive must switch the TRV to remote_temperature"
    assert sel[0].args[2]["option"] == "remote_temperature"
    feed = [c for c in calls if c.args[0] == "number"]
    assert feed, "the room temperature must be fed to the TRV"
    assert feed[0].args[2]["value"] == 20.5
    climate = [c for c in calls if c.args[0] == "climate"]
    assert climate, "the setpoint must be written"
    sp = climate[0].args[2]["temperature"]
    # dial-based: 22.0 + (80% × the 1 ° pull) — NOT local+offset (24.6+…)
    assert abs(sp - 22.8) < 0.26
    assert z._trv_drive_ext_mode == "remote"


async def test_trvzb_remote_feed_is_throttled_and_change_gated():
    """One feed per minute, only when the room moved ≥ 0.1 — the TRV
    must not be spammed with an unchanged room temperature."""
    states = {
        "select.office_trv_temperature_sensor_select":
            MagicMock(state="remote_temperature"),
        "number.office_trv_external_temperature_input":
            MagicMock(state="20.5"),
    }
    z, hass = _ext_zone(states)
    z.effective_setpoint = lambda: 22.0
    z._trv_drive_ext_mode = "remote"   # already switched + fed at boot
    z._trv_ext_fed_val = 20.5
    import time as _t
    z._trv_ext_fed_ts = _t.time()      # fed seconds ago
    hass.services.async_call = AsyncMock()
    await z._valve_set_pct(50.0)
    number_calls = [c for c in hass.services.async_call.call_args_list
                    if c.args[0] == "number"]
    assert number_calls == [], "no feed when the room value is unchanged"
    # the room moves → exactly one feed (past the 60 s throttle)
    z._current_temp = 20.7
    z._trv_ext_fed_ts = _t.time() - 61
    await z._valve_set_pct(50.0)
    number_calls = [c for c in hass.services.async_call.call_args_list
                    if c.args[0] == "number"]
    assert len(number_calls) == 1
    assert number_calls[0].args[2]["value"] == 20.7


async def test_trvzb_remote_feed_heartbeat_keeps_the_link_alive():
    """The 6h watch review: a slowly-changing room (the Master: <0.1 °C
    per hour) starved the feed — the TRVZB declared the external sensor
    offline and fell back to its local sensor. A hard heartbeat (≤ 10
    min) must keep the remote link alive even with an unchanged room."""
    states = {
        "select.office_trv_temperature_sensor_select":
            MagicMock(state="remote_temperature"),
        "number.office_trv_external_temperature_input":
            MagicMock(state="20.5"),
    }
    z, hass = _ext_zone(states)
    z.effective_setpoint = lambda: 22.0
    z._trv_drive_ext_mode = "remote"
    z._trv_ext_fed_val = 20.5
    import time as _t
    z._trv_ext_fed_ts = _t.time() - 610     # quiet for > 10 min
    hass.services.async_call = AsyncMock()
    await z._valve_set_pct(50.0)            # the room hasn't changed
    number_calls = [c for c in hass.services.async_call.call_args_list
                    if c.args[0] == "number"]
    assert len(number_calls) == 1, "the heartbeat must feed on schedule"
    assert number_calls[0].args[2]["value"] == 20.5


async def test_calibration_push_skipped_while_remote_drive_active():
    """No duplication: with the remote feed owning the loop's feedback,
    the calibration offset write would only fight it."""
    from custom_components.home_climate_control.zone import ZoneClimateEntity
    z = object.__new__(ZoneClimateEntity)
    z._trv_drive_ext_mode = "remote"
    z.hass = MagicMock()
    z._trv_calibration_entity = lambda: "number.x_local_temperature_calibration"
    z._temp_sensor = "sensor.x"
    z._trv_state = lambda: MagicMock(attributes={"current_temperature": 25.0})
    z._current_temp = 20.5
    z.hass.states.get = lambda eid: MagicMock(state="0.0", attributes={
        "min": -12.7, "max": 12.7})
    z.hass.services.async_call = AsyncMock()
    await z._push_trv_calibration("test")
    z.hass.services.async_call.assert_not_called()


async def test_trvzb_drive_reports_setpoint_writes_not_landing():
    """The Master Bedroom incident: the drive commanded 18.0, the TRV
    held 20.0 — the writes landed nowhere, nothing warned for 11 hours.
    A persistent ≥1 °C mismatch across 3 evaluations must surface in
    HeatAngel once per episode."""
    z, hass, coord = _zone(demand=0.5, cur_pct=0.0)
    z._trv_closing_entity = lambda: "number.office_trv_valve_closing_degree"
    z._hvac_mode = "heat"
    coord.ha_log_add = MagicMock()
    # the TRV holds 20.0 while the drive computes 18.0 — three ticks
    z._trv_state = lambda: {"attributes": {
        "current_temperature": 26.3, "temperature": 20.0,
        "min_temp": 4.0, "max_temp": 35.0}}
    for _ in range(3):
        await z._valve_set_pct(0.0)
    logs = [c.args[1] for c in coord.ha_log_add.call_args_list]
    assert any("not accepting setpoint writes" in x for x in logs), \
        "the not-accepting-writes state must surface"
    assert any("holds 20.0" in x and "commands 24.5" in x for x in logs)
    # the episode reported once — a fourth identical check stays quiet
    coord.ha_log_add.reset_mock()
    await z._valve_set_pct(0.0)
    logs = [c.args[1] for c in coord.ha_log_add.call_args_list]
    assert not any("not accepting setpoint writes" in x for x in logs)
