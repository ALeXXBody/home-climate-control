"""Auto-cap writes (behind explicit toggle) tests."""

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, Mock

from custom_components.home_climate_control.balancing import BalanceMonitor
from custom_components.home_climate_control.central import CentralController


class _Coord:
    curve_coeff = 1.2
    setbacks = None
    preset_temps = {}

    def register_zone(self, z):
        pass


def _zone(entity="number.kitchen_trv_valve_opening_degree",
          valve=8.0, last_ts=None):
    from custom_components.home_climate_control.zone import ZoneClimateEntity
    z = ZoneClimateEntity.__new__(ZoneClimateEntity)
    ZoneClimateEntity.__init__(z, MagicMock(), _Coord(), MagicMock(), {"name": "R"})
    z.hass = None
    z._trv_position_entity = entity
    for _ in range(20):
        z.balance.sample(valve, False)  # sliver-open while at target
    z._cap_last_ts = last_ts
    return z


def _state(v):
    s = MagicMock(); s.state = str(v)
    return s


def _controller(balance_autocap, current_val, auto_master=True):
    c = CentralController(
        MagicMock(), MagicMock(), curve_coeff=1.0, design_outdoor=-10.0,
        min_flow=25, max_flow=75, balance_autocap=balance_autocap,
        auto_master=auto_master,
    )
    c.hass = MagicMock()
    c.hass.states.get = lambda ent: _state(current_val) if ent.startswith("number.") else None
    c.hass.services = MagicMock()
    c.hass.services.async_call = AsyncMock()
    return c


NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def test_autocap_writes_suggested_cap():
    c = _controller(True, current_val=40)
    z = _zone()
    asyncio.run(c._async_maybe_autocap(z, NOW))
    assert c.hass.services.async_call.await_count == 1
    call = c.hass.services.async_call.await_args
    assert call.args[0] == "number"
    data = (call.args[2] if len(call.args) > 2 else call.kwargs["data"])
    assert data["entity_id"] == "number.kitchen_trv_valve_opening_degree"
    assert 15 <= data["value"] <= 60
    # rate limit: second call within the hour
    asyncio.run(c._async_maybe_autocap(z, NOW))
    assert c.hass.services.async_call.await_count == 1


def test_autocap_off_is_noop():
    c = _controller(False, current_val=40)
    z = _zone()
    asyncio.run(c._async_maybe_autocap(z, NOW))
    assert c.hass.services.async_call.await_count == 0


def test_autocap_skips_when_already_below_cap():
    c = _controller(True, current_val=4)
    z = _zone()
    asyncio.run(c._async_maybe_autocap(z, NOW))
    assert c.hass.services.async_call.await_count == 0


def test_autocap_needs_number_entity():
    c = _controller(True, current_val=40)
    z = _zone(entity="sensor.not_a_number")
    asyncio.run(c._async_maybe_autocap(z, NOW))
    assert c.hass.services.async_call.await_count == 0


def test_autocap_not_oversupplied_is_noop():
    c = _controller(True, current_val=40)
    z = _zone(valve=50)
    asyncio.run(c._async_maybe_autocap(z, NOW))
    assert c.hass.services.async_call.await_count == 0


# ── Release path: cold rooms must not stay capped ──────────────────────
def _cold_zone(current_val=31, heating=True):
    """LivingRoom 2026-11-14: capped at 31 % in mild weather, now 2.9 °C
    short with the valve pinned — verdict 'ok', nothing released it."""
    z = _zone(valve=31.0)
    z.balance._hist.clear()
    for _ in range(120):
        z.balance.sample(31.0, True)  # pinned at the cap, below target
    z._demand = 1.0 if heating else 0.0
    z.coordinator.flow_setpoint = 55.0
    from homeassistant.components.climate import HVACMode
    z._hvac_mode = HVACMode.HEAT
    return z


def _release_value(c):
    call = c.hass.services.async_call.await_args
    data = (call.args[2] if len(call.args) > 2 else call.kwargs["data"])
    return data["entity_id"], data["value"]


