"""Pressure watch — pure trend evaluation + sample hygiene (2026-12-04)."""
import datetime as dt

from custom_components.home_climate_control.pressure_watch import (
    PressureWatch,
    evaluate_pressure,
)


def _days(day0, values):
    """day0 (ISO date) + one explicit pressure value per day."""
    d0 = dt.date.fromisoformat(day0)
    return {
        (d0 + dt.timedelta(days=i)).isoformat(): round(v, 3)
        for i, v in enumerate(values)
    }


def test_empty_history_is_quiet():
    facts = evaluate_pressure({})
    assert facts["latest"] is None and not facts["low_now"]
    assert not facts["slow_loss"] and facts["topups_30d"] == 0


def test_low_now_flags_below_floor():
    facts = evaluate_pressure({"2026-12-01": 0.6})
    assert facts["low_now"] and facts["latest"] == 0.6
    assert evaluate_pressure({"2026-12-01": 1.1})["low_now"] is False


def test_slow_loss_needs_a_week():
    # 0.4 bar lost in 3 days → no flag (window not met)
    days = _days("2026-12-01", [1.4, 1.267, 1.134, 1.0])
    assert evaluate_pressure(days)["slow_loss"] is False
    # 0.3+ bar over a ≥7-day span (8 daily samples) → flag
    days = _days("2026-11-25", [1.4, 1.357, 1.314, 1.271, 1.228,
                                1.185, 1.142, 1.099])
    facts = evaluate_pressure(days)
    assert facts["slow_loss"] is True
    # stable pressure → no flag
    days = _days("2026-11-25", [1.2] * 8)
    assert evaluate_pressure(days)["slow_loss"] is False


def test_topups_count_rises():
    # two 0.2 rises in the last 30 days
    days = _days("2026-11-05", [0.9, 1.1, 1.05, 1.25, 1.25, 1.25])
    assert evaluate_pressure(days)["topups_30d"] == 2
    # flat → none
    days = _days("2026-11-05", [1.2] * 8)
    assert evaluate_pressure(days)["topups_30d"] == 0


def test_observe_junk_is_rejected():
    w = PressureWatch(None)
    assert w.observe(None) is False
    assert w.observe(0.0) is False      # frozen/implausible
    assert w.observe(-0.4) is False
    assert w.observe(99.0) is False     # outside any sealed system
    assert w.days == {}
    assert w.observe(1.2) is True       # a real reading lands
    assert w.observe(1.2) is False      # same value: no change


def test_observe_prunes_old_days():
    w = PressureWatch(None)
    old = dt.date(2026, 1, 1)
    for i in range(60):
        w.days[(old + dt.timedelta(days=i)).isoformat()] = 1.0 + i * 0.001
    assert w.observe(1.3, now=dt.datetime(2026, 3, 5).timestamp()) is True
    assert len(w.days) <= 45
