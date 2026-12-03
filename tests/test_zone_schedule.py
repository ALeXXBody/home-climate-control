"""Per-room schedule: validation, evaluation, optimal start, precedence.

Field context (2026-12-03): the user keeps a CONSTANT temperature — the
default must remain exactly that. Programs are optional per room, edited
from the room card. A malformed program degrades to "no schedule", never
to "no heat" (rule 23).
"""
import datetime
from unittest.mock import MagicMock

from homeassistant.components.climate import HVACMode

from custom_components.home_climate_control.zone import (
    ZoneClimateEntity,
    schedule_overlaps,
    validate_zone_schedule,
)

DAY_WIN = {"days": [0, 1, 2, 3, 4], "start": "07:00", "end": "22:00", "temp": 21.5}
NIGHT_WIN = {"days": [0, 1, 2, 3, 4], "start": "22:00", "end": "06:00", "temp": 18.5}


def _clock(y, mo, d, h, mi):
    return lambda: datetime.datetime(y, mo, d, h, mi)


def _zone(schedule=None, preset="none", target=20.0, temp=20.0, trv=True):
    hass = MagicMock()
    coord = MagicMock()
    coord.curve_coeff = 1.2
    coord.flow_setpoint = 45.0
    coord.preset_temps = {"comfort": 21.0, "eco": 19.0, "away": 16.0, "boost": 23.0}
    coord.setbacks = None
    entry = MagicMock()
    entry.entry_id = "e1"
    cfg = {"name": "R", "trv_climates": ["climate.r_trv"] if trv else None}
    if schedule is not None:
        cfg["schedule"] = schedule
    z = ZoneClimateEntity(hass, coord, entry, cfg)
    z._hvac_mode = HVACMode.HEAT
    z._preset = preset
    z._target_temp = target
    z._current_temp = temp
    return z


# ── validation ────────────────────────────────────────────────────────────
def test_validate_rejects_garbage_to_empty():
    for bad in (None, "x", 42, {}, [["a"]], [{"days": [9], "start": "07:00",
               "end": "08:00", "temp": 21}]):
        assert validate_zone_schedule(bad) == [], bad


def test_validate_keeps_good_segment():
    out = validate_zone_schedule([dict(DAY_WIN)])
    assert out == [{**DAY_WIN, "temp": 21.5}]


def test_validate_clamps_and_drops_bad_fields():
    out = validate_zone_schedule([
        {"days": [0], "start": "7:5", "end": "08:00", "temp": 21},   # lenient HH:MM
        {"days": [0], "start": "07:00", "end": "08:00", "temp": 99},  # temp out
        {"days": [0], "start": "07:00", "end": "07:00", "temp": 21},  # zero len
        {"days": [0], "start": "07:00", "end": "08:00", "temp": 18.76},
    ])
    assert out == [
        {"days": [0], "start": "07:05", "end": "08:00", "temp": 21.0},
        {"days": [0], "start": "07:00", "end": "08:00", "temp": 18.8},
    ]


def test_overlaps_detects_same_day_overlap():
    a = {"days": [0], "start": "07:00", "end": "10:00", "temp": 21}
    b = {"days": [0], "start": "09:00", "end": "12:00", "temp": 21}
    assert schedule_overlaps([a, b]) is True
    b2 = {"days": [1], "start": "09:00", "end": "12:00", "temp": 21}
    assert schedule_overlaps([a, b2]) is False


def test_overlaps_detects_midnight_wrap_collision():
    night = {"days": [0], "start": "22:00", "end": "06:00", "temp": 18.5}
    early = {"days": [0], "start": "05:00", "end": "07:00", "temp": 21}
    assert schedule_overlaps([night, early]) is True
    later = {"days": [0], "start": "07:00", "end": "09:00", "temp": 21}
    assert schedule_overlaps([night, later]) is False


# ── evaluation ────────────────────────────────────────────────────────────
def test_scheduled_target_inside_window():
    z = _zone([dict(DAY_WIN)])
    wed_10 = datetime.datetime(2026, 12, 2, 10, 0)  # Wednesday
    assert z.scheduled_target(wed_10) == 21.5
    z2 = _zone([dict(DAY_WIN)])
    z2._schedule_clock = _clock(2026, 12, 2, 10, 0)
    assert z2.scheduled_target() == 21.5