def test_autocap_releases_cap_when_room_cold_and_calling():
    c = _controller(True, current_val=31)
    z = _cold_zone()
    assert z.balance.report()["state"] == "ok"
    asyncio.run(c._async_maybe_autocap(z, NOW))
    assert c.hass.services.async_call.await_count == 1
    ent, val = _release_value(c)
    assert ent == "number.kitchen_trv_valve_opening_degree"
    assert val == 100
    # cooldown shared with the tighten path: no second write within the hour
    asyncio.run(c._async_maybe_autocap(z, NOW))
    assert c.hass.services.async_call.await_count == 1


def test_autocap_no_release_when_idle():
    c = _controller(True, current_val=31)
    z = _cold_zone(heating=False)
    asyncio.run(c._async_maybe_autocap(z, NOW))
    assert c.hass.services.async_call.await_count == 0


def test_autocap_no_release_when_uncapped():
    c = _controller(True, current_val=100)
    z = _cold_zone()
    asyncio.run(c._async_maybe_autocap(z, NOW))
    assert c.hass.services.async_call.await_count == 0


def test_autocap_no_release_when_comfortable():
    c = _controller(True, current_val=31)
    z = _zone(valve=31.0)  # at target: below_share 0
    z._demand = 1.0
    z.coordinator.flow_setpoint = 55.0
    from homeassistant.components.climate import HVACMode
    z._hvac_mode = HVACMode.HEAT
    asyncio.run(c._async_maybe_autocap(z, NOW))
    assert c.hass.services.async_call.await_count == 0


# ── Auto-Optimize master gate + health guardrails ──────────────────────────
from custom_components.home_climate_control.const import DOMAIN


def test_autocap_blocked_by_master_gate_off():
    c = _controller(True, current_val=40, auto_master=False)
    z = _zone()
    asyncio.run(c._async_maybe_autocap(z, NOW))
    assert c.hass.services.async_call.await_count == 0


def test_autocap_blocked_when_backend_down():
    c = _controller(True, current_val=40)
    c.backend.connected = False
    z = _zone()
    asyncio.run(c._async_maybe_autocap(z, NOW))
    assert c.hass.services.async_call.await_count == 0


def test_autocap_blocked_when_ot_invalid():
    c = _controller(True, current_val=40)
    c.backend.ot_valid = False
    z = _zone()
    asyncio.run(c._async_maybe_autocap(z, NOW))
    assert c.hass.services.async_call.await_count == 0


def test_autocap_blocked_while_failsafe_active():
    for failsafe in ("ON", "HOLD"):
        c = _controller(True, current_val=40)
        fs = MagicMock(); fs.native_value = failsafe
        c.hass.data = {DOMAIN: {"e1": {"failsafe_sensor": fs}}}
        z = _zone()
        asyncio.run(c._async_maybe_autocap(z, NOW))
        assert c.hass.services.async_call.await_count == 0, failsafe


def test_autocap_blocked_when_failsafe_data_unavailable(tmp_path=None):
    c = _controller(True, current_val=40)
    class _BadData(dict):
        def get(self, k):
            raise AttributeError("boom")
    c.hass.data = _BadData()
    z = _zone()
    # Unreadable failsafe state must not brick the write path: treat as
    # healthy (logged), write proceeds.
    asyncio.run(c._async_maybe_autocap(z, NOW))
    assert c.hass.services.async_call.await_count == 1


def test_autocap_runs_when_healthy():
    c = _controller(True, current_val=40)
    c.backend.connected = True
    c.backend.ot_valid = True
    c.hass.data = {DOMAIN: {}}
    z = _zone()
    asyncio.run(c._async_maybe_autocap(z, NOW))
    assert c.hass.services.async_call.await_count == 1


# ── Auto-flow-cap (condensing trim) ───────────────────────────────────────
from datetime import timedelta
from custom_components.home_climate_control.const import (
    FLOWCAP_SHARE,
    FLOWCAP_STEP_C,
    FLOWCAP_WINDOW_SAMPLES,
)


def _flowcap_controller(master_on):
    return CentralController(
        MagicMock(), MagicMock(), curve_coeff=1.0, design_outdoor=-10.0,
        min_flow=25, max_flow=75, auto_master=master_on, auto_flowcap=master_on,
    )


