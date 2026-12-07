"""Coast compensation — the learned post-close overshoot, compensated.

The field case that demanded this: Master Bedroom, dial 20, room 23,
TRV closed and idle — a 3 °C coast decaying at 0.2 °C/h (~15 h above
target, gas burned for nothing while the panel claimed "At target").
"""

import pytest

from custom_components.home_climate_control.coast import (
    CoastTracker, early_stop_push, restore_push,
    COAST_MIN, COAST_MAX,
)


def test_tracker_learns_the_coast_from_close_to_peak():
    tr = CoastTracker()
    t0 = 1000.0
    # heating: the room climbs 17 → 20
    for i in range(10):
        assert tr.feed(t0 + i * 60, 17.0 + i * 0.3, True) is None
    # the valve closes at 20.0 — the coast watch opens
    assert tr.feed(t0 + 600, 20.0, False) is None
    assert tr.watching()
    # the trapped hot water coasts the room to 23, then the decline starts
    assert tr.feed(t0 + 1200, 22.0, False) is None
    assert tr.feed(t0 + 1800, 23.0, False) is None
    ev = tr.feed(t0 + 2400, 22.85, False)  # 0.15 below the peak → decline
    assert ev == "coast"
    assert tr.coast_deg == pytest.approx(3.0)  # first learn adopts the sample


def test_tracker_ema_blends_and_ignores_noise():
    tr = CoastTracker(coast_deg=3.0)
    t0 = 2000.0
    tr.feed(t0, 20.0, True)
    tr.feed(t0 + 60, 20.5, False)          # close at 20.5
    tr.feed(t0 + 120, 21.4, False)         # peak 21.4 → sample 0.9 —
    # below COAST_MIN (0.3 is the floor — 0.9 is above it!) → counts:
    tr.feed(t0 + 180, 21.3, False)         # decline → sample 0.9
    assert tr.coast_deg == pytest.approx(1.95)  # EMA 0.5 × 0.9 + 0.5 × 3.0


def test_tracker_timeout_ends_the_watch():
    tr = CoastTracker(coast_deg=1.0)
    t0 = 3000.0
    tr.feed(t0, 20.0, True)
    tr.feed(t0 + 60, 20.0, False)          # close — watch opens
    # room never peaks above the close temp — the 2 h window ends the watch
    ev = tr.feed(t0 + 61 + 2 * 3600, 19.5, False)
    # sample = peak(20.0) − close(20.0) = 0.0 → below COAST_MIN → dropped
    assert ev is None
    assert tr.coast_deg == pytest.approx(1.0)
    assert not tr.watching()


def test_tracker_ignores_huge_samples_other_heat_sources():
    tr = CoastTracker(coast_deg=2.0)
    t0 = 4000.0
    tr.feed(t0, 20.0, True)
    tr.feed(t0 + 60, 20.0, False)
    tr.feed(t0 + 120, 28.0, False)         # +8 — a heat source, not a coast
    tr.feed(t0 + 180, 27.9, False)         # decline → sample 8.0 → above max
    assert tr.coast_deg == pytest.approx(2.0)
    assert not tr.watching()


def test_early_stop_fires_inside_the_coast_window_while_rising():
    # dial 20, learned coast 3.0 — the room at 17.5 rising:
    # remaining 2.5 < coast + slack → push 17.0 (the valve closes early,
    # the coast lands the room on 20)
    assert early_stop_push(20.0, 17.5, 0.4, 3.0) == pytest.approx(17.0)


def test_early_stop_holds_when_far_away():
    assert early_stop_push(20.0, 15.0, 0.4, 3.0) is None  # 5° to go


def test_early_stop_holds_when_not_rising():
    assert early_stop_push(20.0, 17.5, 0.0, 3.0) is None
    assert early_stop_push(20.0, 17.5, -0.2, 3.0) is None


def test_early_stop_holds_when_the_coast_is_not_learned_yet():
    assert early_stop_push(20.0, 17.5, 0.4, 0.0) is None


def test_early_stop_restores_at_the_target_doorstep():
    # the room is already inside the coast's landing zone — the real
    # target goes back out (the TRV stays closed on its own)
    assert early_stop_push(20.0, 19.9, 0.4, 3.0) is None


def test_early_stop_clamps_to_the_room_minimum():
    # dial 6.5 in a cold room with a big learned coast — never push below 5
    assert early_stop_push(6.5, 4.0, 0.4, 3.0) == pytest.approx(5.0)


def test_restore_rules():
    # the coast is delivering: the room reached the doorstep → restore
    assert restore_push(19.9, 20.0, 0.4, None, 17.0) is True
    # the room stopped rising for 10+ min → the coast is done → restore
    assert restore_push(18.0, 20.0, 0.0, 700.0, 17.0) is True
    # still rising, inside the window → keep the early-stop
    assert restore_push(17.8, 20.0, 0.3, 60.0, 17.0) is False
    # nothing pushed → nothing to restore
    assert restore_push(17.0, 20.0, 0.0, 999.0, None) is False
