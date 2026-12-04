"""Room history — pure helpers + store hygiene (2026-12-04)."""
from custom_components.home_climate_control.room_history import (
    RoomHistory,
    downsample,
    time_on_target,
)


def test_downsample_keeps_endpoints():
    pts = [(i * 60.0, float(i)) for i in range(1000)]
    out = downsample(pts, 288)
    assert len(out) == 288
    assert out[0] == pts[0]
    assert out[-1] == pts[-1]
    # order preserved
    ts = [t for t, _ in out]
    assert ts == sorted(ts)


def test_downsample_noop_when_few_points():
    pts = [(0.0, 20.0), (60.0, 21.0)]
    assert downsample(pts, 288) == pts


def test_time_on_target_basic():
    pts = [(0.0, 21.0), (1.0, 21.2), (2.0, 22.5), (3.0, 20.0)]
    # ±0.5 band around 21.0: hits = 21.0, 21.2 → 0.5
    assert time_on_target(pts, 21.0) == 0.5


def test_time_on_target_none_cases():
    assert time_on_target([], 21.0) is None
    assert time_on_target([(0.0, 21.0)], None) is None


def test_observe_spacing_and_ring():
    w = RoomHistory(None)
    assert w.observe("R", 20.0, now=0.0) is True
    assert w.observe("R", 20.1, now=10.0) is False  # too soon
    assert w.observe("R", 20.2, now=70.0) is True
    assert len(w.rooms["R"]) == 2
    # implausible values rejected
    assert w.observe("R", 99.0, now=200.0) is False
    assert w.observe("R", None, now=200.0) is False


def test_ring_prunes_old_samples():
    w = RoomHistory(None)
    for i in range(3000):
        w.observe("R", 20.0 + (i % 3) * 0.1, now=float(i * 60))
    assert len(w.rooms["R"]) <= 288 * 4
    # oldest entries are within the 24 h lookback of the newest
    newest = max(t for t, _ in w.rooms["R"])
    assert all(t >= newest - 25 * 3600 for t, _ in w.rooms["R"])


def test_rename_and_forget():
    w = RoomHistory(None)
    w.observe("Old", 20.0, now=0.0)
    w.rename("Old", "New")
    assert "Old" not in w.rooms and w.series("New")
    w.forget("New")
    assert "New" not in w.rooms


def test_payload_shape():
    w = RoomHistory(None)
    w.observe("R", 20.0, now=0.0)
    w.observe("R", 21.0, now=120.0)
    payload = w.as_payload({"R": 21.0})
    r = payload["R"]
    assert len(r["points"]) == 2
    assert r["points"][-1] == [120.0, 21.0]
    assert r["time_on_target"] == 0.5  # 21.0 within ±0.5 of 21.0
