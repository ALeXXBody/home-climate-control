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
    temps = {k: 20.0 for k in days}   # the same CH temperature throughout
    out = evaluate_pressure(dict(days), latest=1.15, temps=dict(temps))
    assert out["floors_comparable"] is True
    assert out["slow_loss"] is True, "the floor falling ≥0.3 over 7+ days = a leak"


def test_real_topup_is_a_sustained_step():
    """A real refill: the floor steps ≥0.3 bar and holds — at the SAME
    CH temperature (the owner's requirement)."""
    days = {"2026-12-01": 1.50, "2026-12-02": 1.50, "2026-12-03": 1.50,
            "2026-12-04": 1.50, "2026-12-05": 1.90, "2026-12-06": 1.90,
            "2026-12-07": 1.90}
    temps = {"2026-12-04": 18.0, "2026-12-05": 18.0, "2026-12-06": 18.0,
             "2026-12-07": 18.0}
    out = evaluate_pressure(dict(days), latest=1.90, temps=dict(temps))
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


def test_floor_drop_with_a_temp_drop_is_weather_not_a_leak():
    """The owner's requirement: the floors are compared only at
    near-equal CH temperatures. The floor fell 0.4 — but the resting
    water cooled 6° with it: weather, not a leak."""
    days = {"2026-12-01": 1.60, "2026-12-02": 1.60, "2026-12-03": 1.60,
            "2026-12-04": 1.60, "2026-12-05": 1.60, "2026-12-06": 1.60,
            "2026-12-07": 1.60, "2026-12-08": 1.60,
            "2026-12-09": 1.20, "2026-12-10": 1.20, "2026-12-11": 1.20}
    temps = {"2026-12-01": 20.0, "2026-12-08": 20.0,
             "2026-12-09": 14.0, "2026-12-10": 14.0, "2026-12-11": 14.0}
    out = evaluate_pressure(dict(days), latest=1.20, temps=dict(temps))
    assert out["slow_loss"] is False, \
        "the floor fell with the temperature — weather, not a leak"
    # the scan CORRECTLY finds the same-temp comparable pair inside the
    # window (12-01 → 12-08, both at 20 °C, the floor flat)
    assert out["floors_comparable"] is True
    assert out.get("compared_pair") == ["2026-12-01", "2026-12-08"]


def test_floor_drop_at_the_same_temp_is_a_leak():
    days = {"2026-12-01": 1.60, "2026-12-02": 1.60, "2026-12-03": 1.60,
            "2026-12-04": 1.60, "2026-12-05": 1.60, "2026-12-06": 1.60,
            "2026-12-07": 1.60, "2026-12-08": 1.60,
            "2026-12-09": 1.20, "2026-12-10": 1.20, "2026-12-11": 1.20}
    temps = {"2026-12-01": 20.0, "2026-12-08": 20.0,
             "2026-12-09": 20.0, "2026-12-10": 20.0, "2026-12-11": 20.0}
    out = evaluate_pressure(dict(days), latest=1.20, temps=dict(temps))
    assert out["floors_comparable"] is True
    assert out["slow_loss"] is True, \
        "the floor fell 0.4 at the SAME temperature = a real leak"


def test_topup_step_must_hold_at_the_same_temperature():
    days = {"2026-12-01": 1.50, "2026-12-02": 1.50, "2026-12-03": 1.50,
            "2026-12-04": 1.50, "2026-12-05": 1.90, "2026-12-06": 1.90,
            "2026-12-07": 1.90}
    temps = {"2026-12-01": 18.0, "2026-12-04": 18.0,
             "2026-12-05": 26.0, "2026-12-06": 26.0, "2026-12-07": 26.0}
    out = evaluate_pressure(dict(days), latest=1.90, temps=dict(temps))
    assert out["topups_30d"] == 0, \
        "the step came with a 8° temperature rise — thermal, not a refill"
