"""Route monitor — the engine that watches a room's trajectory.

Host-tested like coast.py: the state machine, the cause ranking, the
hysteresis and cooldowns, the auto-apply gates. Ticks are simulated the
way the zone feeds it: one call per cycle.
"""
import sys
from pathlib import Path

import importlib.util

spec = importlib.util.spec_from_file_location(
    "route_monitor",
    Path(__file__).resolve().parent.parent
    / "custom_components" / "home_climate_control" / "route_monitor.py",
)
rm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rm)

H = 3600.0
STEP = 300.0  # one tick per 5 min, like the zone's cadence


def _ring(mon, hours, start=15.0, rise_cph=1.0, valve=80.0, t0=0.0):
    """Pre-fill a monitor's ring with a steady ramp."""
    for i in range(int(hours * 12)):
        ts = t0 + i * STEP
        mon._ring.append((ts, start + rise_cph * (ts - t0) / H, valve))


def _ticks(m, t_from, t_to, temp, target, valve, **kw):
    """Feed the monitor one tick at a time; return the LAST card list."""
    cards: list = []
    ts = t_from
    while ts <= t_to:
        cards = m.feed(ts, temp=temp, target=target, valve=valve,
                       heating=kw.pop("heating", valve is not None and valve >= rm.DEMAND_VALVE_PCT),
                       **kw)
        ts += STEP
    return cards


# ------------------------------------------------------------------ plateau
def test_plateau_fires_when_flat_with_demand():
    m = rm.RouteMonitor("Lounge")
    _ring(m, 2.0, start=17.0, rise_cph=0.0, valve=45.0)
    cards = _ticks(m, 2 * H, 3 * H, 17.0, 20.0, 45.0,
                   flow_pinned=False, valve_cap=None, heating=False)
    assert cards and cards[0]["id"] == "plateau_distribution"


def test_plateau_ceiling_diagnosis_when_flow_pinned():
    m = rm.RouteMonitor("Lounge")
    _ring(m, 2.0, start=17.0, rise_cph=0.0, valve=45.0)
    cards = _ticks(m, 2 * H, 3 * H, 17.0, 20.0, 45.0,
                   heating=True, flow_pinned=True, flow_cap=45.0,
                   valve_cap=None, outdoor=2.0)
    assert cards[0]["id"] == "plateau_ceiling"
    assert cards[0]["evidence"]["outdoor_c"] == 2.0


def test_plateau_roomcap_diagnosis_and_auto_ok():
    m = rm.RouteMonitor("Master")
    _ring(m, 2.0, start=17.0, rise_cph=0.0, valve=53.0)
    cards = _ticks(m, 2 * H, 3 * H, 17.0, 20.0, 53.0,
                   heating=True, flow_pinned=False, valve_cap=53.0)
    card = cards[0]
    assert card["id"] == "plateau_roomcap"
    assert card["auto_ok"] is True
    assert card["evidence"]["valve_cap_pct"] == 53.0


def test_plateau_needs_45min_of_flatness():
    m = rm.RouteMonitor("Lounge")
    _ring(m, 0.5, start=17.0, rise_cph=0.0, valve=45.0)
    assert _ticks(m, 0.5 * H, 0.9 * H, 17.0, 20.0, 45.0,
                  heating=True, flow_pinned=False, valve_cap=None) == []


def test_plateau_does_not_fire_when_rising():
    m = rm.RouteMonitor("Lounge")
    _ring(m, 2.0, start=17.0, rise_cph=1.2, valve=45.0)
    cards = _ticks(m, 2 * H, 3 * H, 19.4, 20.0, 45.0,
                   heating=True, flow_pinned=False, valve_cap=None)
    assert cards == []


def test_plateau_clears_and_cooldowns():
    m = rm.RouteMonitor("Lounge")
    _ring(m, 2.0, start=17.0, rise_cph=0.0, valve=45.0)
    assert _ticks(m, 2 * H, 3 * H, 17.0, 20.0, 45.0,
                  heating=True, flow_pinned=False, valve_cap=None)
    # the heat lands: room reaches the dial → card clears
    _ring(m, 1.0, start=19.0, rise_cph=1.0, valve=45.0, t0=3 * H)
    assert _ticks(m, 3 * H, 4 * H, 20.0, 20.0, 45.0,
                  heating=False, flow_pinned=False, valve_cap=None) == []
    # relapse inside the cooldown (clock started at the 3.0 h clear, so
    # silence runs until 9.0 h) stays quiet
    _ring(m, 6.0, start=17.0, rise_cph=0.0, valve=45.0, t0=4.2 * H)
    assert _ticks(m, 4.2 * H, 8.7 * H, 17.0, 20.0, 45.0,
                  heating=True, flow_pinned=False, valve_cap=None) == []
    # past the cooldown it speaks again
    cards = _ticks(m, 9.0 * H, 9.6 * H, 17.0, 20.0, 45.0,
                   heating=True, flow_pinned=False, valve_cap=None)
    assert cards and cards[0]["id"] == "plateau_distribution"


