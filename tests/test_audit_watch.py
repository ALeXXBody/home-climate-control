"""Gates for the owner-requested audit watch (2026-12-08)."""
from unittest.mock import MagicMock

from custom_components.home_climate_control.central import CentralController
import time


def _controller_with_zone(name="Conservatory"):
    c = CentralController.__new__(CentralController)
    c.hass = MagicMock()
    c.hass.states.get = lambda eid: MagicMock(state="100", attributes={})
    c.backend = MagicMock(flow_temp=60.4, modulation_level=0.0)
    c.flow_setpoint = 50.0
    c.ha_log = []
    c.ha_log_add = lambda room, msg: c.ha_log.append(
        {"ts": 0, "room": room, "msg": msg})
    z = MagicMock()
    z._zone_name = lambda: name
    z._current_temp = 19.7
    z.effective_setpoint = lambda: 22.0
    z._valve_pct = 86.0
    z._trv_drive_sp = 25.0
    z._trv_drive_last_write_ts = None
    z._trv_state = lambda: MagicMock(attributes={
        "temperature": 25.0, "current_temperature": 24.6,
        "hvac_action": "heating"})
    z._trv_opening_entity = lambda: "number.conservatory_trv_valve_opening_degree"
    z._trv_closing_entity = lambda: "number.conservatory_trv_valve_closing_degree"
    z.name = name
    c.zones = [z]
    return c, z


def test_audit_watch_logs_the_evidence_line():
    c, z = _controller_with_zone()
    now = 1000.0
    c._audit_watch_tick(now)
    assert len(c.ha_log) == 1
    msg = c.ha_log[0]["msg"]
    for field in ("[audit]", "room 19.7", "dial 22.0", "want 86.0%",
                  "drive sp 25.0", "TRV holds 25.0", "heating",
                  "endpoints 100/100", "boiler flow 60.4 mod 0.0",
                  "app cmd 50.0", "never"):
        assert field in msg, f"the evidence line misses '{field}': {msg}"


def test_audit_watch_fires_on_the_first_tick_after_a_restart():
    """The b22 bug: the throttle compared a fresh boot's monotonic clock
    against 0 — the watch silently waited 15 minutes after every HA
    restart. The throttle must run on wall clock: the first tick fires."""
    c, _ = _controller_with_zone()
    c._audit_watch_tick(5.0)      # 5 s of monotonic — a fresh restart
    assert len(c.ha_log) == 1, "the first tick must log immediately"


def test_audit_watch_is_throttled_to_15_minutes():
    c, _ = _controller_with_zone()
    c._audit_watch_tick(1000.0)
    c._audit_watch_last = time.time() - 600      # +10 min: still throttled
    c._audit_watch_tick(1000.0)
    assert len(c.ha_log) == 1
    c._audit_watch_last = time.time() - 901      # +15 min: fires again
    c._audit_watch_tick(1000.0)
    assert len(c.ha_log) == 2


def test_audit_watch_ignores_unwatched_rooms():
    c, _ = _controller_with_zone("Kitchen")
    c._audit_watch_tick(1000.0)
    assert len(c.ha_log) == 0


def test_audit_watch_survives_a_broken_zone():
    c, z = _controller_with_zone()
    z._trv_state = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    c._audit_watch_tick(1000.0)            # must not raise
    assert len(c.ha_log) == 0
