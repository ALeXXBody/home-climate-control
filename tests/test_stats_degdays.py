"""Degree-day efficiency in the statistics (2026-12-04).

Days list rows carry degdays/kwh_per_dd (base 15.5 °C, UK billing
convention); the summary carries the 30-day kWh/°D. Days with fewer
than 1 degree-day (warm days) are excluded from the normalised number
— raw kWh stays visible instead of a meaningless ratio.
"""
from unittest.mock import MagicMock

from custom_components.home_climate_control.stats import HccStats


def _stats_with_days(mapping: dict[str, float]) -> HccStats:
    s = HccStats(None)
    for day, out_avg in mapping.items():
        s.days[day] = {
            "gas_kwh": 100.0, "cost": 0.0, "degmin": 0.0,
            "out_sum": out_avg * 100, "out_n": 100.0,
            "out_min": out_avg - 2, "out_max": out_avg + 2,
            "burner_s": 0.0, "ch_s": 0.0,
            "flow_sum": 0.0, "flow_n": 0.0, "max_demand": 0.0,
        }
    return s


def test_rows_carry_degree_days():
    s = _stats_with_days({"2026-12-01": 5.0, "2026-12-02": 15.0})
    rows = {r["day"]: r for r in s.days_list()}
    # 15.5 - 5.0 = 10.5 DD; 100 kWh / 10.5 = 9.52
    assert rows["2026-12-01"]["degdays"] == 10.5
    assert rows["2026-12-01"]["kwh_per_dd"] == 9.52
    # 15.5 - 15.0 = 0.5 DD → below the 1 DD floor, ratio suppressed
    assert rows["2026-12-02"]["degdays"] == 0.5
    assert rows["2026-12-02"]["kwh_per_dd"] is None


def test_warm_day_is_excluded():
    s = _stats_with_days({"2026-07-01": 20.0})
    rows = s.days_list()
    assert rows[0]["degdays"] == 0.0
    assert rows[0]["kwh_per_dd"] is None


def test_day_without_outdoor_carries_none():
    s = HccStats(None)
    s.days["2026-12-01"] = {
        "gas_kwh": 100.0, "cost": 0.0, "degmin": 0.0,
        "out_sum": 0.0, "out_n": 0.0,
        "out_min": None, "out_max": None,
        "burner_s": 0.0, "ch_s": 0.0,
        "flow_sum": 0.0, "flow_n": 0.0, "max_demand": 0.0,
    }
    r = s.days_list()[0]
    assert r["out_avg"] is None
    assert r["degdays"] is None
    assert r["kwh_per_dd"] is None


def test_summary_30_day_kwh_per_dd():
    s = _stats_with_days({f"2026-11-{d:02d}": 5.5 for d in range(1, 11)})
    sm = s.summary()
    # every day: DD = 10.0, gas 100 → 10 kWh/°D
    assert sm["kwh_per_dd_30d"] == 10.0


def test_summary_suppressed_without_enough_degree_days():
    # a single warm-ish day: DD sum < 5 → no normalised summary
    s = _stats_with_days({"2026-11-01": 14.0})
    assert s.summary()["kwh_per_dd_30d"] is None


def test_summary_zero_when_no_days():
    assert HccStats(None).summary()["kwh_per_dd_30d"] is None