# ---------------------------------------------------------------- slow rise
def test_slow_rise_fires_against_own_capability():
    m = rm.RouteMonitor("Office")
    _ring(m, 8.0, start=15.0, rise_cph=2.0, valve=80.0)   # proven capability
    _ring(m, 1.0, start=31.0, rise_cph=0.2, valve=80.0, t0=8 * H)
    cards = _ticks(m, 8 * H, 9.2 * H, 31.2, 34.0, 80.0,
                   heating=True, flow_pinned=False, valve_cap=None)
    ids = [c["id"] for c in cards]
    assert "slow_rise" in ids
    card = [c for c in cards if c["id"] == "slow_rise"][0]
    assert card["evidence"]["capable_cph"] >= 1.0
    assert card["evidence"]["rise_cph"] < 0.5 * card["evidence"]["capable_cph"]


def test_slow_rise_silent_while_learning():
    m = rm.RouteMonitor("New room")
    _ring(m, 1.0, start=15.0, rise_cph=0.2, valve=80.0)  # too little history
    assert _ticks(m, 1.0 * H, 2.0 * H, 15.3, 21.0, 80.0,
                  heating=True, flow_pinned=False, valve_cap=None) == []


# -------------------------------------------------------------------- coast
def test_coast_card_explains_overshoot():
    m = rm.RouteMonitor("MBR")
    _ring(m, 0.5, start=20.0, rise_cph=0.05, valve=0.0)
    cards = _ticks(m, 0.5 * H, 1.0 * H, 22.5, 20.0, 0.0,
                   heating=False, coast_deg=3.0, early_stop_sp=17.0)
    card = [c for c in cards if c["id"] == "coast"][0]
    assert "coast" in card["title"].lower()
    assert card["evidence"]["coast_deg"] == 3.0
    assert "17.0" in card["detail"]


def test_coast_card_clears_when_back_on_target():
    m = rm.RouteMonitor("MBR")
    _ring(m, 0.5, start=20.0, rise_cph=0.05, valve=0.0)
    _ticks(m, 0.5 * H, 1.0 * H, 22.5, 20.0, 0.0,
           heating=False, coast_deg=3.0, early_stop_sp=17.0)
    _ring(m, 2.0, start=22.0, rise_cph=-0.5, valve=0.0, t0=1.2 * H)
    cards = _ticks(m, 1.2 * H, 3.2 * H, 20.1, 20.0, 0.0,
                   heating=False, coast_deg=3.0, early_stop_sp=17.0)
    assert [c for c in cards if c["id"] == "coast"] == []


# ------------------------------------------------------- persistence / auto
def test_persistence_roundtrip():
    m = rm.RouteMonitor("MBR")
    _ring(m, 2.0, start=17.0, rise_cph=0.0, valve=53.0)
    _ticks(m, 2 * H, 3 * H, 17.0, 20.0, 53.0,
           heating=True, flow_pinned=False, valve_cap=53.0)
    m.mark_auto("plateau_roomcap", 3 * H)
    m2 = rm.RouteMonitor("MBR")
    m2.from_state(m.to_state())
    assert len(m2._ring) == len(m._ring)
    assert m2._last_auto["plateau_roomcap"] == 3 * H


def test_auto_due_gates_24h():
    m = rm.RouteMonitor("MBR")
    assert m.auto_due("plateau_roomcap", 0.0) is True
    m.mark_auto("plateau_roomcap", 10 * H)
    assert m.auto_due("plateau_roomcap", 10 * H + 5 * H) is False
    assert m.auto_due("plateau_roomcap", 10 * H + rm.AUTO_REAPPLY_S) is True


# ------------------------------------------------- import-surface regression
# The coast wiring once shipped calling CoastTracker()/early_stop_push()
# with no import in zone.py — 763 green tests and a NameError waiting at
# the first zone attach. These names must exist on the module, always.
def test_zone_symbol_surface():
    import custom_components.home_climate_control.zone as z
    for name in ("CoastTracker", "early_stop_push", "restore_push",
                 "RouteMonitor", "CAP_STEP_PCT"):
        assert getattr(z, name, None) is not None, f"zone.py missing {name}"


# ---------------------------------------------------------------- coast_idle
def test_over_target_with_shut_valve_gets_explained():
    """The state the owner fought for days: over the dial, valve shut,
    no demand — the monitor EXPLAINS it instead of staying silent."""
    m = rm.RouteMonitor("MBR")
    _ring(m, 0.5, start=23.0, rise_cph=0.0, valve=0.0)
    cards = _ticks(m, 0.5 * H, 0.6 * H, 23.0, 20.0, 0.0,
                   heating=False, coast_deg=0.0)
    assert [c for c in cards if c["id"] == "coast_idle"] == []   # < 10 min
    cards = _ticks(m, 0.6 * H, 1.2 * H, 23.0, 20.0, 0.0,
                   heating=False, coast_deg=0.0)
    card = [c for c in cards if c["id"] == "coast_idle"][0]
    assert "coasting down" in card["title"]
    assert card["action"] == "none"


