"""Meter comparison — pure ingestion + calibration suggestion (2026-12-04)."""
import asyncio
from unittest.mock import MagicMock

from custom_components.home_climate_control.gascal import (
    GasMeterComparator,
    meter_day_kwh,
    suggest_calibration,
)


# ── ingestion ────────────────────────────────────────────────────────────
def test_cumulative_shape_day_delta():
    history = {"2026-12-01": 1000.0, "2026-12-02": 1080.0}
    assert meter_day_kwh(history, "2026-12-02") == 80.0


def test_daily_total_shape_reset():
    # the reading went DOWN: a daily-total sensor — the state IS the day
    history = {"2026-12-01": 80.0, "2026-12-02": 75.0}
    assert meter_day_kwh(history, "2026-12-02") == 75.0


def test_first_observed_day_has_no_trustworthy_delta():
    history = {"2026-12-01": 1000.0}
    assert meter_day_kwh(history, "2026-12-01") is None


def test_cumulative_rollover_yields_no_negative_nonsense():
    # cumulative meter rolled over: today < prev by a lot — daily-total
    # interpretation would claim today used 5 kWh while the boiler ran
    # all day; the value is kept as-is (small) — documentable behaviour:
    # the day is small, never negative.
    history = {"2026-12-01": 9999.0, "2026-12-02": 5.0}
    result = meter_day_kwh(history, "2026-12-02")
    assert result == 5.0
    assert result >= 0


def test_missing_day_yields_none():
    history = {"2026-12-01": 1000.0, "2026-12-03": 1080.0}
    assert meter_day_kwh(history, "2026-12-02") is None


def test_observe_updates_and_prunes():
    w = GasMeterComparator(None)
    assert w.observe(1000.0, now=0) is True
    assert w.observe(1000.0, now=0) is False       # same reading: no change
    assert w.observe(1080.0, now=86400.0) is True
    assert w.observe(-1.0, now=2 * 86400.0) is False   # junk rejected
    assert w.observe(None) is False
    assert w.daily_kwh()["1970-01-02"] == 80.0


# ── suggestion ───────────────────────────────────────────────────────────
def test_needs_five_pairs():
    pairs = [(f"2026-12-0{i}", 100.0, 80.0) for i in range(1, 5)]  # 4 pairs
    result = suggest_calibration(pairs, 1.0)
    assert result["suggested"] is None and result["enough_data"] is False


def test_median_ratio_scales_current_calibration():
    pairs = [(f"2026-12-{i:02d}", 100.0, m) for i, m in
             enumerate([80.0, 80.0, 80.0, 80.0, 80.0, 160.0], start=1)]
    result = suggest_calibration(pairs, 1.0)
    # ratios: 0.8 ×5, 1.6 ×1 → median 0.8 → suggested 0.8
    assert result["enough_data"] is True
    assert result["suggested"] == 0.8


def test_clamp_bounds_apply():
    pairs = [(f"2026-12-{i:02d}", 10.0, 100.0) for i in range(1, 6)]
    result = suggest_calibration(pairs, 1.0)
    assert result["suggested"] == 3.0   # clamped high
    pairs = [(f"2026-12-{i:02d}", 100.0, 5.0) for i in range(1, 6)]
    result = suggest_calibration(pairs, 1.0)
    assert result["suggested"] == 0.3   # clamped low


def test_noise_days_are_skipped():
    pairs = [(f"2026-12-{i:02d}", 100.0, 80.0) for i in range(1, 6)]
    pairs.append(("2026-12-06", 100.0, 0.1))   # meter off/summer noise
    result = suggest_calibration(pairs, 1.0)
    assert result["suggested"] == 0.8
    assert result["pairs"] == 5


def test_scales_current_calibration_not_absolute():
    pairs = [(f"2026-12-{i:02d}", 100.0, 60.0) for i in range(1, 6)]
    result = suggest_calibration(pairs, 2.0)
    # current 2.0 × median 0.6 → 1.2
    assert result["suggested"] == 1.2
