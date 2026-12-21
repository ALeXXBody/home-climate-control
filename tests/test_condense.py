"""Gates for the DHW gate on the condensing pull (the CH-protection fix)."""
from custom_components.home_climate_control.condense import condense_pull


def test_dhw_active_blocks_the_pull():
    """While the boiler diverts to DHW, the return reading is the DHW
    circuit's — the pull must not shave the CH flow on it, even when
    the return reads high and the deficit is small."""
    flow, applied = condense_pull(
        70.0, 49.0, min_flow=30.0, worst_deficit_c=1.0, dhw_active=True)
    assert flow == 70.0 and applied == 0.0, \
        "the DHW-era return must not modulate the CH flow"


def test_pull_still_works_without_dhw():
    # the deficit within the pull range (a big deficit blocks the pull
    # by design — the rooms need the heat)
    flow, applied = condense_pull(
        70.0, 49.0, min_flow=30.0, worst_deficit_c=0.3, dhw_active=False)
    assert applied > 0.0, "the condensing pull works when the CH return is real"
    assert flow == 70.0 - applied