def test_flowcap_trims_when_window_satisfied():
    c = _flowcap_controller(master_on=True)
    c.backend.connected = True
    c.backend.ot_valid = True
    c._ch_on = True
    c._condense_active = True
    c._condense_fresh = True   # the demand branch ran this tick
    ret = 58.0
    t = NOW
    for _ in range(FLOWCAP_WINDOW_SAMPLES):
        c._maybe_flowcap_tick(ret, t)
        t += timedelta(seconds=60)
    assert c.max_flow == 75.0 - FLOWCAP_STEP_C
    assert c._flowcap_last_ts is not None


def test_flowcap_suggestion_only_when_master_off():
    c = _flowcap_controller(master_on=False)
    c.auto_flowcap = False  # per-feature flag also off without the gate
    c._ch_on = True
    c._condense_active = True
    c._condense_fresh = True   # the demand branch ran this tick
    ret = 58.0
    t = NOW
    for _ in range(FLOWCAP_WINDOW_SAMPLES):
        c._maybe_flowcap_tick(ret, t)
        t += timedelta(seconds=60)
    assert c.max_flow == 75.0
    assert c._flowcap_suggestion is not None
    assert "suggested_max" in c._flowcap_suggestion


def test_flowcap_window_mixed_does_not_trim():
    c = _flowcap_controller(master_on=True)
    c.backend.connected = True
    c.backend.ot_valid = True
    c._ch_on = True
    c._condense_active = True
    c._condense_fresh = True   # the demand branch ran this tick
    ret = 58.0
    t = NOW
    for i in range(FLOWCAP_WINDOW_SAMPLES):
        if i % 4 == 0:  # only 75% share, below the 85% threshold
            c._condense_fresh = False
        c._maybe_flowcap_tick(ret, t)
        t += timedelta(seconds=60)
    assert c.max_flow == 75.0
    assert c._flowcap_suggestion is None


def test_flowcap_respects_floor_margin():
    c = _flowcap_controller(master_on=True)
    c.backend.connected = True
    c.backend.ot_valid = True
    c.min_flow = 25
    c.max_flow = 38  # first trim 38→36, second 36→35 (floor), then stop
    c._ch_on = True
    c._condense_active = True
    c._condense_fresh = True   # the demand branch ran this tick
    ret = 58.0
    t = NOW
    for _ in range(FLOWCAP_WINDOW_SAMPLES):
        c._maybe_flowcap_tick(ret, t)
        t += timedelta(seconds=60)
    assert c.max_flow == 38.0 - FLOWCAP_STEP_C
    # more ticks -> clamp at floor, never below min+margin
    for _ in range(3):
        c._flowcap_last_ts = None
        for _ in range(FLOWCAP_WINDOW_SAMPLES):
            c._maybe_flowcap_tick(ret, t)
            t += timedelta(seconds=60)
    floor = 25.0 + 10.0
    assert c.max_flow >= floor


def test_autocap_accepts_monotonic_float():
    """Control loop passes time.monotonic(), not datetime."""
    c = _controller(True, current_val=40)
    z = _zone()
    asyncio.run(c._async_maybe_autocap(z, 12345.0))
    assert c.hass.services.async_call.await_count == 1


def test_flowcap_accepts_monotonic_float():
    c = _flowcap_controller(master_on=True)
    c.backend.connected = True
    c.backend.ot_valid = True
    c._ch_on = True
    c._condense_active = True
    c._condense_fresh = True   # the demand branch ran this tick
    t = 1000.0
    for _ in range(FLOWCAP_WINDOW_SAMPLES):
        c._maybe_flowcap_tick(58.0, t)
        t += 60.0
    assert c.max_flow == 75.0 - FLOWCAP_STEP_C


def test_flowcap_blocked_when_ot_invalid():
    c = _flowcap_controller(master_on=True)
    c._ch_on = True
    c._condense_active = True
    c.backend.ot_valid = False
    t = NOW
    for _ in range(FLOWCAP_WINDOW_SAMPLES):
        c._maybe_flowcap_tick(58.0, t)
        t += timedelta(seconds=60)
    assert c.max_flow == 75.0


def _eligible_zone(entity="number.livingroom_trv_valve_opening_degree",
                   valve=8.0, last_ts=None):
    """A smart room with a writable valve: failover ELIGIBLE, not failing."""
    z = _zone(entity=entity, valve=valve, last_ts=last_ts)
    return z


