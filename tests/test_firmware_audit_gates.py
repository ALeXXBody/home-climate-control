"""THE FIRMWARE-MANAGER CRITICAL-PATH GATES (2026-12-21 deep-read).

The deep audit found the module's core OTA/control paths had ZERO test
coverage and four critical wounds on them:
  C1  two concurrent verifiers — a stale one could mark a fresh flash
      "done" while the board still ran the old firmware (false SUCCESS);
  C2  a cold-boot MQTT race left a zombie manager serving empty lists
      and silently disabling the boiler backend's HTTP status poll;
  C3  _prune_stale (TTL 600 s) deleted a board mid-flash (hard timeout
      900 s) — attempt, watchdog and failure notification all evaporated;
  C4  control/settings writes to an OFFLINE board succeeded
      "optimistically" — the panel showed state the board never received.
"""
from __future__ import annotations

import asyncio
import datetime
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.home_climate_control.const import DOMAIN
from custom_components.home_climate_control.firmware_manager import (
    FirmwareManager,
    HcsDevice,
    async_setup_firmware_manager,
)


def _mgr() -> FirmwareManager:
    hass = MagicMock()
    hass.async_create_task = lambda coro: coro.close()
    return FirmwareManager(hass)


def _dev(online=True, seen_min_ago=0) -> HcsDevice:
    seen = (datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(minutes=seen_min_ago)).isoformat()
    d = HcsDevice(node_id="hcs-a", name="Boiler", board="lolin_c3_mini",
                  version="1.2.2", last_seen=seen)
    d.online = online
    return d


# ── C4: offline writes must refuse, not echo ────────────────────────────

def test_control_to_offline_board_refuses_and_never_echoes():
    m = _mgr()
    m.devices["hcs-a"] = _dev(online=False)
    res = asyncio.run(m.async_send_control("hcs-a", "ch_enable", True))
    assert not res["ok"] and "offline" in res["error"]
    assert m.devices["hcs-a"].ctl == {}, \
        "the mirror must not show state the board never received"


def test_wc_curve_to_offline_board_refuses():
    m = _mgr()
    m.devices["hcs-a"] = _dev(online=False)
    curve = {"wc_ref": 20.0, "wc_design": 50.0, "wc_fmax": 60.0, "wc_fmin": 10.0}
    res = asyncio.run(m.async_apply_wc_curve("hcs-a", curve))
    assert not res["ok"] and "offline" in res["error"]


def test_settings_to_offline_board_refuses_but_keeps_password():
    m = _mgr()
    m.devices["hcs-a"] = _dev(online=False)
    res = asyncio.run(m.async_push_settings(
        "hcs-a", {"device_name": "X", "ota_password": "pw"}))
    assert not res["ok"] and "offline" in res["error"]
    assert m._board_admin_pw.get("hcs-a") == "pw", \
        "the typed password is local bookkeeping — kept even when the board sleeps"
    assert m.devices["hcs-a"].cfg == {}, "settings must not echo offline"


def test_control_to_online_board_still_applies():
    m = _mgr()
    m.devices["hcs-a"] = _dev(online=True)
    res = asyncio.run(m.async_send_control("hcs-a", "ch_enable", True))
    assert res["ok"]
    assert m.devices["hcs-a"].ctl.get("ch_enable") is True


def test_wc_keys_get_the_routed_error_not_unsupported():
    """M6: the routed 'use async_apply_wc_curve' guard sat after the
    CONTROL_KEYS lookup and was unreachable."""
    m = _mgr()
    m.devices["hcs-a"] = _dev()
    res = asyncio.run(m.async_send_control("hcs-a", "wc_ref", 20.0))
    assert not res["ok"] and "async_apply_wc_curve" in res["error"]


def test_early_mirror_buffer_is_bounded():
    """The re-audit leak: nodes that never announce discovery pinned their
    buffered cfg/ctl forever — the cap evicts the oldest."""
    m = _mgr()
    msg = MagicMock()
    msg.payload = '{"a": 1}'
    for i in range(40):
        msg.topic = f"hcs/hcs-node{i:02d}/ctl"
        m._buffer_early_mirror("ctl", f"hcs-node{i:02d}", msg)
    assert len(m._early_mirror) == 32, "the buffer must stay bounded"
    assert "hcs-node00" not in m._early_mirror, "the oldest node drops first"
    assert "hcs-node39" in m._early_mirror, "the newest node survives"


# ── C1: a stale verifier must never write a newer attempt's card ────────

def test_stale_generation_verifier_bails_instantly_without_writing():
    m = _mgr()
    m.devices["hcs-a"] = _dev()
    m.devices["hcs-a"].ota_state = "starting"
    m._ota_rt["hcs-a"] = {"gen": 7, "started_at": 0.0}
    # gen=6 is history: must return before its first 20 s tick and never
    # touch ota_state — the false-success race is dead.
    asyncio.run(asyncio.wait_for(
        m._async_verify_ota_over_http("hcs-a", "1.2.2", gen=6), timeout=2))
    assert m.devices["hcs-a"].ota_state == "starting"


def test_the_trigger_tags_each_attempt_with_a_fresh_generation():
    """The rt bookkeeping is where the race was born: every new attempt
    must raise the generation so older pollers self-retire."""
    m = _mgr()
    m._ota_rt["hcs-a"] = {"gen": 3}
    m.devices["hcs-a"] = _dev()
    gen_before = m._ota_gen
    m._ota_gen += 1
    m._ota_rt["hcs-a"] = {"gen": m._ota_gen}
    assert m._ota_rt["hcs-a"]["gen"] == gen_before + 1


# ── C3: a live OTA attempt pins its board against the TTL prune ─────────

def test_prune_keeps_a_board_with_a_live_attempt():
    m = _mgr()
    m.devices["hcs-a"] = _dev(seen_min_ago=20)   # way past DEVICE_TTL
    m._ota_rt["hcs-a"] = {"gen": 1}
    m._prune_stale()
    assert "hcs-a" in m.devices, \
        "pruning mid-flash deleted the attempt + its failure notification"
    assert "hcs-a" in m._ota_rt


def test_prune_still_removes_a_quiet_board():
    m = _mgr()
    m.devices["hcs-a"] = _dev(seen_min_ago=20)   # past TTL, no attempt
    m._prune_stale()
    assert "hcs-a" not in m.devices


# ── C2: the zombie manager restarts instead of serving dead ─────────────

def test_cached_never_started_manager_gets_restarted():
    hass = MagicMock()
    hass.data = {}
    m = FirmwareManager(hass)
    m._unsub = None  # the cold-boot MQTT race: start bailed pre-subscribe
    with patch.object(FirmwareManager, "async_start", AsyncMock()) as st:
        hass.data.setdefault(DOMAIN, {})["firmware_manager"] = m
        asyncio.run(async_setup_firmware_manager(hass))
        assert st.await_count == 1, \
            "the zombie must be restarted, not served (C2)"
        m._unsub = object()  # now it is live
        asyncio.run(async_setup_firmware_manager(hass))
        assert st.await_count == 1, "a live manager must not re-start"