def test_scheduled_target_outside_window_is_none():
    z = _zone([dict(DAY_WIN)])
    wed_23 = datetime.datetime(2026, 12, 2, 23, 0)
    assert z.scheduled_target(wed_23) is None
    sat_10 = datetime.datetime(2026, 12, 5, 10, 0)  # Saturday
    assert z.scheduled_target(sat_10) is None


def test_midnight_wrap_window_counts_for_start_day():
    z = _zone([dict(NIGHT_WIN)])
    # 23:30 Monday: inside (after start)
    mon_2330 = datetime.datetime(2026, 11, 30, 23, 30)
    assert z.scheduled_target(mon_2330) == 18.5
    # 03:00 Tuesday: still inside the window that started Monday
    tue_0300 = datetime.datetime(2026, 12, 1, 3, 0)
    assert z.scheduled_target(tue_0300) == 18.5
    # 07:00 Tuesday: outside (window ended)
    tue_0700 = datetime.datetime(2026, 12, 1, 7, 0)
    assert z.scheduled_target(tue_0700) is None


def test_effective_setpoint_schedule_wins_over_none_and_comfort():
    z = _zone([dict(DAY_WIN)], preset="none")
    z._schedule_clock = _clock(2026, 12, 2, 10, 0)  # 10:00 Wednesday
    assert z.effective_setpoint() == 21.5
    z._preset = "comfort"
    assert z.effective_setpoint() == 21.5


def test_away_and_boost_win_over_schedule():
    z = _zone([dict(DAY_WIN)], preset="away")
    z._schedule_clock = _clock(2026, 12, 2, 10, 0)
    # away: preset floor + no learned offset (setbacks None)
    assert z.effective_setpoint() == 16.0
    z._preset = "boost"
    assert z.effective_setpoint() == 23.0


def test_empty_schedule_keeps_constant_temperature():
    z = _zone([], preset="none")
    z._schedule_clock = _clock(2026, 12, 2, 10, 0)  # 10:00 Wednesday
    assert z.effective_setpoint() == 20.0


def test_optimal_start_drives_to_rise_inside_lead():
    """Program rises 18.5 → 21.5 at 07:00; near 07:00 the effective target
    must already be the rise temperature so the room starts early."""
    z = _zone([dict(NIGHT_WIN), dict(DAY_WIN)], preset="none", temp=18.6)
    z._dead_time_s = lambda: 1200.0      # 20 min dead time
    z._warm_rate_cph = lambda: 0.6       # slow room: 2.9° needs ~4.8 h
    z._schedule_clock = _clock(2026, 12, 2, 6, 30)  # 06:30 Wednesday
    assert z.effective_setpoint() == 21.5
    assert z._schedule_preheat is True


def test_no_preheat_far_from_rise():
    z = _zone([dict(NIGHT_WIN), dict(DAY_WIN)], preset="none", temp=18.6)
    z._dead_time_s = lambda: 1200.0
    z._warm_rate_cph = lambda: 0.6
    # Mon 23:30: inside the night window, next rise (Tue 07:00) is 7.5 h
    # away — beyond the ~5.2 h lead this slow room needs, so no pre-heat.
    z._schedule_clock = _clock(2026, 11, 30, 23, 30)
    assert z.effective_setpoint() == 18.5
    assert z._schedule_preheat is False


def test_zone_cfg_roundtrip_sanitizes_garbage_schedule():
    z = _zone([{"days": "monday", "start": "nope"}])
    assert z.schedule == []
    z2 = _zone([dict(DAY_WIN)])
    assert z2.schedule == [{**DAY_WIN, "temp": 21.5}]


def test_zone_status_carries_schedule_and_preheat_flag():
    z = _zone([dict(DAY_WIN)], preset="none")
    attrs = z.extra_state_attributes
    assert attrs["schedule"] == [{**DAY_WIN, "temp": 21.5}]
    assert attrs["schedule_preheat"] is False
    assert attrs["preheat"] is False
