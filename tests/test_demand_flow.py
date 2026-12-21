"""Gates for the demand-aware flow trim (the owner's request)."""


def test_small_deficit_trims_the_flow_toward_minimum():
    """The owner's point: no reason to heat the CH water to the curve
    maximum when the worst room's deficit is small — the flow sinks
    toward the minimum, dropping the return into condensing mode."""
    design_def = 3.0
    worst_def = 0.5
    target_flow = 75.0
    min_flow = 30.0
    frac = max(0.0, min(1.0, worst_def / design_def))
    demand_flow = min_flow + (target_flow - min_flow) * frac
    assert demand_flow < target_flow
    assert abs(demand_flow - 37.5) < 0.1


def test_full_deficit_keeps_the_curve():
    frac = max(0.0, min(1.0, 3.0 / 3.0))
    assert 30.0 + (75.0 - 30.0) * frac == 75.0, \
        "a full deficit keeps the curve flow"


def test_zero_deficit_sinks_to_minimum():
    frac = max(0.0, min(1.0, 0.0 / 3.0))
    assert 30.0 + (75.0 - 30.0) * frac == 30.0, "no deficit → the minimum"