def test_coast_idle_clears_when_back_on_target():
    m = rm.RouteMonitor("MBR")
    _ring(m, 0.5, start=23.0, rise_cph=0.0, valve=0.0)
    _ticks(m, 0.5 * H, 1.2 * H, 23.0, 20.0, 0.0,
           heating=False, coast_deg=0.0)
    _ring(m, 1.0, start=20.0, rise_cph=0.0, valve=0.0, t0=1.4 * H)
    cards = _ticks(m, 1.4 * H, 2.6 * H, 20.1, 20.0, 0.0,
                   heating=False, coast_deg=0.0)
    assert [c for c in cards if c["id"] == "coast_idle"] == []


def test_coast_idle_stays_silent_while_the_learned_coast_speaks():
    m = rm.RouteMonitor("MBR")
    _ring(m, 0.5, start=23.0, rise_cph=0.0, valve=0.0)
    cards = _ticks(m, 0.5 * H, 1.2 * H, 23.0, 20.0, 0.0,
                   heating=False, coast_deg=3.0, early_stop_sp=17.0)
    ids = [c["id"] for c in cards]
    assert "coast" in ids and "coast_idle" not in ids


# ------------------------------------------------ the full valve-direct chain
def test_valve_direct_starvation_chain_end_to_end():
    """THE scenario the owner lived: a valve-direct room starving — below
    the dial, valve pinned at the 15% floor, TRV reporting idle (HCC
    bypasses its brain). The chain must work: detect → card with the
    auto-fix marked → the fix is the medicine (raise the position)."""
    m = rm.RouteMonitor("Office")
    _ring(m, 2.0, start=20.3, rise_cph=0.0, valve=15.0)
    # force_demand = what the zone passes in valve-direct mode
    cards = _ticks(m, 2 * H, 3 * H, 20.3, 21.0, 15.0,
                   heating=False, flow_pinned=False, valve_cap=15.0,
                   force_demand=True)
    card = cards[0]
    assert card["id"] == "plateau_roomcap", card
    assert card["auto_ok"] is True          # the fix is actionable
    assert card["evidence"]["valve_cap_pct"] == 15.0
    # the medicine: raising the position above the pinned floor
    assert card["evidence"]["valve_pct"] == 15.0


# ---------------------------------------------------------------- travel
def test_travel_guard_fires_on_a_stuck_closing_degree():
    """The live incident: closing degree stuck at 0. Per the OFFICIAL
    Sonoff doc, closing 0 = 'fully opened when it is closed' — the
    radiator keeps passing water forever. The guard must flag it."""
    m = rm.RouteMonitor("Office")
    _ring(m, 0.5, start=21.0, rise_cph=0.0, valve=100.0)
    cards = _ticks(m, 0.5 * H, 0.7 * H, 21.0, 21.0, 100.0,
                   heating=False, travel_open=100.0, travel_close=0.0)
    card = [c for c in cards if c["id"] == "travel"][0]
    assert card["auto_ok"] is True
    assert "passing water" in card["detail"]


def test_travel_guard_silent_at_the_factory_full_travel():
    """Factory default 100/100 IS the correct full travel per the
    official doc: opens fully when it opens, closes fully when it
    closes. The guard must stay silent."""
    m = rm.RouteMonitor("Office")
    _ring(m, 0.5, start=21.0, rise_cph=0.0, valve=100.0)
    cards = _ticks(m, 0.5 * H, 0.7 * H, 21.0, 21.0, 100.0,
                   heating=False, travel_open=100.0, travel_close=100.0)
    assert [c for c in cards if c["id"] == "travel"] == []


def test_travel_guard_flags_a_low_opening_limit():
    m = rm.RouteMonitor("Office")
    _ring(m, 0.5, start=21.0, rise_cph=0.0, valve=15.0)
    cards = _ticks(m, 0.5 * H, 0.7 * H, 21.0, 21.0, 15.0,
                   heating=False, travel_open=15.0, travel_close=85.0)
    card = [c for c in cards if c["id"] == "travel"][0]
    assert card["evidence"]["opening_limit"] == 15.0
    assert card["evidence"]["closing_limit"] == 85.0


def test_travel_guard_needs_a_device():
    m = rm.RouteMonitor("Office")
    _ring(m, 0.5, start=21.0, rise_cph=0.0, valve=15.0)
    cards = _ticks(m, 0.5 * H, 0.7 * H, 21.0, 21.0, 15.0,
                   heating=False, travel_open=None, travel_close=None)
    assert [c for c in cards if c["id"] == "travel"] == []
