"""Gates for the proactive warnings engine (feature 7)."""
import time

import pytest

from custom_components.home_climate_control.warnings import HccWarnings


class FakeZone:
    def __init__(self, name, paused=False, temp_sensor=None, batteries=None):
        self.name = name
        self.entity_id = f"climate.{name.lower().replace(' ', '_')}"
        self._paused = paused
        self._temp_sensor = temp_sensor
        self._batteries = batteries or []

    def paused(self):
        return self._paused


class FakeController:
    def __init__(self, zones):
        self.zones = zones


@pytest.mark.asyncio
async def test_window_open_warning_fires_and_dedupes():
    w = HccWarnings(None)  # no hass: delivery is skipped, list still works
    zone = FakeZone("Living Room", paused=True)
    ctrl = FakeController([zone])

    # just opened: below the 30-minute threshold → no warning
    active = await w.check(ctrl)
    assert not [x for x in active if x["key"].startswith("window")]

    # window open for 40 minutes → fires (clear the throttle: it exists
    # so the 5 s control loop can call every tick without re-evaluating)
    w._since["window:Living Room"] = time.time() - 40 * 60
    w._last_run = 0
    active = await w.check(ctrl)
    win = [x for x in active if x["key"] == "window:Living Room"]
    assert len(win) == 1
    assert "40 minutes" in win[0]["message"]

    # the same warning does not re-fire on the next check
    w._last_run = 0
    active = await w.check(ctrl)
    assert len([x for x in active if x["key"] == "window:Living Room"]) == 1

    # window closed → the warning leaves the active list
    zone._paused = False
    w._last_run = 0
    active = await w.check(ctrl)
    assert not [x for x in active if x["key"] == "window:Living Room"]
    assert "window:Living Room" not in w._since


@pytest.mark.asyncio
async def test_sensor_offline_warning_fires():
    w = HccWarnings(None)

    class SensZone(FakeZone):
        pass

    zone = SensZone("Bedroom", temp_sensor="sensor.bedroom_temp")
    # no hass → states lookup is skipped: the check treats a configured
    # sensor with no state object as dark only when hass exists, so drive
    # the timing state directly for the no-hass path
    ctrl = FakeController([zone])
    await w.check(ctrl)  # arms the timer
    w._since["sensor:Bedroom"] = time.time() - 15 * 60
    w._last_run = 0
    active = await w.check(ctrl)
    assert [x for x in active if x["key"] == "sensor:Bedroom"]


class _BattZone(FakeZone):
    """FakeZone with the battery attributes the fixed call path needs."""

    def __init__(self, name, batteries=None, temp_sensor=None):
        super().__init__(name, paused=False, temp_sensor=temp_sensor,
                         batteries=batteries)
        self.trv_entities = ["climate.kitchen_trv"]


def _batt(entity, level, name=None):
    return {"kind": "trv", "entity": entity, "name": name or entity,
            "level": level, "low": level < 20}


@pytest.mark.asyncio
async def test_trv_battery_warning_fires(monkeypatch):
    """Audit HIGH: the battery check called zone_batteries positionally
    against a keyword-only signature — TypeError every cycle, swallowed.
    With the call fixed, a dying TRV battery must produce a warning."""
    from custom_components.home_climate_control import warnings as wmod

    zone = _BattZone("Kitchen", batteries=[_batt("climate.kitchen_trv", 17)])
    ctrl = FakeController([zone])
    called = {}

    def fake_zone_batteries(hass, *, trvs=(), temp_sensor=None):
        called["trvs"] = list(trvs)
        called["temp_sensor"] = temp_sensor
        return zone._batteries

    monkeypatch.setattr(wmod, "zone_batteries", fake_zone_batteries)
    w = wmod.HccWarnings(None)
    active = await w.check(ctrl)
    # the helper received the TRVs, not a bare positional entity id
    assert called["trvs"] == ["climate.kitchen_trv"]
    # a FIRST low reading does not warn yet: a TRVZB's reported % dips
    # while its valve motor runs and recovers minutes later — the low
    # must persist (the flap incident: the alert rode 19 ↔ 100)
    assert not [x for x in active if x["key"] == "battery:climate.kitchen_trv"]
    # the low has held for 31 minutes → it is a dying battery, warn
    w._bat_low_since["battery:climate.kitchen_trv"] = time.time() - 31 * 60
    w._last_run = 0
    active = await w.check(ctrl)
    bat = [x for x in active if x["key"] == "battery:climate.kitchen_trv"]
    assert len(bat) == 1
    assert "17%" in bat[0]["message"]


@pytest.mark.asyncio
async def test_battery_warning_cooldown(monkeypatch):
    """Audit MEDIUM: the claimed 6 h cooldown did not exist — a flapping
    condition re-fired immediately after leaving the active list."""
    from custom_components.home_climate_control import warnings as wmod

    zone = _BattZone("Kitchen", batteries=[_batt("climate.kitchen_trv", 17)])
    ctrl = FakeController([zone])
    monkeypatch.setattr(
        wmod, "zone_batteries",
        lambda hass, *, trvs=(), temp_sensor=None: zone._batteries,
    )
    w = wmod.HccWarnings(None)
    # sustained low → fires
    w._bat_low_since["battery:climate.kitchen_trv"] = time.time() - 31 * 60
    active = await w.check(ctrl)
    assert len([x for x in active if x["key"].startswith("battery")]) == 1

    # condition clears, then flaps back within the cooldown: the flap
    # restarts the SUSTAIN clock (no immediate re-fire)…
    zone._batteries = [_batt("climate.kitchen_trv", 80)]
    w._last_run = 0
    await w.check(ctrl)
    zone._batteries = [_batt("climate.kitchen_trv", 17)]
    w._last_run = 0
    active = await w.check(ctrl)
    assert not [x for x in active if x["key"].startswith("battery")]

    # …and when the low SUSTAINS again inside the 6 h cooldown, the
    # cooldown holds the notification back (no spam)
    w._bat_low_since["battery:climate.kitchen_trv"] = time.time() - 31 * 60
    w._last_run = 0
    active = await w.check(ctrl)
    assert not [x for x in active if x["key"].startswith("battery")]

    # after the cooldown passes, the sustained low fires again
    w._fired_at["battery:climate.kitchen_trv"] = time.time() - 7 * 3600
    w._last_run = 0
    active = await w.check(ctrl)
    assert len([x for x in active if x["key"].startswith("battery")]) == 1