def test_dispatch_reaches_autocap_for_eligible_room():
    """THE WIRING BUG (2026-12 audit): smart rooms with a number.* valve
    were swallowed by the valve-drive branch — eligible but not failing —
    so the auto-cap never ran in the field (LivingRoom pinned at 31 %).
    The dispatch must route them to the cap writer."""
    c = _controller(True, current_val=40)
    z = _eligible_zone()
    z.heater_control = "smart"
    z._valve_failover = False
    # valve_failover_tick / valve_pin_tick exist on real zones; not needed
    # on this path (failover inactive → drive branch skipped entirely).
    keeper = AsyncMock()
    z.trv_keeper_tick = keeper
    asyncio.run(c._zone_dispatch_tick(z, NOW, healthy=True))
    assert c.hass.services.async_call.await_count == 1, \
        "auto-cap must run for failover-ELIGIBLE (not failing) rooms"
    call = c.hass.services.async_call.await_args
    assert call.args[0] == "number"
    # the external-temperature keeper runs alongside the cap (best-effort)
    keeper.assert_awaited()


def test_dispatch_drive_branch_for_actively_failing_room():
    """A room actually under failover goes to the drive branch — the
    auto-cap must NOT fight the closed loop there."""
    c = _controller(True, current_val=40)
    z = _eligible_zone()
    z.heater_control = "smart"
    z._valve_failover = True
    z.valve_pin_tick = AsyncMock()
    z.valve_failover_tick = AsyncMock()
    z.valve_apply = MagicMock()
    z.maybe_exercise = AsyncMock()
    z.trv_keeper_tick = AsyncMock()
    z.valve_close_for_outage = AsyncMock()
    asyncio.run(c._zone_dispatch_tick(z, NOW, healthy=True))
    # drive branch ran: failover tick + apply called
    z.valve_failover_tick.assert_awaited()
    z.valve_apply.assert_called()
    # and the auto-cap did NOT write a cap
    assert c.hass.services.async_call.await_count == 0


def test_dispatch_valve_direct_room_skips_autocap():
    """Valve-direct (closed loop) rooms: the loop is the cap — no cap write."""
    c = _controller(True, current_val=40)
    z = _eligible_zone()
    z.heater_control = "valve"
    z._valve_failover = False
    z._valve_direct = True
    z.valve_direct_active = lambda: True
    z.valve_pin_tick = AsyncMock()
    z.valve_failover_tick = AsyncMock()
    z.valve_apply = MagicMock()
    z.maybe_exercise = AsyncMock()
    z.trv_keeper_tick = AsyncMock()
    z.valve_close_for_outage = AsyncMock()
    asyncio.run(c._zone_dispatch_tick(z, NOW, healthy=True))
    z.valve_apply.assert_called()
    assert c.hass.services.async_call.await_count == 0


def test_dispatch_drives_trvzb_room_without_board_supervision():
    """The owner runs the house with the HCS board OFFLINE (their call).
    The TRVZB setpoint drive writes a setpoint to an autonomous TRV — its
    own loop is the safety layer, so it must fire even when healthy is
    False. A plain position actuator stays board-gated: HCC holding a
    motor position without supervision is the risk the gate exists for."""
    c = _controller(True, current_val=40)

    trvzb = _zone(entity="number.office_trv_valve_opening_degree")
    trvzb.heater_control = "valve"
    trvzb.valve_direct_active = lambda: True
    trvzb._trv_closing_entity = lambda: "number.office_trv_valve_closing_degree"
    trvzb.valve_pin_tick = AsyncMock()
    trvzb.valve_apply = Mock()
    asyncio.run(c._zone_dispatch_tick(trvzb, NOW, healthy=False))
    trvzb.valve_apply.assert_called_once()

    plain = _zone(entity="number.kitchen_valve")
    plain.heater_control = "valve"
    plain.valve_direct_active = lambda: True
    plain._trv_closing_entity = lambda: None   # a plain position actuator
    plain.valve_pin_tick = AsyncMock()
    plain.valve_apply = Mock()
    asyncio.run(c._zone_dispatch_tick(plain, NOW, healthy=False))
    plain.valve_apply.assert_not_called()

    # with the board healthy both drive
    plain.valve_apply.reset_mock()
    asyncio.run(c._zone_dispatch_tick(plain, NOW, healthy=True))
    plain.valve_apply.assert_called_once()
