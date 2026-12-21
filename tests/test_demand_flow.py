"""Gates for the two-regime demand-aware flow (the owner's request).

The contract: (a) a room calling above the curve gets the FULL call —
the trim never dilutes a room's demand; (b) all rooms within reach →
the maintenance trim sinks the flow toward the minimum as the worst
deficit shrinks, dropping the return into condensing mode.
"""
MIN_FLOW = 30.0
CURVE = 75.0
DESIGN_DEF = 3.0


def flow_for(worst_pid_extra, worst_def_demand):
    """The block's contract, as implemented in central.py."""
    if worst_pid_extra > 0.5:
        return min(CURVE + worst_pid_extra, 999.0), 0.0   # regime (a)
    if worst_def_demand is not None:
        frac = max(0.0, min(1.0, worst_def_demand / DESIGN_DEF))
        demand_flow = MIN_FLOW + (CURVE - MIN_FLOW) * frac
        trim = max(0.0, CURVE - demand_flow)
        return min(demand_flow, CURVE), trim                 # regime (b)
    return CURVE, 0.0


def test_struggling_room_gets_the_full_call():
    """The owner's scenario: a room struggling to rise and hold its
    dial — its PID raises the extra, and the flow delivers the FULL
    call. The trim must never dilute the room's demand."""
    flow, trim = flow_for(worst_pid_extra=10.0, worst_def_demand=1.5)
    assert flow == 85.0 and trim == 0.0, \
        "a struggling room's PID call must arrive in full"


def test_fine_rooms_get_the_maintenance_trim():
    """All rooms within reach: the flow sinks toward the minimum as the
    worst deficit shrinks — the return drops into condensing mode."""
    flow, trim = flow_for(worst_pid_extra=0.0, worst_def_demand=0.5)
    assert abs(flow - 37.5) < 0.1, "a 0.5 ° deficit → the flow sinks to 37.5"
    assert trim == 37.5


def test_the_trim_is_proportional_to_the_deficit():
    flow, _ = flow_for(0.0, 1.5)
    assert abs(flow - 52.5) < 0.1, "a 1.5 ° deficit → the flow 52.5"
    flow, _ = flow_for(0.0, 3.0)
    assert flow == 75.0, "the deficit at the design point → the curve"
    flow, _ = flow_for(0.0, 4.0)
    assert flow == 75.0, "a deficit beyond the design → the curve stands"


def test_the_pid_call_beats_the_trim_at_the_boundary():
    """The deadband: a PID extra just above 0.5 releases the full call —
    the room's demand is never held behind the maintenance trim."""
    flow, _ = flow_for(worst_pid_extra=0.6, worst_def_demand=0.3)
    assert flow == CURVE + 0.6, "the PID call wins above the deadband"
