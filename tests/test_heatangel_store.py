"""Gates for HeatAngel's persistent memory (the owner's request)."""
import json
import time
from unittest.mock import MagicMock

from custom_components.home_climate_control.heatangel_store import HeatAngelPersist
from custom_components.home_climate_control.central import CentralController


def _persist(tmp_path):
    hass = MagicMock()
    hass.config.config_dir = lambda: str(tmp_path)
    return HeatAngelPersist(hass)


def test_append_and_tail_roundtrip(tmp_path):
    p = _persist(tmp_path)
    p.append(1000.0, "Office", "valve 0% → TRV setpoint 18.0 °C")
    p.append(1001.0, "Master Bedroom", "unexplained heat 4.90 °C/h")
    tail = p.tail(10)
    assert len(tail) == 2
    assert tail[0]["room"] == "Office" and tail[1]["room"] == "Master Bedroom"
    assert tail[1]["msg"] == "unexplained heat 4.90 °C/h"


def test_tail_beyond_the_file_is_empty(tmp_path):
    p = _persist(tmp_path)
    assert p.tail(10) == []


def test_rotation_keeps_one_generation(tmp_path):
    p = _persist(tmp_path)
    import custom_components.home_climate_control.heatangel_store as hs
    old = hs.ROTATE_BYTES
    hs.ROTATE_BYTES = 200   # tiny: force a rotation after a few lines
    try:
        for n in range(10):
            p.append(1000.0 + n, "Office", "x" * 80)
    finally:
        hs.ROTATE_BYTES = old
    # the active file holds only the lines after the rotation
    tail = p.tail(50)
    assert 0 < len(tail) <= 10
    assert (tmp_path / "home_climate_control" / "heatangel.jsonl.1").exists()


def test_controller_restores_the_ring_from_the_file(tmp_path):
    p = _persist(tmp_path)
    p.append(1000.0, "Master Bedroom", "unexplained heat 4.90 °C/h — sweep 1/4")
    hass = MagicMock()
    hass.config.config_dir = lambda: str(tmp_path)
    c = CentralController(
        hass, MagicMock(), curve_coeff=1.0, design_outdoor=-10.0,
        min_flow=25, max_flow=75)
    entries = [e for e in c.ha_log if e.get("room") == "Master Bedroom"]
    assert entries and "sweep 1/4" in entries[-1]["msg"], \
        "the ring must restore its history across restarts"


def test_controller_logs_through_to_the_file(tmp_path):
    hass = MagicMock()
    hass.config.config_dir = lambda: str(tmp_path)
    c = CentralController(
        hass, MagicMock(), curve_coeff=1.0, design_outdoor=-10.0,
        min_flow=25, max_flow=75)
    c.ha_log_add("Master Bedroom", "the room rose 0.6 °C — sweep starts")
    on_disk = (tmp_path / "home_climate_control" / "heatangel.jsonl").read_text()
    entry = json.loads(on_disk.splitlines()[-1])
    assert entry["room"] == "Master Bedroom"
    assert "rose 0.6" in entry["msg"]