@pytest.mark.asyncio
async def test_battery_flap_never_warns(monkeypatch):
    """The owner's live report: the battery read 19 %, then 100 % five
    minutes later, then low again — the valve motor sags the cells while
    it runs and they recover at rest. A dip that never PERSISTS must
    never warn, no matter how many times it flaps."""
    from custom_components.home_climate_control import warnings as wmod

    zone = _BattZone("Kitchen", batteries=[_batt("climate.kitchen_trv", 19)])
    ctrl = FakeController([zone])
    monkeypatch.setattr(
        wmod, "zone_batteries",
        lambda hass, *, trvs=(), temp_sensor=None: zone._batteries,
    )
    w = wmod.HccWarnings(None)
    for _ in range(6):
        zone._batteries = [_batt("climate.kitchen_trv", 19)]   # sag
        w._last_run = 0
        await w.check(ctrl)
        zone._batteries = [_batt("climate.kitchen_trv", 100)]  # recover
        w._last_run = 0
        await w.check(ctrl)
    assert not [x for x in w.active if x["key"].startswith("battery")]


@pytest.mark.asyncio
async def test_battery_warning_holds_until_real_recovery(monkeypatch):
    """Hysteresis at the boundary: once fired, a recovery to 21–29 %
    (just above the 20 % fire line) must NOT clear the warning — only a
    real recovery (≥ fire + 10) does. This is what kills the on/off
    flapping the owner watched."""
    from custom_components.home_climate_control import warnings as wmod

    zone = _BattZone("Kitchen", batteries=[_batt("climate.kitchen_trv", 15)])
    ctrl = FakeController([zone])
    monkeypatch.setattr(
        wmod, "zone_batteries",
        lambda hass, *, trvs=(), temp_sensor=None: zone._batteries,
    )
    w = wmod.HccWarnings(None)
    w._bat_low_since["battery:climate.kitchen_trv"] = time.time() - 31 * 60
    active = await w.check(ctrl)
    assert len([x for x in active if x["key"].startswith("battery")]) == 1

    # 25 %: above the fire line, far below the clear line → HOLD
    zone._batteries = [_batt("climate.kitchen_trv", 25)]
    w._last_run = 0
    active = await w.check(ctrl)
    assert len([x for x in active if x["key"].startswith("battery")]) == 1

    # 29 %: still inside the hysteresis band → HOLD
    zone._batteries = [_batt("climate.kitchen_trv", 29)]
    w._last_run = 0
    active = await w.check(ctrl)
    assert len([x for x in active if x["key"].startswith("battery")]) == 1

    # 100 %: a real recovery → cleared
    zone._batteries = [_batt("climate.kitchen_trv", 100)]
    w._last_run = 0
    active = await w.check(ctrl)
    assert not [x for x in active if x["key"].startswith("battery")]


@pytest.mark.asyncio
async def test_trv_not_responding_warns(monkeypatch):
    """The Master Bedroom incident: the TRV degraded silently (no
    setpoint attribute, the writes landing nowhere) for 11 hours while
    the room climbed. A TRV that cannot accept control must warn."""
    from custom_components.home_climate_control import warnings as wmod
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    zone = _BattZone("Master Bedroom")
    zone._batteries = []
    ctrl = FakeController([zone])

    dead = SimpleNamespace(state="heat",
                           attributes={"current_temperature": 21.9})
    # the TRV climate entity: alive but with NO setpoint to hold
    monkeypatch.setattr(
        wmod.HccWarnings, "_trv_state_get",
        lambda self, eid: dead if eid == "climate.kitchen_trv" else None,
        raising=False)

    w = wmod.HccWarnings(None)
    w.hass = MagicMock()
    w.hass.states.get = lambda eid: (dead if eid == "climate.kitchen_trv"
                                     else None)
    active = await w.check(ctrl)
    assert not [x for x in active if x["key"].startswith("trvdown")], \
        "below the 15-minute threshold → no warning yet"
    w._since["trvdown:climate.kitchen_trv"] = time.time() - 16 * 60
    w._last_run = 0
    active = await w.check(ctrl)
    warn = [x for x in active if x["key"] == "trvdown:climate.kitchen_trv"]
    assert len(warn) == 1
    assert "not accepted a setpoint" in warn[0]["message"]
    # the TRV recovers (a setpoint present again) → the warning clears
    alive = SimpleNamespace(state="heat", attributes={"temperature": 18.0})
    w.hass.states.get = lambda eid: (alive if eid == "climate.kitchen_trv"
                                     else None)
    w._last_run = 0
    active = await w.check(ctrl)
    assert not [x for x in active if x["key"].startswith("trvdown")]
