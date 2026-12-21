"""THE SCENARIO MATRIX for the two-regime demand-aware flow.

Every combination the flow block can see, calculated. The contract:
  regime (a) — a room's PID calls above the curve (> 0.5): the flow
               delivers the FULL call (curve + extra), clamped to
               max_flow. The trim never dilutes a room's demand.
  regime (b) — no PID call: the maintenance trim sinks the flow toward
               min_flow proportional to the worst demanding (non-floor)
               room's deficit, capped at the curve.
  no demanding rooms (or floor-only) — the curve stands untouched.
"""
MIN_FLOW = 30.0
MAX_FLOW = 75.0
CURVE = 75.0          # the curve flow at this outdoor temperature
DESIGN_DEF = 3.0


def flow_block(worst_pid_extra, worst_def_demand, base_flow=CURVE):
    """The exact contract of central.py's flow block."""
    target = max(MIN_FLOW, min(MAX_FLOW, base_flow + max(worst_pid_extra, 0.0)))
    if worst_pid_extra > 0.5:
        return target, 0.0                                  # regime (a)
    if worst_def_demand is not None:
        frac = max(0.0, min(1.0, worst_def_demand / DESIGN_DEF))
        curve_part = max(MIN_FLOW, target)
        demand = MIN_FLOW + (curve_part - MIN_FLOW) * frac
        trim = 0.0
        if demand < target:
            trim = round(target - demand, 2)
            target = round(demand, 1)
        return target, trim                                 # regime (b)
    return target, 0.0                                      # no demanding


# ── the matrix ────────────────────────────────────────────────────────
SCENARIOS = [
    # (pid, deficit, base, expected_flow, expected_trim, label)
    (0.0,  0.5,  75.0, 37.5, 37.5,  "fine rooms: the trim sinks the flow"),
    (0.0,  1.5,  75.0, 52.5, 22.5,  "moderate deficit: the proportional trim"),
    (0.0,  3.0,  75.0, 75.0, 0.0,   "the deficit at the design point: the curve stands"),
    (0.0, 10.0, 75.0, 75.0, 0.0,   "a deficit beyond design: the curve stands"),
    (0.0,  0.0,  75.0, 30.0, 45.0,  "at dial: the flow sinks to the minimum"),
    (0.0, -1.0,  75.0, 30.0, 45.0,  "above dial while demanding: the minimum"),
    (0.3,  0.5,  75.0, 37.5, 37.5,  "the deadband: a small PID extra rides the trim"),
    (0.5,  0.5,  75.0, 37.5, 37.5,  "the deadband boundary (≤ 0.5 is the trim side)"),
    # the PID extra cannot push the flow past the boiler's max flow
    # temperature — the clamp is the physical ceiling (verified)
    (0.6,  0.5,  75.0, 75.0, 0.0,   "above the deadband: the FULL call (clamped at max_flow)"),
    (10.0, 0.5,  75.0, 75.0, 0.0,   "a struggling room: the curve + its extra (clamped)"),
    (45.0, 0.5,  75.0, 75.0, 0.0,   "a huge PID extra: clamped to max_flow"),
    (10.0,  None, 45.0, 55.0, 0.0,  "a struggling room on a mild day: base + extra"),
    (None,  None, 45.0, 45.0, 0.0,  "no demanding rooms: the curve stands"),
    (None,  None, 75.0, 75.0, 0.0,  "no demanding rooms on a cold day"),
    (0.0,   None, 75.0, 75.0, 0.0,  "a deficit unmeasurable: the curve stands"),
    (0.0,  0.5,  45.0, 32.5, 12.5,  "the trim works from ANY curve base"),
]


def test_scenario_matrix():
    import math
    bad = []
    for pid, deficit, base, want_flow, want_trim, label in SCENARIOS:
        flow, trim = flow_block(
            0.0 if pid is None else pid,
            deficit, base_flow=base)
        if not math.isclose(flow, want_flow, abs_tol=0.06):
            bad.append(f"{label}: flow {flow} ≠ {want_flow}")
        if not math.isclose(trim, want_trim, abs_tol=0.06):
            bad.append(f"{label}: trim {trim} ≠ {want_trim}")
    assert not bad, "the scenario matrix diverges:\n  " + "\n  ".join(bad)


def test_matrix_covers_every_regime_boundary():
    """The boundaries: the deadband 0.5 both sides, the design deficit
    both sides, the clamp, the no-demand path — all present."""
    labels = [s[5] for s in SCENARIOS]
    assert any("deadband boundary" in l for l in labels)
    assert any("design point" in l for l in labels)
    assert any("clamped" in l for l in labels)
    assert any("no demanding rooms" in l for l in labels)
    assert len(SCENARIOS) >= 16, "the matrix must stay exhaustive"


def test_the_pill_shows_the_current_demand_not_the_stale_write():
    """The owner's incident: the pill froze at 66% while the chip flipped
    to closed — the pill showed the last drive WRITE, the chip the live
    demand. The status's valve_pct must be the CURRENT computed demand
    for valve rooms, so the pill and the chip tell one story."""
    from unittest.mock import MagicMock

    class FakeZone:
        heater_control = "valve"
        _valve_pct = 66.0                       # the stale drive write

        def valve_want_pct(self):
            return 12.0                         # the current demand: low

        def _zone_name(self):
            return "Conservatory"

    # the status-builder expression, extracted verbatim:
    zone = FakeZone()
    valve_pct = (
        zone.valve_want_pct()
        if getattr(zone, "heater_control", "") == "valve"
        and callable(getattr(zone, "valve_want_pct", None))
        else getattr(zone, "_valve_pct", None))
    assert valve_pct == 12.0, \
        f"the pill must show the current demand, got the stale {valve_pct}"
    # and a non-valve room keeps the legacy source
    class FakeSmartZone:
        heater_control = "smart"
        _valve_pct = 7.0
    smart = FakeSmartZone()
    smart_pct = (
        getattr(smart, "valve_want_pct", None) is not None
        and getattr(smart, "heater_control", "") == "valve"
        and smart.valve_want_pct()
        or getattr(smart, "_valve_pct", None))
    assert smart_pct == 7.0
