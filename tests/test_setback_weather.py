"""Gates for weather-tagged learning (feature 11)."""
import time

from custom_components.home_climate_control.setback import SetbackLearner, _RoomState


def _learner_with_samples(samples):
    learner = SetbackLearner(None, enabled=True)
    st = _RoomState()
    st.cycles = 10
    st.samples = samples
    st.warm_ema = 2.0
    learner.rooms["Master"] = st
    return learner


def test_conditions_match_selects_frost_samples():
    # a frost-night recovery (slow) and a mild-day recovery (fast)
    now = time.time()
    learner = _learner_with_samples([
        {"ts": now - 86400, "warm": 1.0, "outdoor": -2.0, "flow": 40.0},
        {"ts": now - 3600, "warm": 4.0, "outdoor": 9.0, "flow": 45.0},
    ])
    rate_frost = learner._matched_rate(learner.rooms["Master"], outdoor=-2.0, flow_sp=40.0)
    rate_mild = learner._matched_rate(learner.rooms["Master"], outdoor=9.0, flow_sp=45.0)
    # asking about frost must lean to the frost measurement, and vice versa
    assert rate_frost < rate_mild
    assert rate_frost < 2.5
    assert rate_mild > 3.0


def test_no_conditions_weights_all_samples_equally():
    now = time.time()
    learner = _learner_with_samples([
        {"ts": now - 86400, "warm": 1.0, "outdoor": -2.0, "flow": 40.0},
    ])
    # no conditions → every sample weighs the same: the matched average
    # (1.0) blended with the all-weather EMA (2.0)
    rate = learner._matched_rate(learner.rooms["Master"], outdoor=None, flow_sp=None)
    assert abs(rate - 1.3) < 0.01


def test_offset_for_uses_conditions():
    now = time.time()
    learner = _learner_with_samples([
        {"ts": now - 86400, "warm": 1.0, "outdoor": -2.0, "flow": 40.0},
        {"ts": now - 3600, "warm": 5.0, "outdoor": 9.0, "flow": 45.0},
    ])
    frost = learner.offset_for("Master", -2.0, dead_time_s=600, outdoor=-2.0, flow_sp=40.0)
    mild = learner.offset_for("Master", -2.0, dead_time_s=600, outdoor=9.0, flow_sp=45.0)
    # the semantics: a SLOW recovery (frost sample) earns a SHALLOWER
    # setback (closer to 0); a fast recovery earns a deeper one
    assert frost > mild
    # and both stay inside the learned bounds
    assert -5.0 <= frost <= -1.0
    assert -5.0 <= mild <= -1.0
