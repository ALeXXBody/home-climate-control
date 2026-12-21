"""Gates for the static-floor pressure watch (the false-topups fix)."""
import pytest
from custom_components.home_climate_control.pressure_watch import (
    PressureWatch, evaluate_pressure)


def test_thermal_swing_is_not_a_topup():
    """The false-alarm incident: raw day-over-day deltas counted three
    "top-ups" that were thermal swings. With the static-floor method the
    same swings produce ZERO top-ups and NO leak verdict."""
    days = {"2026-12-01": 1.60, "2026-12-02": 1.90, "2026-12-03": 1.55,
            "2026-12-04": 1.85, "2026-12-05": 1.60, "2026-12-06": 1.90,
            "2026-12-07": 1.55, "2026-12-08": 1.60}
    out = evaluate_pressure(dict(days), latest=1.60)
    assert out["topups_30d"] == 0, "thermal swings are not refills"
    assert out["slow_loss"] is False
    assert out["floor"] == 1.55


def test_real_leak_drags_the_floor():
    days = {f"2026-12-{d:02d}": 1.60 - 0.05 * (d - 1)
            for d in range(1, 11)}
    out = evaluate_pressure(dict(days), latest=1.15)
    assert out["slow_loss"] is True, "the floor falling ≥0.3 over 7+ days = a leak"


def test_real_topup_is_a_sustained_step():
    days = {"2026-12-01": 1.50, "2026-12-02": 1.50, "2026-12-03": 1.50,
            "2026-12-04": 1.90, "2026-12-05": 1.90, "2026-12-06": 1.90,
            "2026-12-07": 1.90}
    out = evaluate_pressure(dict(days), latest=1.90)
    assert out["topups_30d"] >= 1, "a sustained step = a real refill"


def test_a_one_day_step_that_returns_is_not_a_refill():
    days = {"2026-12-01": 1.50, "2026-12-02": 1.50, "2026-12-03": 1.85,
            "2026-12-04": 1.50, "2026-12-05": 1.50, "2026-12-06": 1.50,
            "2026-12-07": 1.50}
    out = evaluate_pressure(dict(days), latest=1.50)
    assert out["topups_30d"] == 0, "a spike that returns = thermal, not a refill"


def test_observe_tracks_the_day_minimum():
    w = PressureWatch(None)
    w._loaded = True
    assert w.observe(1.8, now=1000.0) is True
    assert w.observe(1.5, now=1100.0) is True   # the floor moves down
    assert w.observe(1.7, now=1200.0) is False  # it does not move up
    assert w.days["1970-01-01"] == 1.5
