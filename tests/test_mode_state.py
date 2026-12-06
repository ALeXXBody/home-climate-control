"""Holiday / boost target restore + reload survival (2026-12 audit)."""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.home_climate_control.const import DEFAULT_PRESET_TEMPS


class _Coord:
    curve_coeff = 1.2
    setbacks = None
    preset_temps = DEFAULT_PRESET_TEMPS
    outdoor_temp = lambda self, *a, **k: 5.0  # noqa: E731

    def register_zone(self, z):
        pass


def _zone(heater_control="smart"):
    from custom_components.home_climate_control.zone import ZoneClimateEntity

    z = ZoneClimateEntity.__new__(ZoneClimateEntity)
    ZoneClimateEntity.__init__(
        z, MagicMock(), _Coord(), MagicMock(), {"name": "R"}
    )
    z.hass = MagicMock()
    z.hass.states = MagicMock()
    z.hass.states.get = lambda ent: None
    z.hass.services = MagicMock()
    z.hass.services.async_call = AsyncMock()
    z.hass.async_create_task = lambda t: None
    z.heater_control = heater_control
    z._push_setpoint_to_trv = AsyncMock()
    z._mode_store = MagicMock()
    z._mode_store.async_save = AsyncMock()
    return z


def test_holiday_end_restores_target_for_schedule_sourced_room():
    """Audit HIGH: a schedule-sourced room at 20.7° ended its holiday at
    16.0° FOREVER (nothing re-applies without a schedule entity)."""
    z = _zone()
    z._preset = "none"
    z._preset_source = "schedule"
    z._target_temp = 20.7
    asyncio.run(z.async_holiday_start(time.time() + 3600))
    assert z._target_temp == pytest.approx(16.0)  # away temp applied
    asyncio.run(z.async_holiday_end())
    assert z._target_temp == pytest.approx(20.7)
    assert z._preset == "none"
    assert z._preset_source == "schedule"


def test_holiday_end_noop_for_room_never_on_holiday():
    """The house-wide end must not stomp a sticky user dial on a room
    that was never away (crossfire / stale timer safety)."""
    z = _zone()
    z._preset = "comfort"
    z._preset_source = "user"
    z._target_temp = 21.5
    asyncio.run(z.async_holiday_end())
    assert z._target_temp == pytest.approx(21.5)
    assert z._preset_source == "user"


def test_boost_revert_restores_target_for_schedule_sourced_room():
    """Audit HIGH: boost stop left the room at the boost temperature."""
    z = _zone()
    z._preset = "none"
    z._preset_source = "schedule"
    z._target_temp = 16.0
    asyncio.run(z.async_boost_start(30))
    assert z._target_temp == pytest.approx(23.0)  # boost temp applied
    asyncio.run(z._boost_revert())
    assert z._target_temp == pytest.approx(16.0)
    assert z._boost_until_ts is None


def test_boost_reload_restores_expiry_and_snapshot():
    """Audit HIGH: a reload during a boost pinned the room at the boost
    setpoint forever — the revert timer died and nothing re-armed it.
    The test now goes through the REAL production path: async_boost_start
    persists by itself (second audit Z2)."""
    z = _zone()
    z._preset = "none"
    z._preset_source = "schedule"
    z._target_temp = 16.0
    saved = {}

    async def _capture(payload):
        saved.update(payload)

    z._mode_store.async_save = _capture
    asyncio.run(z.async_boost_start(30))   # the start must persist …
    assert "boost" in saved, "async_boost_start must persist the mode state"
    until_ts = saved["boost"]["until_ts"]
    prev = saved["boost"]["prev"]
    was_user = saved["boost"]["was_user"]

    # simulate the reload: a fresh zone with the same store payload
    z2 = _zone()
    z2._preset = "boost"          # restored from HA state
    z2._preset_source = "user"
    z2._boost_until_ts = None     # timer gone
    loads = {"holiday": None, "boost": {
        "until_ts": until_ts, "prev": prev, "was_user": was_user}}
    z2._mode_store.async_load = AsyncMock(return_value=loads)
    armed = {}

    def _fake_acl(hass, delay, cb):
        armed["delay"] = delay
        armed["cb"] = cb
        return MagicMock()

    from unittest.mock import patch as _patch
    with _patch(
        "homeassistant.helpers.event.async_call_later", _fake_acl
    ):
        asyncio.run(z2._restore_mode_state())
    assert z2._boost_until_ts == pytest.approx(until_ts)
    assert armed["cb"].__name__ == "_boost_revert"
    assert 25 * 60 < armed["delay"] <= 30 * 60
    # and the re-armed revert restores the pre-boost target
    asyncio.run(armed["cb"]())
    assert z2._target_temp == pytest.approx(16.0)


def test_holiday_reload_expired_ends_and_restores():
    """A holiday that expires while the system is down ends on restore —
    through the REAL restore path, no hand-staged entity state (the old
    version of this test set _preset_source by hand and masked the guard
    bug: second audit Z1)."""
    z = _zone()
    z._preset = "none"
    z._preset_source = "schedule"
    z._target_temp = 20.7
    asyncio.run(z.async_holiday_start(time.time() + 3600))
    saved = {}

    async def _capture(payload):
        saved.update(payload)

    z._mode_store.async_save = _capture
    asyncio.run(z._persist_mode_state())
    hol = saved["holiday"]

    z2 = _zone()   # constructor state: source "schedule", until_ts None —
    z2._mode_store.async_load = AsyncMock(return_value={   # exactly post-reload
        "holiday": {
            "until_ts": time.time() - 10,  # expired while away
            "prev": hol["prev"],
            "was_user": hol["was_user"],
        }})
    asyncio.run(z2._restore_mode_state())
    assert z2.holiday_until_ts is None
    assert z2._target_temp == pytest.approx(20.7)
    assert z2._preset_source == "schedule"


def test_reboost_keeps_original_snapshot():
    """Second audit Z3: boosting while already boosting must keep the
    ORIGINAL snapshot — snapshotting the boost itself reverts into the
    boost and pins the room forever."""
    z = _zone()
    z._preset = "none"
    z._preset_source = "schedule"
    z._target_temp = 16.0
    asyncio.run(z.async_boost_start(30))     # snapshot = (none, 16.0)
    asyncio.run(z.async_boost_start(30))     # re-boost: must NOT re-snapshot
    assert z._boost_prev == ("none", 16.0)
    asyncio.run(z._boost_revert())
    assert z._target_temp == pytest.approx(16.0)


def test_holiday_extension_keeps_original_snapshot():
    """Second audit Z3: extending a holiday keeps the original snapshot."""
    z = _zone()
    z._preset = "none"
    z._preset_source = "schedule"
    z._target_temp = 20.7
    asyncio.run(z.async_holiday_start(time.time() + 3600))
    asyncio.run(z.async_holiday_start(time.time() + 7200))  # extension
    assert z._holiday_prev == ("none", 20.7)
    asyncio.run(z.async_holiday_end())
    assert z._target_temp == pytest.approx(20.7)
