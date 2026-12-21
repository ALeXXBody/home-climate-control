"""WebSocket API for the Home Climate sidebar app."""

from __future__ import annotations

import json
import time
import logging
import re
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant

from .zones_backup import ZonesBackup
from . import _dedupe_zones
from .const import (
    BACKEND_DEMO,
    DEMO_TRV_MODELS,
    CONF_WIND_ENABLED,
    CONF_WIND_ENTITY,
    HEAT_CONTROL_FLOOR,
    CONF_PRESET_TEMPS,
    CONF_ZONE_CO2_SENSOR,
    CONF_ZONE_FLOOR,
    CONF_ZONE_HUMIDITY_SENSOR,
    CONF_ZONE_HEAT_CONTROL,
    CONF_ZONE_LUX_SENSOR,
    CONF_ZONE_RADIATOR_KW,
    CONF_ZONE_TRV_POSITION,
    CONF_ZONE_NAME,
    CONF_ZONE_TEMP_SENSOR,
    CONF_WEATHER_ENTITY,
    CONF_NODE_ID,
    CONF_ZONE_TRV_CLIMATES,
    CONF_ZONE_WINDOW_SENSORS,
    CONF_ZONES,
    CURVE_COEFF_MAX,
    CURVE_COEFF_MIN,
    DEFAULT_BOILER_MIN_MODULATION,
    DEFAULT_CURVE_COEFF,
    DEFAULT_MAX_FLOW_TEMP,
    DEFAULT_MIN_FLOW_TEMP,
    DEFAULT_PRESET_TEMPS,
    DEFAULT_WIND_MAX_DELTA,
    DEFAULT_ZONE_SETPOINT,
    DOMAIN,
    INTEGRATION_VERSION as _PACKAGED_VERSION,
    HEAT_CONTROL_SMART,
    HEAT_CONTROL_VALVE,
    MAX_FLOW_TEMP_LIMIT,
    MIN_FLOW_TEMP_LIMIT,
    PRESET_AWAY,
    PRESET_COMFORT,
    PRESET_ECO,
    ZONE_PRESETS,
)
from .setuphealth import analyze as _setup_analyze
from .battery import zone_batteries
from .firmware_manager import (
    async_setup_firmware_manager,
    catalog_item,
    get_firmware_manager,
    valid_node_id,
)

_LOGGER = logging.getLogger(__name__)

# Single source of truth = manifest.json. A hardcoded copy here drifted from
# the real version and the panel footer kept showing a stale number. The
# read happens in the executor once on WS setup — never on the import path
# (HA flags blocking file IO on the event loop).
INTEGRATION_VERSION = _PACKAGED_VERSION


def set_running_version(version: str) -> None:
    """The version HA's loader reports for the code actually RUNNING.

    Resolved once during setup from the integration loader — never a
    hardcoded literal (the b0 incident: the constant said b0 while the
    Marketplace had installed b6, and the footer screamed 'code not
    loaded' after every restart)."""
    global INTEGRATION_VERSION
    if version:
        INTEGRATION_VERSION = version


def _integration_version() -> str:
    """The version of the code actually RUNNING (import-time constant).

    Never reads the manifest from disk: the process keeps running old code
    after a file-only update (the Marketplace replaces files; only a full HA restart
    re-imports) — the on-disk version is the *installed* version, and the
    two disagreeing is exactly the state the footer must surface.
    """
    return INTEGRATION_VERSION


def _installed_version_on_disk() -> str:
    """The version of the files in the integration directory (what the
    NEXT restart will load). The update-checker compares against this."""
    try:
        from pathlib import Path as _Path

        manifest = _Path(__file__).parent / "manifest.json"
        return json.loads(manifest.read_text()).get("version", _PACKAGED_VERSION)
    except (OSError, json.JSONDecodeError):
        return _PACKAGED_VERSION


# Cache so the per-poll status path never touches the disk on the event
# loop (HA flags read_text/open there). Refreshed in the executor by
# _async_refresh_installed_version() before each status payload.
_INSTALLED_VERSION_CACHE: str = _PACKAGED_VERSION
_INSTALLED_VERSION_AT: float = 0.0   # monotonic at last disk read (the TTL)


async def _async_refresh_installed_version(hass: HomeAssistant) -> str:
    """Refresh the on-disk version cache off the event loop."""
    global _INSTALLED_VERSION_CACHE
    global _INSTALLED_VERSION_AT
    # L4 (2026-12-21 re-audit): the executor roundtrip (manifest read) ran
    # on EVERY status poll — and the path shipped a MagicMock isinstance
    # (test scaffold in prod, the F5 pattern again). A TTL cache reads the
    # disk at most every 5 min; mock-awareness is gone: a job that returns
    # a non-str result simply falls through to the inline read.
    now = time.monotonic()
    if now - _INSTALLED_VERSION_AT < 300.0:
        return _INSTALLED_VERSION_CACHE
    _INSTALLED_VERSION_AT = now
    try:
        job = getattr(hass, "async_add_executor_job", None)
        res = await job(_installed_version_on_disk) if callable(job) else None
        if not isinstance(res, str):
            res = _installed_version_on_disk()
        if isinstance(res, str):
            _INSTALLED_VERSION_CACHE = res
    except Exception:  # noqa: BLE001
        _LOGGER.debug("installed-version refresh failed", exc_info=True)
    return _INSTALLED_VERSION_CACHE


async def _async_collect_status(hass: HomeAssistant) -> dict[str, Any]:
    """Status payload with the on-disk version refreshed off-loop first."""
    await _async_refresh_installed_version(hass)
    return _collect_status(hass)


async def async_setup_websocket(hass: HomeAssistant) -> None:
    """Register WebSocket commands (once)."""
    key = f"{DOMAIN}_ws_registered"
    if hass.data.get(key):
        return
    websocket_api.async_register_command(hass, ws_get_status)
    websocket_api.async_register_command(hass, ws_get_forecast)
    websocket_api.async_register_command(hass, ws_get_curve)
    websocket_api.async_register_command(hass, ws_set_zone)
    websocket_api.async_register_command(hass, ws_set_options)
    websocket_api.async_register_command(hass, ws_set_holiday)
    websocket_api.async_register_command(hass, ws_get_boiler_wellbeing)
    websocket_api.async_register_command(hass, ws_calibrate_zone)
    websocket_api.async_register_command(hass, ws_add_zone)
    websocket_api.async_register_command(hass, ws_rename_zone)
    websocket_api.async_register_command(hass, ws_remove_zone)
    websocket_api.async_register_command(hass, ws_get_stats)
    websocket_api.async_register_command(hass, ws_get_room_history)
    websocket_api.async_register_command(hass, ws_get_meter_comparison)
    websocket_api.async_register_command(hass, ws_reset_stats)
    websocket_api.async_register_command(hass, ws_set_failsafe)
    websocket_api.async_register_command(hass, ws_get_boiler_catalog)
    websocket_api.async_register_command(hass, ws_set_boiler_info)
    websocket_api.async_register_command(hass, ws_check_updates)
    websocket_api.async_register_command(hass, ws_set_github_token)
    websocket_api.async_register_command(hass, ws_list_devices)
    websocket_api.async_register_command(hass, ws_forget_device)
    websocket_api.async_register_command(hass, ws_link_board)
    websocket_api.async_register_command(hass, ws_unlink_board)
    websocket_api.async_register_command(hass, ws_ping_devices)
    websocket_api.async_register_command(hass, ws_flash_device)
    websocket_api.async_register_command(hass, ws_set_device_settings)
    websocket_api.async_register_command(hass, ws_device_control)
    websocket_api.async_register_command(hass, ws_reboot_device)
    websocket_api.async_register_command(hass, ws_retest_tset_cap)
    websocket_api.async_register_command(hass, ws_set_max_tset)
    websocket_api.async_register_command(hass, ws_board_check_update)
    websocket_api.async_register_command(hass, ws_firmware_catalog)
    websocket_api.async_register_command(hass, ws_get_ot_log)
    websocket_api.async_register_command(hass, ws_get_debug_log)
    websocket_api.async_register_command(hass, ws_set_zone_schedule)
    websocket_api.async_register_command(hass, ws_exercise_valve)
    websocket_api.async_register_command(hass, ws_train_now)
    hass.data[key] = True



def _setup_health(hass, entry_id, controller, zones_out):
    """Build the normalized room list and run the setup analyzer."""
    try:
        entry = hass.config_entries.async_get_entry(entry_id)
        opts = dict(getattr(entry, "options", None) or {})
        opts["outdoor_source"] = getattr(controller, "outdoor_source", None)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("entry options unavailable for %s", entry_id,
                      exc_info=True)
        opts = {"outdoor_source": None}
    try:
        entity_ids = [s.entity_id for s in hass.states.async_all()]
    except Exception:  # noqa: BLE001
        _LOGGER.debug("states scan failed — setup analysis skips this poll",
                      exc_info=True)
        entity_ids = []

    setback_rooms = {}
    try:
        setback_rooms = (
            (controller.diagnostics().get("setbacks") or {}).get("rooms") or {}
        )
    except Exception:  # noqa: BLE001
        _LOGGER.debug("best-effort step failed", exc_info=True)
        pass

    zones_by_name = {
        getattr(z, "name", None): z
        for z in getattr(controller, "zones", []) or []
    }
    rooms = []
    for zo in zones_out:
        name = zo.get("name")
        if not name:
            continue
        z = zones_by_name.get(name)
        if z is None:
            continue
        sb = setback_rooms.get(name) or {}
        rooms.append({
            "name": name,
            "has_trv": bool(
                getattr(z, "trv_entities", None)
                or getattr(z, "trv_entity", None)
            ),
            "has_temp": zo.get("current_temperature") is not None,
            "valve_entity": getattr(z, "_trv_position_entity", None),
            "has_lux": bool(getattr(z, "_lux_sensor", None)),
            "has_co2": bool(getattr(z, "_co2_sensor", None)),
            "radiator_kw": getattr(z, "radiator_kw", None),
            # NOTE: the entity attribute is heater_control; heat_control is
            # only the *key name* in this dict. Nobody noticed the mismatch
            # before because every manual room reported "smart" here and the
            # analyzer kept suggesting valve/TRV work on observation-only rooms.
            "heat_control": getattr(z, "heater_control", "smart"),
            "lead_known": zo.get("lead_time_s") is not None,
            "setback_mature": bool(sb.get("mature")),
        })
    try:
        return _setup_analyze(entity_ids, opts, rooms)
    except Exception:  # noqa: BLE001
        # M1: an analyzer crash must not read as "nothing to fix" — the
        # checklist silently empty is a lie about the install's state.
        _LOGGER.warning("setup analyzer failed — checklist empty this poll",
                        exc_info=True)
        return []

def _is_num(v: Any) -> bool:
    try:
        float(v)
        return True
    except (TypeError, ValueError):
        return False


def _demo_mode(hass: HomeAssistant) -> bool:
    """True when any configured entry runs on the demo backend."""
    store = hass.data.get(DOMAIN, {})
    return any(
        isinstance(d, dict) and d.get("backend_type") == BACKEND_DEMO
        for d in store.values()
    )


def _zone_linked_devices(hass: HomeAssistant, zone) -> list[dict[str, Any]]:
    """Every device linked to a room, with its live HA state.

    Feeds the room card's warning badge and the devices-&-links card:
    unavailable/unknown states and missing sensors surface there.
    """
    out: list[dict[str, Any]] = []

    def _add(kind: str, eid: str | None) -> None:
        if not eid:
            return
        st = hass.states.get(eid)
        out.append(
            {
                "kind": kind,
                "entity_id": eid,
                "name": (st.name if st else None) or eid,
                "state": st.state if st else "unavailable",
                "temperature": (
                    float(st.attributes["current_temperature"])
                    if st and st.attributes.get("current_temperature") is not None
                    else None
                ),
            }
        )

    _add("temperature", getattr(zone, "temp_sensor_entity", None))
    _add("humidity", getattr(zone, "_humidity_sensor", None))
    for w in list(getattr(zone, "window_sensor_entities", []) or []):
        _add("window", w)
    trvs = list(getattr(zone, "trv_entities", None) or [])
    if not trvs and getattr(zone, "trv_entity", None):
        trvs = [getattr(zone, "trv_entity", None)]
    for t in trvs:
        _add("trv", t)
    if not out and getattr(zone, "entity_id", None):
        # nothing linked yet — the room's own climate entity is still a
        # device the panel can report on (demo mode always lands here)
        _add("trv", getattr(zone, "entity_id", None))
    return out


def _collect_status(hass: HomeAssistant) -> dict[str, Any]:
    store = hass.data.get(DOMAIN, {})
    demo_mode = _demo_mode(hass)
    boiler_info = None
    try:
        from .boiler_info import get_boiler_info

        bi = get_boiler_info(hass)
        if bi is not None:
            boiler_info = bi.as_dict()
    except Exception:  # noqa: BLE001
        _LOGGER.debug("boiler info unavailable", exc_info=True)
        boiler_info = None
    update_info = None
    try:
        from .update_checker import get_update_checker

        uc = get_update_checker(hass)
        if uc is not None:
            update_info = uc.info
    except Exception:  # noqa: BLE001
        _LOGGER.debug("update checker info unavailable", exc_info=True)
        update_info = None
    systems: list[dict[str, Any]] = []

    for entry_id, data in store.items():
        if not isinstance(data, dict) or "controller" not in data:
            continue
        controller = data["controller"]
        zones_out: list[dict[str, Any]] = []
        for zone in getattr(controller, "zones", []):
            entity_id = getattr(zone, "entity_id", None)
            state = hass.states.get(entity_id) if entity_id else None
            # M2 (2026-12-21 re-audit): ONE zone raising must not kill the
            # whole status — the panel read "Reconnecting…" while the real
            # fault was one room's attribute. The failing row degrades to
            # a minimal honest one and the failure is named in the log.
            try:
                row = {
                    "entity_id": entity_id,
                    "name": getattr(zone, "name", None)
                    or (state.name if state else "Zone"),
                    "current_temperature": getattr(zone, "native_current_temperature", None),
                    "target_temperature": getattr(zone, "native_target_temperature", None),
                    "hvac_mode": str(getattr(zone, "hvac_mode", "off")),
                    "hvac_action": str(getattr(zone, "hvac_action", "off")),
                    "preset_mode": getattr(zone, "preset_mode", "none"),
                    "boost_until": getattr(zone, "_boost_cancel", None) is not None,
                    # epoch SECONDS when the boost ends (None while not
                    # boosting) — the panel multiplies by 1000 for ms math
                    "boost_until_ts": getattr(zone, "_boost_until_ts", None),
                    # Read the cached demand rather than recomputing it: calling
                    # demand_level() here would run wants_heat()/_update_preheat()
                    # on every panel poll and mutate preheat state between ticks.
                    "demand_level": getattr(zone, "_demand", 0.0),
                    "window_open": getattr(zone, "paused", lambda: False)(),
                    "floor": getattr(zone, "floor", 0),
                    "heat_control": getattr(zone, "heater_control", "smart"),
                    "window_sensors": list(
                        getattr(zone, "window_sensor_entities", []) or []
                    ),
                    "schedule": [
                        {"days": list(w.get("days", [])), "start": w.get("start"),
                         "end": w.get("end"), "temp": w.get("temp")}
                        for w in (getattr(zone, "schedule", []) or [])
                    ],
                    "trv": getattr(zone, "trv_entity", None),
                    "linked_devices": _zone_linked_devices(hass, zone),
                    "trv_climates": list(
                        getattr(zone, "trv_entities", None)
                        or ([getattr(zone, "trv_entity", None)]
                            if getattr(zone, "trv_entity", None) else [])
                    ),
                    "humidity": getattr(zone, "current_humidity", None),
                    "humidity_sensor": (
                        getattr(zone, "_humidity_sensor", None)
                    ),
                    "temp_sensor": getattr(zone, "temp_sensor_entity", None),
                    # The TRV's device model (from the HA device registry) —
                    # the panel uses it to load the model's real product
                    # photo from zigbee2mqtt.io (dynamic per-device imagery;
                    # falls back to a generic vector when absent).
                    "trv_model": _trv_device_model(hass, getattr(zone, "trv_entity", None))
                    or (
                        # demo: no real hardware exists, so every room wears
                        # a real (existing) Z2M product photo for realism
                        demo_mode
                        and DEMO_TRV_MODELS[hash(zone.name or "") % len(DEMO_TRV_MODELS)]
                    ),
                    # small battery chips for the room's own hardware
                    "batteries": zone_batteries(
                        hass,
                        trvs=(
                            list(getattr(zone, "trv_entities", None) or [])
                            or [getattr(zone, "trv_entity", None)]
                        ),
                        temp_sensor=getattr(zone, "temp_sensor_entity", None),
                    ),
                    "temp_source": (
                        (getattr(zone, "extra_state_attributes", {}) or {}).get(
                            "temp_source"
                        )
                        if hasattr(zone, "extra_state_attributes")
                        else None
                    ),
                    "effective_setpoint": getattr(
                        zone, "effective_setpoint", lambda: None
                    )(),
                    "preheat": bool(getattr(zone, "_preheat_active", False)),
                    "lead_time_s": (
                        getattr(zone, "lead_time_s", lambda **k: None)(
                            to_comfort=getattr(zone, "preset_mode", "none")
                            in ("away", "eco")
                        )
                        if hasattr(zone, "lead_time_s")
                        else None
                    ),
                    "dead_time_s": (
                        getattr(zone, "_dead_time_s", lambda: None)()
                        if hasattr(zone, "_dead_time_s")
                        else None
                    ),
                    "state": state.state if state else None,
                    # underfloor-heating room data (floor mode)
                    "floor_loop_entity": (
                        getattr(zone, "_floor_loop", None)
                    ),
                    "floor_loop_on": (
                        getattr(zone, "_floor_state", None)
                        if getattr(zone, "heater_control", "") == "floor"
                        else None
                    ),
                    "floor_surface_entity": (
                        getattr(zone, "_floor_surface_sensor", None)
                    ),
                    "floor_surface_temp": (
                        float(st_surf.state)
                        if (st_surf := hass.states.get(
                                getattr(zone, "_floor_surface_sensor", "") or ""
                            )) is not None
                        and _is_num(st_surf.state)
                        else None
                    ),
                    # per-room self-learning model — keyed by the same room
                    # name schema; the learner migrates it on room rename.
                    "model": (
                        _learner.model.get(getattr(zone, "name", None))
                        if (_learner := data.get("controller").learner)
                        and _learner.model
                        else None
                    ),
                    # optional per-room sensors
                    "solar_gain": getattr(zone, "solar", None) is not None
                    and zone.solar.active,
                    "co2_ppm": (
                        round(zone.co2.ppm)
                        if getattr(zone, "co2", None) is not None
                        and zone.co2.ppm is not None
                        else None
                    ),
                    "needs_ventilation": (
                        zone.co2.needs_ventilation
                        if getattr(zone, "co2", None) is not None
                        else False
                    ),
                    "valve_pct": (
                        # THE CURRENT DEMAND, recomputed fresh — the last
                        # drive write is cadence-lagged and disagreed with
                        # the chip's live demand state (the owner's
                        # "66% but closed" incident: the pill froze while
                        # the room reached its dial). from_tick=False: a
                        # PURE read — this poll must not arm/disarm preheat
                        # nor push a TRV setpoint between ticks (the
                        # re-audit caught the mutation one branch down).
                        zone.valve_want_pct(from_tick=False)
                        if getattr(zone, "heater_control", "") == "valve"
                        and callable(getattr(zone, "valve_want_pct", None))
                        else getattr(zone, "_valve_pct", None)),
                    "coast_deg": getattr(zone, "_coast_deg", None),
                    "guidance": list(getattr(zone, "_route_guidance", []) or []),
                    "coast_pushed_sp": getattr(zone, "_coast_pushed_sp", None),
                    "blocked_by": (
                        zone.heating_blocked_by()
                        if hasattr(zone, "heating_blocked_by")
                        else None
                    ),
                    # Display-honest valve state ("open"/"closed"/None).
                    # valve_pct mirrors the TRV number entity, which is an
                    # opening limit, not a live position — the panel must
                    # not render it as one (see ZoneClimateEntity.valve_state).
                    "valve_state": getattr(zone, "valve_state", None),
                    "lux_sensor": getattr(zone, "_lux_sensor", None),
                    "co2_sensor": getattr(zone, "_co2_sensor", None),
                    "trv_position_entity": getattr(
                        zone, "_trv_position_entity", None
                    ),
                    "balance": (
                        zone.balance.report()
                        if getattr(zone, "balance", None) is not None
                        else None
                    ),
                    "radiator_kw": getattr(zone, "radiator_kw", None),
                    "radiator_kw_est": getattr(zone, "_radiator_kw_est", None),
                }
            except Exception:  # noqa: BLE001
                _LOGGER.warning(
                    "status build failed for zone %s — serving a minimal row",
                    getattr(zone, "name", "?"), exc_info=True)
                row = {
                    "entity_id": entity_id,
                    "name": getattr(zone, "name", None)
                    or (state.name if state else "Zone"),
                    "hvac_mode": str(getattr(zone, "hvac_mode", "off")),
                    "status_error": True,
                }
            zones_out.append(row)

        diag = {}
        if hasattr(controller, "diagnostics"):
            try:
                diag = controller.diagnostics()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("diagnostics failed", exc_info=True)

        _centry = hass.config_entries.async_get_entry(entry_id)
        systems.append(
            {
                "entry_id": entry_id,
                "hub_name": (getattr(_centry, "title", "") or ""),
                "linked_node": str(
                    (
                        hass.config_entries.async_get_entry(entry_id).data.get(CONF_NODE_ID)
                        if hass.config_entries.async_get_entry(entry_id)
                        else ""
                    )
                    or ""
                ).strip(),
                "demo": bool(diag.get("demo")),
                "backend": diag.get("backend")
                or data.get("backend_type")
                or getattr(data.get("backend"), "__class__", type("", (), {})).__name__,
                "flow_setpoint": getattr(controller, "flow_setpoint", None),
                "total_demand": getattr(controller, "total_demand", 0),
                "active_zones": list(getattr(controller, "active_zone_names", [])),
                "outdoor_temp": controller.outdoor_temp()
                if hasattr(controller, "outdoor_temp")
                else None,
                "curve_coeff": getattr(controller, "curve_coeff", None),
                "min_flow": getattr(controller, "min_flow", None),
                "max_flow": getattr(controller, "max_flow", None),
                "tset_cap": diag.get("tset_cap"),
                "ot": diag.get("ot_map"),
                "boiler": diag,
                # Flatten common diag blocks the panel reads as sys.*
                "gas": diag.get("gas"),
                "setbacks": diag.get("setbacks"),
                "warnings": diag.get("warnings"),
                "autotune": diag.get("autotune"),
                "schedule": diag.get("schedule"),
                "occupancy": diag.get("occupancy"),
                "wind_trim": diag.get("wind_trim"),
                "cycle_guard": diag.get("cycle_guard"),
                "boiler_info": boiler_info,
                "options": _options_view(
                    getattr(
                        hass.config_entries.async_get_entry(entry_id), "options", {}
                    )
                    or {}
                ),
                "setup": _setup_health(hass, entry_id, controller, zones_out),
                "update_info": update_info,
                "heatangel_log": list(
                    getattr(controller, "ha_log", []) or [])[-200:],
                "zones": zones_out,
                "holiday_preheat_at": getattr(controller, "_holiday_preheat_at", None),
                "holiday_until_ts": max(
                    (getattr(z, "holiday_until_ts", None) or 0
                     for z in getattr(controller, "zones", []) or []),
                    default=0,
                ) or None,
            }
        )

    mgr = get_firmware_manager(hass)
    devices = mgr.list_devices() if mgr else []
    # The fleet self-flash channel's visibility surface (H1, owner-approved):
    # what the boards will pull on their own cadence, and whether the last
    # manifest write had proven pairs.
    mirror = mgr.mirror_state() if mgr else None

    return {
        "domain": DOMAIN,
        "version": _integration_version(),
        "installed_version": _INSTALLED_VERSION_CACHE,
        "process_uptime_min": round(time.monotonic() / 60.0, 1),
        "systems": systems,
        "devices": devices,
        "firmware_catalog": mgr.catalog if mgr else [],
        "firmware_mirror": mirror,
        "support_url": "https://buymeacoffee.com/alexxbody",
        "docs": {
            "software": "https://github.com/ALeXXBody/home-climate-control",
            "hardware": "https://github.com/ALeXXBody/home-climate-system",
            "flash": "https://github.com/ALeXXBody/home-climate-system/blob/main/docs/flash.md",
        },
    }


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/get_curve", vol.Optional("entry_id"): str,})
@websocket_api.async_response
async def ws_get_curve(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Panel curve chart: operating-point ring + reference curve line."""
    data = {
        "points": [],
        "line": [],
        "params": {"coeff": None, "design": -10.0,
                   "min_flow": None, "max_flow": None,
                   "ref_setpoint": None},
    }
    _want_id, _want_dd = _pick_data(hass, msg)
    if _want_dd is not None:
        try:
            data = _want_dd["controller"].curve_data()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("curve_data failed", exc_info=True)
    connection.send_result(msg["id"], data)


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/get_forecast", vol.Optional("entry_id"): str,})
@websocket_api.async_response
async def ws_get_forecast(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """The week ahead: outdoor temperatures from a weather.* entity.

    Real deployments read the first healthy `weather.*` entity via HA's
    forecast service. The demo backend has no hardware or weather
    integration, so it synthesizes a plausible week so the panel's
    forecast view can be exercised on the bench.
    """
    hourly: list[dict[str, Any]] = []
    daily: list[dict[str, Any]] = []
    source: str | None = None
    out_now: float | None = None

    # Real weather wins when any healthy weather.* entity exists — even
    # on mixed installs where a demo entry also runs (the demo forecast
    # must never mask a real one).
    best = None
    # the entity picked at first setup wins; auto-discovery is the
    # fallback for systems configured before this option existed
    configured: str | None = None
    _want_id, _want_dd = _pick_data(hass, msg)
    if _want_id:
        _ent = hass.config_entries.async_get_entry(_want_id)
        _val = (getattr(_ent, "options", None) or {}).get(CONF_WEATHER_ENTITY)
        if _val:
            configured = str(_val)
    if configured is None:
        for entry_id in (hass.data.get(DOMAIN) or {}):
            ent = hass.config_entries.async_get_entry(entry_id)
            val = (getattr(ent, "options", None) or {}).get(CONF_WEATHER_ENTITY)
            if val:
                configured = str(val)
                break
    if configured:
        best = hass.states.get(configured)
        if best is not None and best.state in ("unavailable", "unknown"):
            best = None
    if best is None:
        for st in sorted(hass.states.async_all("weather"), key=lambda s: s.entity_id):
            if st.state not in ("unavailable", "unknown"):
                best = st
                break

    reason = None
    if best is None:
        n_weather = len(hass.states.async_all("weather"))
        reason = (
            f"no usable weather entity — {n_weather} weather.* state(s) exist, "
            "all unavailable/unknown" if n_weather else
            "no weather.* entity exists in Home Assistant — add one "
            "(e.g. Open-Meteo, Met.no)"
        )
    if best is None and _demo_mode(hass):
        out_now, hourly, daily = _demo_forecast(hass)
    elif best is not None:
        if best is not None:
            source = best.entity_id
            # The service returns {"forecast": [...]} — the old code read
            # "hourly"/"daily" keys that DO NOT EXIST in the response, so
            # every service-only integration (Open-Meteo) produced an
            # empty forecast; Met.no only survived via the legacy
            # attribute fallback below.
            hourly: list = []
            daily: list = []
            svc_errs: list[str] = []

            async def _svc(forecast_type: str) -> list:
                """weather.get_forecasts REQUIRES type: hourly|daily|
                twice_daily (the schema's only field). Call it the way
                HA's own UI does."""
                res = await hass.services.async_call(
                    "weather", "get_forecasts",
                    {"entity_id": source, "type": forecast_type},
                    blocking=True, return_response=True,
                )
                return list(((res or {}).get(source) or {})
                            .get("forecast") or [])

            for want_type, sink in (("hourly", "hourly"), ("daily", "daily")):
                try:
                    rows = await _svc(want_type)
                    if sink == "hourly":
                        hourly = rows
                    else:
                        daily = rows
                except Exception as err:  # noqa: BLE001 — recorded, shown
                    svc_errs.append(f"{want_type}: {err}")
            svc_err = "; ".join(svc_errs) or None
            if not hourly and daily:
                # hourly-only panel curve from daily rows, so the graph
                # still shows something for daily-only integrations.
                # The re-audit found this branch DEAD: no source ever has
                # a "hi" key at this point (service rows use temperature/
                # templow; "hi" only exists after the panel-side merge) —
                # the fallback always yielded an empty hourly curve. The
                # daily-row day temperature is "temperature" (templow is
                # the overnight low).
                hourly = [
                    {"datetime": d.get("datetime"),
                     "temperature": d.get("temperature"),
                     "condition": d.get("condition")}
                    for d in daily if d.get("temperature") is not None
                ]
            attrs_fc = best.attributes.get("forecast")
            if attrs_fc:
                if not hourly:
                    hourly = list(attrs_fc)
                # some integrations publish the DAILY rows in the legacy
                # attribute while the service serves hourly
                looks_daily = any("templow" in r for r in attrs_fc)
                if looks_daily and not daily:
                    daily = list(attrs_fc)
            if not daily and hourly:
                # derive the daily hi/lo from hourly rows when the source
                # doesn't split them (group by calendar day)
                by_day: dict[str, dict] = {}
                for r in hourly:
                    day = str(r.get("datetime", ""))[:10]
                    if not day:
                        continue
                    try:
                        temp = float(r.get("temperature"))
                    except (TypeError, ValueError):
                        continue
                    e = by_day.setdefault(
                        day, {"datetime": day, "hi": temp, "lo": temp,
                              "cond": r.get("condition")}
                    )
                    e["hi"] = max(e["hi"], temp)
                    e["lo"] = min(e["lo"], temp)
                daily = list(by_day.values())
            if out_now is None:
                # HA entity states are ALWAYS strings — an isinstance
                # (int, float) check never passes, so outdoor_now was
                # null on every real install (2026-12 audit M10).
                try:
                    out_now = float(best.state)
                except (TypeError, ValueError):
                    out_now = None

    def _keep_h(h: dict[str, Any]) -> dict[str, Any] | None:
        dt = h.get("datetime") or h.get("valid_time") or ""
        try:
            t = float(h.get("temperature"))
        except (TypeError, ValueError):
            return None
        return {"dt": dt, "t": round(t, 1), "cond": h.get("condition")}

    def _keep_d(d: dict[str, Any]) -> dict[str, Any] | None:
        dt = d.get("datetime") or d.get("valid_time") or ""
        try:
            hi = float(d.get("temperature"))
        except (TypeError, ValueError):
            return None
        lo = d.get("templow")
        try:
            lo = float(lo) if lo is not None else None
        except (TypeError, ValueError):
            lo = None
        return {"dt": dt, "hi": round(hi, 1), "lo": lo, "cond": d.get("condition")}

    if best is not None and not hourly and not daily:
        reason = svc_err or (
            f"weather source {source} answered but returned no usable "
            "temperature rows"
        )
    connection.send_result(
        msg["id"],
        {
            "source": source,
            "reason": reason,
            "outdoor_now": out_now,
            "hourly": [k for k in (_keep_h(h) for h in hourly) if k][:12],
            "daily": [k for k in (_keep_d(d) for d in daily) if k][:7],
        },
    )


def _demo_forecast(
    hass: HomeAssistant,
) -> tuple[float | None, list[dict[str, Any]], list[dict[str, Any]]]:
    """A believable outdoor week for the demo bench.

    Starts from the demo controller's outdoor temperature (so the curve
    agrees with the boiler card) and walks a diurnal sine through the
    next 36 hours plus a seven-day swing.
    """
    import math
    from datetime import datetime, timedelta, timezone

    base = 8.0
    for entry_id, data in (hass.data.get(DOMAIN) or {}).items():
        ctrl = data.get("controller") if isinstance(data, dict) else None
        if ctrl is None:
            continue
        val = getattr(ctrl, "outdoor_temp", None)
        if callable(val):
            try:
                val = val()
            except Exception:  # noqa: BLE001
                val = None
        if isinstance(val, (int, float)):
            base = float(val)
            break

    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    hourly: list[dict[str, Any]] = []
    for i in range(12):
        when = now + timedelta(hours=i)
        hour = when.hour
        t = base + 4.0 * math.sin(((hour - 9) / 24.0) * 2 * math.pi)
        hourly.append(
            {
                "datetime": when.isoformat(),
                "temperature": round(t, 1),
                "condition": "sunny" if 8 <= hour < 18 else "clear-night",
            }
        )
    daily: list[dict[str, Any]] = []
    conds = ["sunny", "cloudy", "partlycloudy", "partlycloudy", "rainy", "sunny", "snowy"]
    for i, cond in enumerate(conds):
        when = now + timedelta(days=i)
        hi = base + 2.5 + (i * -0.4 if i < 5 else 0.5)
        lo = base - 3.5 + (i * -0.3 if i < 5 else 0.2)
        daily.append(
            {"datetime": when.isoformat(), "temperature": round(hi, 1), "templow": round(lo, 1), "condition": cond}
        )
    return round(base, 1), hourly, daily


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/get_status", vol.Optional("entry_id"): str,})
@websocket_api.async_response
async def ws_get_status(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    await async_setup_firmware_manager(hass)
    _mgr = get_firmware_manager(hass)
    if _mgr is not None:
        _mgr.refresh_catalog_soon()  # M2: poll paths never stall inline
    connection.send_result(msg["id"], await _async_collect_status(hass))


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/set_zone",
        vol.Optional("entry_id"): str,
        vol.Required("entity_id"): str,
        vol.Optional("temperature"): vol.All(
            vol.Coerce(float), vol.Range(min=5, max=35)
        ),
        vol.Optional("hvac_mode"): vol.In(
            ("off", "heat", "heat_cool", "cool", "dry", "fan_only", "auto")
        ),
        vol.Optional("preset_mode"): vol.In(list(ZONE_PRESETS) + ["none"]),
        vol.Optional("boost_minutes"): vol.All(vol.Coerce(int), vol.Range(min=0, max=720)),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_set_zone(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    entity_id = msg["entity_id"]
    if not entity_id.startswith("climate."):
        connection.send_error(msg["id"], "invalid_entity", "Not a climate entity")
        return
    # Only allow controlling HCC zone entities, not arbitrary climate.*
    zone_obj = None
    _want = str(msg.get("entry_id") or "").strip()
    _store = hass.data.get(DOMAIN) or {}
    if _want and isinstance(_store.get(_want), dict) \
            and "controller" in _store[_want]:
        _search = [_store[_want]]
    else:
        _search = [d for d in _store.values()
                   if isinstance(d, dict) and "controller" in d]
    for data in _search:
        if not isinstance(data, dict) or "controller" not in data:
            continue
        for z in getattr(data["controller"], "zones", []) or []:
            if getattr(z, "entity_id", None) == entity_id:
                zone_obj = z
                break
        if zone_obj:
            break
    if zone_obj is None:
        connection.send_error(
            msg["id"], "invalid_entity", "Not a Home Climate Control zone"
        )
        return

    if "temperature" in msg:
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": entity_id, "temperature": msg["temperature"]},
            blocking=True,
        )
    if "hvac_mode" in msg:
        await hass.services.async_call(
            "climate",
            "set_hvac_mode",
            {"entity_id": entity_id, "hvac_mode": msg["hvac_mode"]},
            blocking=True,
        )
    if "preset_mode" in msg:
        await hass.services.async_call(
            "climate",
            "set_preset_mode",
            {"entity_id": entity_id, "preset_mode": msg["preset_mode"]},
            blocking=True,
        )
    if "boost_minutes" in msg:
        # timed boost — a backend timer reverts the room when it ends
        await zone_obj.async_boost_start(msg["boost_minutes"])

    connection.send_result(msg["id"], {"ok": True, "status": await _async_collect_status(hass)})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/calibrate_zone",
        vol.Optional("entry_id"): str,
        vol.Required("action"): vol.In(["start", "cancel"]),
        vol.Optional("zone"): str,
        vol.Optional("entity_id"): str,
    }
)
@websocket_api.async_response
async def ws_calibrate_zone(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Start or cancel a bootstrap heat-rate calibration for one room."""
    controller = None
    if msg["action"] == "start":
        zone = msg.get("zone")
        if not zone:
            connection.send_error(msg["id"], "invalid", "zone required to start")
            return
        _want = str(msg.get("entry_id") or "").strip()
        _store = hass.data.get(DOMAIN) or {}
        if _want and isinstance(_store.get(_want), dict) \
                and "controller" in _store[_want]:
            _cands = [_store[_want]]
        else:
            _cands = [d for d in _store.values()
                      if isinstance(d, dict) and "controller" in d]
        for data in _cands:
            if isinstance(data, dict) and "controller" in data:
                candidate = data["controller"]
                names = [
                    getattr(z, "name", None) for z in getattr(candidate, "zones", [])
                ]
                if zone in names:
                    controller = candidate
                    break
        if controller is None:
            connection.send_error(msg["id"], "not_found", "Unknown zone")
            return
    else:
        # Cancel: any controller with an active calibration session.
        for data in (hass.data.get(DOMAIN) or {}).values():
            if not isinstance(data, dict) or "controller" not in data:
                continue
            candidate = data["controller"]
            cal = getattr(candidate, "calibration", None)
            if cal is not None and getattr(cal, "active", lambda: False)():
                controller = candidate
                break
        if controller is None:
            # Fall back: cancel on first controller (no-op if idle).
            for data in (hass.data.get(DOMAIN) or {}).values():
                if isinstance(data, dict) and "controller" in data:
                    controller = data["controller"]
                    break
        if controller is None:
            connection.send_error(msg["id"], "not_found", "No controller")
            return

    try:
        if msg["action"] == "start":
            result = await controller.async_start_calibration(msg["zone"])
        else:
            result = await controller.async_cancel_calibration()
    except (ValueError, RuntimeError) as err:
        connection.send_error(msg["id"], "calibration_error", str(err))
        return

    connection.send_result(msg["id"], {**result, "status": await _async_collect_status(hass)})


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/set_holiday",
        vol.Optional("entry_id"): str,
    vol.Required("hours"): vol.All(vol.Coerce(float), vol.Range(min=0, max=720)),
    vol.Optional("preheat_lead_min"): vol.All(vol.Coerce(int), vol.Range(min=0, max=360)),
})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_set_holiday(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """House-wide away with return planning: every smart room holds the
    away preset until the return time; the revert fires PRE-HEAT LEAD
    minutes before the return so the house is warm on arrival."""
    import time as _time
    from homeassistant.helpers.event import async_call_later as _acl

    hours = float(msg["hours"])
    lead_min = int(msg.get("preheat_lead_min") or 45)
    now = _time.time()
    # M4 (2026-12-21 re-audit): the END branch ignored entry_id and ended
    # the holiday on EVERY hub while the start branch respected the
    # selector — ending on the viewed hub silently ended the demo one too.
    _want = str(msg.get("entry_id") or "").strip()
    if hours <= 0:
        # end holiday: revert every room right now
        if _want:
            _dd = (hass.data.get(DOMAIN) or {}).get(_want) or {}
            controllers = [d["controller"] for d in [_dd]
                           if isinstance(d, dict) and "controller" in d]
        else:
            controllers = [
                d["controller"] for d in (hass.data.get(DOMAIN) or {}).values()
                if isinstance(d, dict) and "controller" in d
            ]
        for c in controllers:
            cancel = getattr(c, "_holiday_cancel", None)
            if cancel:
                cancel()
                c._holiday_cancel = None
            for z in getattr(c, "zones", []) or []:
                if getattr(z, "heater_control", "smart") != "manual":
                    await z.async_holiday_end()
            sched = getattr(c, "schedule", None)
            if sched is not None:
                try:
                    sched.apply(force=True)
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("best-effort step failed", exc_info=True)
                    pass
            occ = getattr(c, "occupancy", None)
            if occ is not None:
                try:
                    occ.apply(force=True)
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("best-effort step failed", exc_info=True)
                    pass
        connection.send_result(msg["id"], {"ok": True, "status": await _async_collect_status(hass)})
        return
    until = now + hours * 3600
    revert_at = max(now + 5, until - lead_min * 60)

    if _want:
        _dd = (hass.data.get(DOMAIN) or {}).get(_want) or {}
        controllers = [d["controller"] for d in [_dd]
                       if isinstance(d, dict) and "controller" in d]
    else:
        controllers = [
            d["controller"] for d in (hass.data.get(DOMAIN) or {}).values()
            if isinstance(d, dict) and "controller" in d
        ]
    zones = [z for c in controllers for z in getattr(c, "zones", []) or []
             if getattr(z, "heater_control", "smart") != "manual"]

    # a new holiday replaces any running one
    for c in controllers:
        cancel = getattr(c, "_holiday_cancel", None)
        if cancel:
            cancel()
            c._holiday_cancel = None

    for z in zones:
        await z.async_holiday_start(until)

    async def _revert(_now=None):
        # Re-resolve controllers at fire time: a closure over the objects
        # captured at start would push setpoints into entities that a
        # reload has since replaced, while the fresh rooms stay away.
        live = [
            d["controller"] for d in (hass.data.get(DOMAIN) or {}).values()
            if isinstance(d, dict) and "controller" in d
        ]
        for c in live:
            c._holiday_cancel = None
            for z in getattr(c, "zones", []) or []:
                if getattr(z, "heater_control", "smart") == "manual":
                    continue
                z.hass.async_create_task(z.async_holiday_end())
            sched = getattr(c, "schedule", None)
            if sched is not None:
                try:
                    sched.apply(force=True)
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("best-effort step failed", exc_info=True)
                    pass
            occ = getattr(c, "occupancy", None)
            if occ is not None:
                try:
                    occ.apply(force=True)
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("best-effort step failed", exc_info=True)
                    pass

    for c in controllers:
        c._holiday_cancel = _acl(hass, revert_at - now, _revert)
        c._holiday_preheat_at = revert_at

    connection.send_result(msg["id"], {"ok": True, "status": await _async_collect_status(hass)})


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/get_boiler_wellbeing",
        vol.Optional("entry_id"): str,
})
@websocket_api.async_response
async def ws_get_boiler_wellbeing(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Boiler wellbeing from the training rows: flame share, modulation
    histogram, cycling behaviour, condensing share."""
    logger_ = None
    _want_id, _want_dd = _pick_data(hass, msg)
    _cands = [_want_dd] if _want_dd is not None else list(
        (hass.data.get(DOMAIN) or {}).values())
    for data in _cands:
        if isinstance(data, dict) and data.get("controller") is not None:
            logger_ = getattr(data["controller"], "datalogger", None)
            if logger_ is not None:
                break
    if logger_ is None:
        connection.send_result(msg["id"], {"available": False})
        return
    out = await hass.async_add_executor_job(logger_.wellbeing, 14)
    connection.send_result(msg["id"], out)


def _detect_trv_position_entity(
    hass: HomeAssistant,
    room_name: str,
    trv_climates: list[str] | None,
) -> str | None:
    """Best-guess the valve-position entity of a room's TRV.

    Candidates must link to the room: entity_id starting with one of the
    TRV slugs, or matching the room slug (entity or friendly name) with
    "valve" present. Scoring prefers an opening-degree number entity on
    the TRV's own slug, then any valve entity on that slug, then a room
    slug match. Only a helper — explicit user input always wins.
    """
    def _slug(s: str) -> str:
        return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")

    slugs: list[str] = []
    for t in trv_climates or []:
        s = _slug(str(t).strip().removeprefix("climate."))
        if s and s not in slugs:
            slugs.append(s)
    room_slug = _slug(room_name or "")
    if room_slug and room_slug not in slugs:
        slugs.append(room_slug)
    if not slugs:
        return None

    best: tuple[int, str] | None = None
    for st in hass.states.async_all("number"):
        eid = st.entity_id
        ent = eid[len("number."):]
        attrs = getattr(st, "attributes", None) or {}
        friendly = str(attrs.get("friendly_name") or "").lower()
        unit = str(attrs.get("unit_of_measurement") or "")
        haystack = f"{ent} {friendly}"
        if "valve" not in haystack:
            continue
        score = 0
        room_hit = bool(room_slug) and bool(
            re.search(rf"(^|_){re.escape(room_slug)}(_|$)", ent)
            or room_slug in friendly
        )
        for s in slugs:
            if s and (
                re.search(rf"(^|_){re.escape(s)}(_|$)", ent) or s in friendly
            ):
                score = max(score, 100)
        if score == 0 and room_hit:
            score = 50
        if score == 0:
            continue  # unlinked valves of other rooms are never picked
        # A valve position is % (or unitless); anything else (°C…) is noise.
        if unit and "%" not in unit:
            continue
        # Not every TRV exposes a valve position. Only entities that are
        # plainly a position readout qualify — a "valve" mention alone can
        # also be a control switch, a heat-available flag, zone count, etc.
        if not re.search(r"opening|closing|position|degree|pct", haystack):
            continue
        if "opening" in haystack:
            score += 15
        elif "closing" in haystack:
            score += 5
        cand = (score, eid)
        if best is None or cand[0] > best[0] or (cand[0] == best[0] and eid < best[1]):
            best = cand
    return best[1] if best else None


def _zone_entry_and_names(hass: HomeAssistant, zone_name: str,
                          want: str | None = None):
    """Find the config entry owning *zone_name*; returns (entry, names) or (None, []).

    Looks in OPTIONS first (the source of truth — survives crashes), then
    in the controller's in-memory list as a fallback for rooms that exist
    as entities but not yet in options (edge case during setup).
    """
    # Primary: OPTIONS — always current, never stale. A panel-selected
    # hub is checked first so two hubs may both own a room of the same
    # name and the command still lands on the one being viewed.
    entries = list(hass.config_entries.async_entries(DOMAIN))
    if want:
        entries.sort(key=lambda e: 0 if e.entry_id == want else 1)
    for entry in entries:
        zone_names = [
            z.get(CONF_ZONE_NAME)
            for z in _dedupe_zones(entry.options.get(CONF_ZONES, []))
        ]
        if zone_name in zone_names:
            return entry, zone_names
    # Fallback: controller entities (for rename of a room whose entity
    # exists but whose options entry was just added in this same tick)
    for entry_id, data in (hass.data.get(DOMAIN) or {}).items():
        if not isinstance(data, dict) or "controller" not in data:
            continue
        names = [
            getattr(z, "name", None)
            for z in getattr(data["controller"], "zones", [])
        ]
        if zone_name in names:
            entry = hass.config_entries.async_get_entry(entry_id)
            if entry is not None:
                return entry, names
    return None, []


async def _migrate_balance_store(hass: HomeAssistant, entry, old: str, new: str) -> None:
    """Carry a room's valve-balance history + auto-cap cooldown across a rename.

    The per-room balance Store is keyed by the room's unique_id (which embeds
    the name), so a rename would otherwise orphan two hours of valve samples
    and the auto-cap cooldown. Copy old → new and best-effort remove the old.
    """
    from homeassistant.helpers.storage import Store

    old_key = f"{entry.entry_id}_room_{old}_balance"
    new_key = f"{entry.entry_id}_room_{new}_balance"
    try:
        old_store = Store(hass, 1, old_key)
        data = await old_store.async_load()
    except Exception:  # noqa: BLE001
        # M1 (2026-12-21 re-audit): a failed load silently ORPHANED the
        # room's balance history + auto-cap cooldown — data loss with no
        # trace. The save-failure twin below logged; this one didn't.
        _LOGGER.warning(
            "balance-store migration: load of %s failed — the history "
            "stays under the old key", old_key, exc_info=True)
        return
    if not isinstance(data, dict) or not data:
        return
    try:
        new_store = Store(hass, 1, new_key)
        await new_store.async_save(data)
        remove = getattr(old_store, "async_remove", None)
        if callable(remove):
            await remove()
    except Exception:  # noqa: BLE001
        _LOGGER.debug("balance-store rename migration failed", exc_info=True)


# ── Editable integration options from the app Settings tab ────────────────
# Whitelist: only these keys may be written via home_climate_control/set_options.
# Numbers are (min, max) ranges; entity fields enforce domain prefixes;
# empty string/None on an optional entity field removes it from options.
_OPTION_RANGES: dict[str, tuple[float, float]] = {
    "min_flow_temp": (MIN_FLOW_TEMP_LIMIT, MAX_FLOW_TEMP_LIMIT),
    "max_flow_temp": (MIN_FLOW_TEMP_LIMIT, MAX_FLOW_TEMP_LIMIT),
    "curve_coeff": (CURVE_COEFF_MIN, CURVE_COEFF_MAX),
    "wind_max_delta": (1.0, 6.0),
    "boiler_min_modulation": (5.0, 80.0),
    "rated_heat_input_kw": (0.0, 200.0),
    "min_heat_input_kw": (0.0, 200.0),
    "nomod_duty_factor": (0.1, 1.0),
    "gas_calibration": (0.2, 5.0),
    "gas_price_per_kwh": (0.0, 100.0),
    "design_outdoor": (-35.0, 15.0),
}
_OPTION_BOOLS = (
    "auto_master",
    "balance_autocap",
    "auto_flowcap",
    "autotune_curve",
    "learn_setbacks",
    "wind_compensation",
    "duty_cycle_enabled",
    "occupancy_enabled",
    "notify_warnings",
    # HeatAngel authority toggles (the AI page writes these live)
    "ai_enabled",
    "ai_boiler",
    "route_guide",
    "route_autoapply",
)
_OPTION_ENTITY_SINGLE: dict[str, tuple[str, ...]] = {
    "outdoor_sensor": ("sensor.", "weather."),
    "wind_entity": ("weather.",),
    "forecast_weather_entity": ("weather.",),
    "schedule_entity": ("schedule.", "input_select.", "sensor.", "input_text."),
}
_OPTION_ENTITY_MULTI: dict[str, tuple[str, ...]] = {
    "occupancy_trackers": ("device_tracker.", "person.", "binary_sensor."),
}
_OPTION_DICTS = {"preset_temps"}
_OPTION_PRESETS = (
    "schedule_on_preset",
    "schedule_off_preset",
    "occupancy_away_preset",
    "occupancy_home_preset",
)

_OPTION_VIEW_DEFAULTS = {
    "curve_coeff": DEFAULT_CURVE_COEFF,
    "autotune_curve": True,
    "learn_setbacks": True,
    "min_flow_temp": DEFAULT_MIN_FLOW_TEMP,
    "max_flow_temp": DEFAULT_MAX_FLOW_TEMP,
    "boiler_min_modulation": DEFAULT_BOILER_MIN_MODULATION,
    "duty_cycle_enabled": True,
    "wind_max_delta": DEFAULT_WIND_MAX_DELTA,
    "schedule_on_preset": PRESET_COMFORT,
    "schedule_off_preset": PRESET_ECO,
    "occupancy_enabled": False,
    "occupancy_trackers": [],
    "occupancy_away_preset": PRESET_AWAY,
    "occupancy_home_preset": PRESET_COMFORT,
    "rated_heat_input_kw": 24.0,
    "min_heat_input_kw": 0.0,
    "nomod_duty_factor": 0.6,
    "gas_calibration": 1.0,
}


def _trv_device_model(hass: HomeAssistant, trv_entity: str | None) -> str | None:
    """The device model of a room's TRV, from the HA device registry.

    Zigbee2MQTT publishes the model it pairs with (e.g. "TRVZB"); the
    panel uses it to load that model's real product photo from
    zigbee2mqtt.io. Never raises: a registry miss or an unusual setup
    returns None and the panel falls back to the generic vector icon.
    """
    if not trv_entity or not isinstance(trv_entity, str):
        return None
    try:
        from homeassistant.helpers import device_registry as dr
        from homeassistant.helpers import entity_registry as er

        ent = er.async_get(hass).async_get(trv_entity)
        if ent is None or not ent.device_id:
            return None
        dev = dr.async_get(hass).async_get(ent.device_id)
        if dev is None:
            return None
        for candidate in (getattr(dev, "model_id", None), getattr(dev, "model", None)):
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
        return None
    except Exception:  # noqa: BLE001 — imagery is cosmetic, never heat
        return None


def _options_view(opts: dict) -> dict:
    """Effective editable-option values (defaults applied) for the panel."""
    view = {}
    for key, default in _OPTION_VIEW_DEFAULTS.items():
        val = opts.get(key, default)
        view[key] = val
    for key in ("outdoor_sensor", "wind_entity", "schedule_entity"):
        view[key] = opts.get(key)
    view["wind_compensation"] = opts.get(
        CONF_WIND_ENABLED, bool(opts.get(CONF_WIND_ENTITY))
    )
    view["gas_price_per_kwh"] = opts.get("gas_price_per_kwh")
    view["balance_autocap"] = opts.get("balance_autocap", False)
    view["auto_master"] = opts.get("auto_master", True)
    view["ai_enabled"] = opts.get("ai_enabled", True)
    view["ai_boiler"] = opts.get("ai_boiler", False)
    view["route_guide"] = opts.get("route_guide", True)
    view["route_autoapply"] = opts.get("route_autoapply", False)
    view["ai_room_exclusions"] = opts.get("ai_room_exclusions", [])
    view["notify_warnings"] = opts.get("notify_warnings", True)
    view["gas_price_bands"] = opts.get("gas_price_bands")
    view["auto_flowcap"] = opts.get("auto_flowcap", True)
    view["preset_temps"] = {
        **DEFAULT_PRESET_TEMPS,
        **(opts.get(CONF_PRESET_TEMPS) or {}),
    }
    return view


def _pick_data(hass: HomeAssistant, msg: dict | None):
    """The hub a panel command targets: an explicit entry_id wins; else
    the first loaded hub — single-hub houses see no change. With two or
    more hubs (demo + real, two boilers) this is what makes a command
    land on the hub the panel is actually showing."""
    want = str((msg or {}).get("entry_id") or "").strip()
    store = hass.data.get(DOMAIN) or {}
    if want:
        dd = store.get(want)
        if isinstance(dd, dict) and "controller" in dd:
            return want, dd
    for eid, dd in store.items():
        if isinstance(dd, dict) and "controller" in dd:
            return eid, dd
    return None, None


def _primary_entry(hass: HomeAssistant, want: str | None = None):
    """The config entry whose controller is loaded (else first of domain).
    `want` — a panel-selected hub — wins when that hub is loaded."""
    if want:
        data = (hass.data.get(DOMAIN) or {}).get(want) or {}
        if isinstance(data, dict) and "controller" in data:
            entry = hass.config_entries.async_get_entry(want)
            if entry is not None:
                return entry
    for entry_id, data in (hass.data.get(DOMAIN) or {}).items():
        if isinstance(data, dict) and "controller" in data:
            entry = hass.config_entries.async_get_entry(entry_id)
            if entry is not None:
                return entry
    for entry in hass.config_entries.async_entries(DOMAIN):
        return entry
    return None


def _hot_apply_bools(hass: HomeAssistant, entry, options: dict) -> None:
    """Apply boolean option toggles without unloading the climate platform."""
    data = (hass.data.get(DOMAIN) or {}).get(entry.entry_id) or {}
    controller = data.get("controller")
    if controller is None:
        return
    controller.auto_master = bool(options.get("auto_master", True))
    controller.balance_autocap = bool(options.get("balance_autocap", False))
    # HeatAngel: live authority changes — the very next tick obeys them
    controller.ai_enabled = bool(options.get("ai_enabled", True))
    controller.ai_boiler = bool(options.get("ai_boiler", False))
    controller.route_guide = bool(options.get("route_guide", True))
    controller.route_autoapply = bool(options.get("route_autoapply", False))
    try:
        controller.ai_room_exclusions = [
            str(x) for x in (options.get("ai_room_exclusions") or [])
        ]
    except (TypeError, ValueError):
        controller.ai_room_exclusions = []
    controller.auto_flowcap = bool(options.get("auto_flowcap", True))
    w = getattr(controller, "warnings", None)
    if w is not None:
        w.enabled = bool(options.get("notify_warnings", True))
    try:
        do = float(options.get("design_outdoor"))
    except (TypeError, ValueError):
        do = None
    if do is not None and -35.0 <= do <= 15.0:
        controller.design_outdoor = do   # hot-applied: the curve reads it per tick
    occupancy = getattr(controller, "occupancy", None)
    if occupancy is not None and hasattr(occupancy, "enabled"):
        was_enabled = bool(occupancy.enabled)
        occupancy.enabled = bool(options.get("occupancy_enabled", False))
        # Toggling occupancy on via the bool-only hot path must actually
        # install the state-change subscription — it was created disabled at
        # setup and async_start early-returned, so occupancy stayed inert.
        if (
            occupancy.enabled
            and not was_enabled
            and getattr(occupancy, "_unsub", None) is None
        ):
            occupancy.bind_zones(getattr(controller, "zones", []) or [])
            occupancy.async_start()
    wind = getattr(controller, "windtrim", None)
    if wind is not None and hasattr(wind, "enabled"):
        wind.enabled = bool(
            options.get("wind_compensation", getattr(wind, "enabled", False))
        )
    tuner = getattr(controller, "autotune", None)
    if tuner is not None and hasattr(tuner, "enabled"):
        tuner.enabled = bool(options.get("autotune_curve", True))
    setbacks = getattr(controller, "setbacks", None)
    if setbacks is not None and hasattr(setbacks, "enabled"):
        setbacks.enabled = bool(options.get("learn_setbacks", True))
    dutycycle = getattr(controller, "dutycycle", None)
    if dutycycle is not None and hasattr(dutycycle, "enabled"):
        dutycycle.enabled = bool(options.get("duty_cycle_enabled", True))


# Home Assistant's websocket_command decorator expects the raw schema
# mapping and reads schema.validators[0].schema["type"] itself. Do not wrap
# this in vol.Schema here; HA performs that wrapping internally.
_SET_OPTIONS_SCHEMA = {
    vol.Required("type"): f"{DOMAIN}/set_options",
        vol.Optional("entry_id"): str,
    # (L1, re-audit: the redundant Optional("id") is GONE — HA's dispatch
    # pre-validates id/type before this schema; declaring it here
    # weakened the base contract)
    **{
        vol.Optional(key): vol.Any(
            str, float, int, bool, list, dict, type(None)
        )
        for key in (
            set(_OPTION_RANGES)
            | set(_OPTION_BOOLS)
            | set(_OPTION_ENTITY_SINGLE)
            | set(_OPTION_ENTITY_MULTI)
            | set(_OPTION_PRESETS)
            | set(_OPTION_DICTS)
            | {"gas_price_bands", "ai_room_exclusions"}
        )
    },
}


@websocket_api.require_admin
@websocket_api.websocket_command(_SET_OPTIONS_SCHEMA)
@websocket_api.async_response
async def ws_set_options(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Edit integration options from the app Settings tab.

    Only whitelisted keys are accepted; numbers are range-checked, entity
    fields must carry the right domain prefix, presets must be valid. An
    empty value on an optional entity field removes it. Unknown keys are
    rejected (the panel never sends them).
    """
    entry = _primary_entry(hass)
    if entry is None:
        connection.send_error(msg["id"], "not_found", "No configured system")
        return

    patch: dict[str, Any] = {}
    pop_keys: list[str] = []

    def _err(code: str, text: str) -> None:
        connection.send_error(msg["id"], code, text)

    for key, raw in msg.items():
        if key in ("id", "type", "entry_id"):
            continue
        if key not in (
            set(_OPTION_RANGES) | set(_OPTION_BOOLS)
            | set(_OPTION_ENTITY_SINGLE) | set(_OPTION_ENTITY_MULTI)
            | set(_OPTION_PRESETS) | set(_OPTION_DICTS)
            | {"gas_price_bands", "ai_room_exclusions"}
        ):
            _err("unknown_option", f"Key not editable: {key}")
            return
        if key in _OPTION_RANGES:
            try:
                val = float(raw)
            except (TypeError, ValueError):
                _err("invalid_value", f"{key} must be a number")
                return
            lo, hi = _OPTION_RANGES[key]
            if not lo <= val <= hi:
                _err("invalid_value", f"{key} must be between {lo} and {hi}")
                return
            patch[key] = val
        elif key in _OPTION_BOOLS:
            patch[key] = bool(raw)
        elif key == "ai_room_exclusions":
            if raw is None:
                patch[key] = []
            else:
                if not isinstance(raw, list):
                    _err("invalid_value", "ai_room_exclusions must be a list")
                    return
                patch[key] = [str(x).strip()[:40] for x in raw
                              if str(x).strip()][:64]
        elif key in _OPTION_ENTITY_SINGLE:
            text = (str(raw) if raw is not None else "").strip()
            if not text:
                pop_keys.append(key)
                continue
            if not text.startswith(_OPTION_ENTITY_SINGLE[key]):
                _err("invalid_entity", f"{key} must be one of {', '.join(_OPTION_ENTITY_SINGLE[key])}*")
                return
            patch[key] = text
        elif key in _OPTION_ENTITY_MULTI:
            items = raw if isinstance(raw, list) else []
            cleaned = []
            for item in items:
                text = str(item).strip()
                if text and text.startswith(_OPTION_ENTITY_MULTI[key]):
                    cleaned.append(text)
            if not cleaned:
                pop_keys.append(key)
            else:
                patch[key] = cleaned
        elif key == "gas_price_bands":
            # tariff bands: a daily pattern of {from_hour, to_hour, price}.
            # An EMPTY list clears the bands (back to the flat price) —
            # without this the UI's band-clear could never reach the
            # backend and stale bands silently kept overriding it
            # (2026-12 audit H8).
            if not isinstance(raw, list):
                _err("invalid_value", "gas_price_bands must be a list")
                return
            if not raw:
                pop_keys.append(key)
                continue
            cleaned = []
            for i, band in enumerate(raw):
                if not isinstance(band, dict):
                    _err("invalid_value", f"gas_price_bands[{i}] must be an object")
                    return
                try:
                    fh = float(band["from_hour"])
                    th = float(band["to_hour"])
                    price = float(band["price"])
                except (KeyError, TypeError, ValueError):
                    _err("invalid_value", f"gas_price_bands[{i}] needs from_hour, to_hour, price")
                    return
                if not (0 <= fh < 24 and 0 <= th <= 24) or not 0 <= price <= 100:
                    _err("invalid_value", f"gas_price_bands[{i}] out of range")
                    return
                cleaned.append({"from_hour": fh, "to_hour": th, "price": price})
            patch[key] = cleaned
        elif key in _OPTION_DICTS:
            if not isinstance(raw, dict):
                _err("invalid_value", f"{key} must be an object")
                return
            cleaned = {}
            for pk, pv in raw.items():
                if pk not in DEFAULT_PRESET_TEMPS:
                    _err("invalid_value",
                         f"{key}: unknown preset '{pk}'")
                    return
                try:
                    pv = float(pv)
                except (TypeError, ValueError):
                    _err("invalid_value", f"{key}.{pk} must be a number")
                    return
                if not 5.0 <= pv <= 35.0:
                    _err("invalid_value",
                         f"{key}.{pk} must be between 5 and 35")
                    return
                cleaned[pk] = pv
            patch[key] = cleaned
        elif key in _OPTION_PRESETS:
            if raw not in ZONE_PRESETS:
                _err("invalid_value", f"{key} must be one of {', '.join(ZONE_PRESETS)}")
                return
            patch[key] = raw

    mn = patch.get("min_flow_temp", (entry.options or {}).get("min_flow_temp"))
    mx = patch.get("max_flow_temp", (entry.options or {}).get("max_flow_temp"))
    if mn is not None and mx is not None and float(mn) >= float(mx):
        _err("min_flow_above_max", "Min flow must be below max flow")
        return

    options = {**(entry.options or {}), **patch}
    for key in pop_keys:
        options.pop(key, None)
    # Rooms live in options["zones"]. A settings toggle must never drop them —
    # that is how enabling Auto-Optimize emptied the house.
    if CONF_ZONES in (entry.options or {}) and CONF_ZONES not in options:
        options[CONF_ZONES] = list(entry.options[CONF_ZONES])

    hass.config_entries.async_update_entry(entry, options=options)

    # Bool-only patches (Auto-Optimize master, occupancy, …) apply hot on
    # the running controller. Reloading the whole entry is what crashed the
    # climate platform and deleted every room. The HeatAngel exclusions
    # list is hot-applicable too — it is read per tick by the zones.
    bool_only = (set(patch) <= set(_OPTION_BOOLS)
                 | {"ai_room_exclusions"}) and not pop_keys
    if bool_only:
        _hot_apply_bools(hass, entry, options)
    else:
        await hass.config_entries.async_reload(entry.entry_id)
    connection.send_result(msg["id"], {"ok": True, "status": await _async_collect_status(hass)})


def validate_zone_name(names: list[str | None], new_name: str) -> str | None:
    """Returns an error string, or None when the name is acceptable."""
    name = (new_name or "").strip()
    if not name:
        return "Room name cannot be empty"
    if len(name) > 40:
        return "Room name too long (max 40 characters)"
    lowered = [str(n).strip().lower() for n in names if n]
    if name.lower() in lowered:
        return f"A room named '{name}' already exists"
    return None


FLOOR_MAX = 30
HEAT_CONTROLS = ("smart", "valve", "manual", "floor")


def build_zone_config(
    names: list[str | None],
    *,
    name: str,
    heat_control: str = HEAT_CONTROL_SMART,
    floor: int = 0,
    trv_climates: list[str] | None = None,
    temp_sensor: str | None = None,
    humidity_sensor: str | None = None,
    window_sensors: list[str] | None = None,
    lux_sensor: str | None = None,
    co2_sensor: str | None = None,
    trv_position_entity: str | None = None,
    radiator_kw: float | None = None,
    radiator_w: int | None = None,
    floor_loop_entity: str | None = None,
    floor_mixer_entity: str | None = None,
    floor_surface_sensor: str | None = None,
    floor_flow_sensor: str | None = None,
    floor_pump_entity: str | None = None,
    floor_surface_max: float | None = None,
    setpoint: float | None = None,
) -> dict[str, Any]:
    """Validate a new-room request; returns the zone dict or raises ValueError.

    Mirrors the config flow's zone step: a controlled (smart) room needs at
    least one addressable TRV; a manual-radiator room legitimately has none;
    a floor room needs at least a loop entity.
    """
    name = (name or "").strip()
    err = validate_zone_name(names, name)
    if err:
        raise ValueError(err)
    if heat_control not in HEAT_CONTROLS:
        raise ValueError("heat_control must be 'smart', 'valve', 'manual' or 'floor'")
    floor = max(0, min(FLOOR_MAX, int(floor or 0)))
    trvs = [t.strip() for t in (trv_climates or []) if t and t.strip()]
    if heat_control == HEAT_CONTROL_SMART and not trvs:
        raise ValueError("A smart room needs at least one TRV climate entity")
    if heat_control == HEAT_CONTROL_VALVE and not (trv_position_entity or "").strip():
        raise ValueError(
            "A valve room needs a TRV valve position (number) entity")
    if heat_control == HEAT_CONTROL_VALVE and not trvs:
        # A pinned TRV keeps its internal algorithm out of the way.
        raise ValueError("A valve room needs at least one TRV climate to pin")
    for t in trvs:
        if not t.startswith("climate."):
            raise ValueError(f"'{t}' is not a climate entity")
    sensor = (temp_sensor or "").strip() or None
    if sensor and not sensor.startswith("sensor."):
        raise ValueError(f"'{sensor}' is not a sensor entity")
    hum = (humidity_sensor or "").strip() or None
    if hum and not hum.startswith("sensor."):
        raise ValueError(f"'{humidity_sensor}' is not a sensor entity")
    windows = [w.strip() for w in (window_sensors or []) if w and w.strip()]
    lux = (lux_sensor or "").strip() or None
    if lux and not lux.startswith("sensor."):
        raise ValueError(f"'{lux}' is not a sensor entity")
    co2 = (co2_sensor or "").strip() or None
    if co2 and not co2.startswith("sensor."):
        raise ValueError(f"'{co2}' is not a sensor entity")
    valve_entity = (trv_position_entity or "").strip() or None
    if valve_entity and not valve_entity.startswith(("sensor.", "number.")):
        raise ValueError(f"'{valve_entity}' is not a sensor or number entity")
    # ── floor (underfloor heating) room fields ─────────────────────────
    loop_e = (floor_loop_entity or "").strip() or None
    mixer_e = (floor_mixer_entity or "").strip() or None
    surf_e = (floor_surface_sensor or "").strip() or None
    flow_e = (floor_flow_sensor or "").strip() or None
    pump_e = (floor_pump_entity or "").strip() or None
    if heat_control == HEAT_CONTROL_FLOOR:
        if not loop_e:
            raise ValueError(
                "A floor room needs a loop entity (switch.* for on/off"
                " thermal actuators, number.* for 0-100 opening)")
        if not loop_e.startswith(("switch.", "number.")):
            raise ValueError(
                f"'{loop_e}' is not a switch or number entity")
    for lbl, e in (("mixer", mixer_e), ("surface sensor", surf_e),
                   ("flow sensor", flow_e), ("pump", pump_e)):
        if e and not e.startswith(("switch.", "sensor.", "number.")):
            raise ValueError(f"Floor {lbl} '{e}' is not a switch/sensor/number entity")
    if pump_e and not (pump_e.startswith("switch.") or pump_e.startswith("number.")):
        raise ValueError(f"Floor pump '{pump_e}' must be a switch or number")
    surface_max = None
    if floor_surface_max is not None:
        try:
            surface_max = float(floor_surface_max)
        except (TypeError, ValueError):
            raise ValueError("floor_surface_max must be a number")
        if not 25.0 <= surface_max <= 35.0:
            raise ValueError("floor_surface_max must be between 25 and 35 °C")
    if radiator_w is not None:
        try:
            radiator_w = int(radiator_w)
        except (TypeError, ValueError):
            raise ValueError("radiator_w must be a whole number of watts")
        if not 0 <= radiator_w <= 20000:
            raise ValueError("radiator_w must be between 0 and 20000 W")
        # W is the UI unit; kW is the stored unit (duty maps, room rows).
        radiator_kw = radiator_w / 1000.0
    elif radiator_kw is not None:
        try:
            radiator_kw = float(radiator_kw)
        except (TypeError, ValueError):
            raise ValueError("radiator_kw must be a number")
        if not 0 <= radiator_kw <= 20:
            raise ValueError("radiator_kw must be between 0 and 20 kW")
    # The room's reference target. Manual rooms never call for heat, but
    # the comfort map and the card display need a number to show; smart
    # rooms start their dial here. The panel validates the range; this
    # guard double-checks anything that arrives directly.
    sp = DEFAULT_ZONE_SETPOINT
    if setpoint is not None:
        try:
            sp = float(setpoint)
        except (TypeError, ValueError):
            raise ValueError("setpoint must be a number")
        if not 5.0 <= sp <= 30.0:
            raise ValueError("setpoint must be between 5 and 30 °C")
    cfg = {
        CONF_ZONE_NAME: name,
        CONF_ZONE_TRV_CLIMATES: trvs,
        CONF_ZONE_TEMP_SENSOR: sensor,
        CONF_ZONE_WINDOW_SENSORS: windows,
        CONF_ZONE_FLOOR: floor,
        CONF_ZONE_HEAT_CONTROL: heat_control,
        "setpoint": sp,
    }
    if hum:
        cfg[CONF_ZONE_HUMIDITY_SENSOR] = hum
    if lux:
        cfg[CONF_ZONE_LUX_SENSOR] = lux
    if co2:
        cfg[CONF_ZONE_CO2_SENSOR] = co2
    if valve_entity:
        cfg[CONF_ZONE_TRV_POSITION] = valve_entity
    if loop_e:
        cfg["floor_loop_entity"] = loop_e
    if mixer_e:
        cfg["floor_mixer_entity"] = mixer_e
    if surf_e:
        cfg["floor_surface_sensor"] = surf_e
    if flow_e:
        cfg["floor_flow_sensor"] = flow_e
    if pump_e:
        cfg["floor_pump_entity"] = pump_e
    if surface_max is not None:
        cfg["floor_surface_max"] = surface_max
    if radiator_kw:
        cfg[CONF_ZONE_RADIATOR_KW] = radiator_kw
    return cfg


def validate_zone_update(
    names: list[str | None],
    *,
    new_name: str | None = None,
    floor: int | None = None,
    heat_control: str | None = None,
    device_fields: bool = False,
) -> str | None:
    """Validate any combination of room edits; error string or None."""
    if (
        new_name is None
        and floor is None
        and heat_control is None
        and not device_fields
    ):
        return "Nothing to change"
    if new_name is not None:
        err = validate_zone_name(names, new_name)
        if err:
            return err
    if floor is not None and not (0 <= int(floor) <= FLOOR_MAX):
        return f"Floor must be between 0 and {FLOOR_MAX}"
    if heat_control is not None and heat_control not in HEAT_CONTROLS:
        return "heat_control must be 'smart', 'valve', 'manual' or 'floor'"
    return None


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/rename_zone",
        vol.Optional("entry_id"): str,
        vol.Required("zone"): str,
        vol.Optional("new_name"): str,
        vol.Optional("setpoint"): vol.All(
            vol.Coerce(float), vol.Range(min=5, max=30)
        ),
        vol.Optional("floor"): vol.All(vol.Coerce(int), vol.Range(min=0, max=FLOOR_MAX)),
        vol.Optional("heat_control"): vol.In(HEAT_CONTROLS),
        vol.Optional("trv_climates"): [str],
        vol.Optional("temp_sensor"): vol.Any(str, None),
        vol.Optional("humidity_sensor"): vol.Any(str, None),
        vol.Optional("window_sensors"): [str],
        vol.Optional("lux_sensor"): vol.Any(str, None),
        vol.Optional("co2_sensor"): vol.Any(str, None),
        vol.Optional("trv_position_entity"): vol.Any(str, None),
        vol.Optional("radiator_kw"): vol.Any(vol.Coerce(float), None),
        vol.Optional("radiator_w"): vol.Any(vol.Coerce(int), None),
        vol.Optional("floor_loop_entity"): vol.Any(str, None),
        vol.Optional("floor_mixer_entity"): vol.Any(str, None),
        vol.Optional("floor_surface_sensor"): vol.Any(str, None),
        vol.Optional("floor_flow_sensor"): vol.Any(str, None),
        vol.Optional("floor_pump_entity"): vol.Any(str, None),
        vol.Optional("floor_surface_max"): vol.Any(vol.Coerce(float), None),
    }
)
@websocket_api.async_response
async def ws_rename_zone(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Update a room: rename and/or set floor / heater-control / devices.

    Any rename migrates learned history to the new key first; the options
    update reloads platforms so changes apply live.
    """
    entry, names = _zone_entry_and_names(
        hass, msg["zone"], msg.get("entry_id"))
    if entry is None:
        connection.send_error(msg["id"], "not_found", "Unknown zone")
        return

    new_name = (msg.get("new_name") or "").strip() or None
    floor = msg.get("floor")
    heat_control = msg.get("heat_control")
    trv_climates = msg.get("trv_climates")
    temp_sensor = msg.get("temp_sensor")
    window_sensors = msg.get("window_sensors")
    lux_sensor = msg.get("lux_sensor")
    co2_sensor = msg.get("co2_sensor")
    trv_position_entity = msg.get("trv_position_entity")
    radiator_kw = msg.get("radiator_kw")
    radiator_w = msg.get("radiator_w")
    humidity_sensor = msg.get("humidity_sensor")
    setpoint = msg.get("setpoint")
    floor_fields = {
        k: msg.get(k)
        for k in (
            "floor_loop_entity", "floor_mixer_entity",
            "floor_surface_sensor", "floor_flow_sensor",
            "floor_pump_entity", "floor_surface_max",
        )
        if k in msg
    }
    device_fields = (
        bool(floor_fields)
        or trv_climates is not None
        or "temp_sensor" in msg
        or "humidity_sensor" in msg
        or window_sensors is not None
        or "lux_sensor" in msg
        or "co2_sensor" in msg
        or "trv_position_entity" in msg
        or "radiator_kw" in msg
        or "radiator_w" in msg
    )
    err = validate_zone_update(
        [n for n in names if n != msg["zone"]],
        new_name=new_name,
        floor=floor,
        heat_control=heat_control,
        device_fields=device_fields,
    )
    if err is not None:
        connection.send_error(msg["id"], "invalid_name", err)
        return

    data = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    controller = data.get("controller") if isinstance(data, dict) else None
    if controller is None:
        connection.send_error(
            msg["id"], "not_loaded",
            "Zone platform not loaded — reload the integration and retry"
        )
        return
    zones_cfg = _dedupe_zones(entry.options.get(CONF_ZONES, []))
    new_zones = []
    for z in zones_cfg:
        if z.get(CONF_ZONE_NAME) != msg["zone"]:
            new_zones.append(z)
            continue
        z = dict(z)
        if new_name:
            z[CONF_ZONE_NAME] = new_name
        if floor is not None:
            z[CONF_ZONE_FLOOR] = int(floor)
        if heat_control is not None:
            z[CONF_ZONE_HEAT_CONTROL] = heat_control
        if setpoint is not None:
            # The room's reference target (manual rooms display it; smart
            # rooms start their dial there after the reload).
            try:
                sp = float(setpoint)
            except (TypeError, ValueError):
                connection.send_error(
                    msg["id"], "invalid_zone", "setpoint must be a number")
                return
            if not 5.0 <= sp <= 30.0:
                connection.send_error(
                    msg["id"], "invalid_zone",
                    "setpoint must be between 5 and 30 °C")
                return
            z["setpoint"] = sp
        if trv_climates is not None:
            trvs = [t.strip() for t in trv_climates if t and t.strip()]
            for t in trvs:
                if not t.startswith("climate."):
                    connection.send_error(
                        msg["id"], "invalid_zone", f"'{t}' is not a climate entity"
                    )
                    return
            effective_control = (
                heat_control if heat_control is not None
                else z.get(CONF_ZONE_HEAT_CONTROL, HEAT_CONTROL_SMART)
            )
            if effective_control == HEAT_CONTROL_SMART and not trvs:
                connection.send_error(
                    msg["id"], "invalid_zone",
                    "A smart room needs at least one TRV climate entity — "
                    "no changes written (this is what kept wiping rooms)"
                )
                return
            z[CONF_ZONE_TRV_CLIMATES] = trvs
            # Auto-detect the valve-position entity when a TRV set is
            # (re)configured and the room has none yet — never overwrite
            # a user-chosen or intentionally cleared value.
            if "trv_position_entity" not in msg and not z.get(
                CONF_ZONE_TRV_POSITION
            ):
                auto_valve = _detect_trv_position_entity(
                    hass, new_name or msg["zone"], trvs
                )
                if auto_valve:
                    z[CONF_ZONE_TRV_POSITION] = auto_valve
        if "temp_sensor" in msg:
            sensor = (temp_sensor or "").strip() or None
            if sensor and not sensor.startswith("sensor."):
                connection.send_error(
                    msg["id"], "invalid_zone", f"'{sensor}' is not a sensor entity"
                )
                return
            if sensor:
                z[CONF_ZONE_TEMP_SENSOR] = sensor
            else:
                z.pop(CONF_ZONE_TEMP_SENSOR, None)
        if "humidity_sensor" in msg:
            humv = (humidity_sensor or "").strip() or None
            if humv and not humv.startswith("sensor."):
                connection.send_error(
                    msg["id"], "invalid_zone", f"'{humidity_sensor}' is not a sensor entity"
                )
                return
            if humv:
                z[CONF_ZONE_HUMIDITY_SENSOR] = humv
            else:
                z.pop(CONF_ZONE_HUMIDITY_SENSOR, None)
        if window_sensors is not None:
            z[CONF_ZONE_WINDOW_SENSORS] = [
                w.strip() for w in window_sensors if w and w.strip()
            ]
        if "lux_sensor" in msg:
            lux = (lux_sensor or "").strip() or None
            if lux and not lux.startswith("sensor."):
                connection.send_error(
                    msg["id"], "invalid_zone", f"'{lux}' is not a sensor entity"
                )
                return
            if lux:
                z[CONF_ZONE_LUX_SENSOR] = lux
            else:
                z.pop(CONF_ZONE_LUX_SENSOR, None)
        if "co2_sensor" in msg:
            co2 = (co2_sensor or "").strip() or None
            if co2 and not co2.startswith("sensor."):
                connection.send_error(
                    msg["id"], "invalid_zone", f"'{co2}' is not a sensor entity"
                )
                return
            if co2:
                z[CONF_ZONE_CO2_SENSOR] = co2
            else:
                z.pop(CONF_ZONE_CO2_SENSOR, None)
        FLOOR_KEYS = (
            "floor_loop_entity", "floor_mixer_entity",
            "floor_surface_sensor", "floor_flow_sensor",
            "floor_pump_entity", "floor_surface_max",
        )
        for fk in FLOOR_KEYS:
            if fk not in msg:
                continue
            fv = (msg.get(fk) or "")
            if isinstance(fv, str):
                fv = fv.strip() or None
            if fv is None:
                z.pop(fk, None)
                continue
            if fk == "floor_surface_max":
                try:
                    fnum = float(fv)
                except (TypeError, ValueError):
                    connection.send_error(
                        msg["id"], "invalid_zone",
                        "floor_surface_max must be a number",
                    )
                    return
                if not 25.0 <= fnum <= 35.0:
                    connection.send_error(
                        msg["id"], "invalid_zone",
                        "floor_surface_max must be between 25 and 35 °C",
                    )
                    return
                z[fk] = fnum
                continue
            if not isinstance(fv, str) or not fv.startswith(
                ("switch.", "sensor.", "number.")
            ):
                connection.send_error(
                    msg["id"], "invalid_zone",
                    f"floor {fk} must be a switch/sensor/number entity",
                )
                return
            if len(fv) > 64:
                connection.send_error(
                    msg["id"], "invalid_zone", "entity id too long"
                )
                return
            z[fk] = fv
        if "trv_position_entity" in msg:
            valve = (trv_position_entity or "").strip() or None
            if valve and not valve.startswith(("sensor.", "number.")):
                connection.send_error(
                    msg["id"], "invalid_zone",
                    f"'{valve}' is not a sensor or number entity",
                )
                return
            if valve:
                z[CONF_ZONE_TRV_POSITION] = valve
            else:
                z.pop(CONF_ZONE_TRV_POSITION, None)
        if "radiator_w" in msg:
            # The UI unit (whole watts); kW is the stored unit.
            if radiator_w is None:
                z.pop(CONF_ZONE_RADIATOR_KW, None)
            else:
                try:
                    rw = int(radiator_w)
                except (TypeError, ValueError):
                    connection.send_error(
                        msg["id"], "invalid_zone",
                        "radiator_w must be a whole number of watts",
                    )
                    return
                if not 0 <= rw <= 20000:
                    connection.send_error(
                        msg["id"], "invalid_zone",
                        "radiator_w must be between 0 and 20000",
                    )
                    return
                z[CONF_ZONE_RADIATOR_KW] = rw / 1000.0
        elif "radiator_kw" in msg:
            # Legacy payload unit — kept for older integrations/scripts.
            if radiator_kw is None:
                z.pop(CONF_ZONE_RADIATOR_KW, None)
            else:
                try:
                    rkw = float(radiator_kw)
                except (TypeError, ValueError):
                    connection.send_error(
                        msg["id"], "invalid_zone", "radiator_kw must be a number"
                    )
                    return
                if not 0 <= rkw <= 20:
                    connection.send_error(
                        msg["id"], "invalid_zone",
                        "radiator_kw must be between 0 and 20",
                    )
                    return
                z[CONF_ZONE_RADIATOR_KW] = rkw
        new_zones.append(z)
    new_options = {**entry.options, CONF_ZONES: new_zones}
    # Migrate learned history before the reload swaps the entity out.
    if new_name:
        controller.rename_zone_learning(msg["zone"], new_name)
        data = hass.data.get(DOMAIN, {}).get(entry.entry_id)
        hist = data.get("room_history") if isinstance(data, dict) else None
        if hist is not None:
            hist.rename(msg["zone"], new_name)
        await _migrate_balance_store(hass, entry, msg["zone"], new_name)
    _LOGGER.info(
        "rename_zone %r → trv=%r temp=%r hum=%r floor=%r ctrl=%r (%d rooms)",
        msg["zone"],
        next((z.get("trv_climates") for z in new_zones
              if z.get(CONF_ZONE_NAME) == (new_name or msg["zone"])), None),
        next((z.get("temp_sensor") for z in new_zones
              if z.get(CONF_ZONE_NAME) == (new_name or msg["zone"])), None),
        next((z.get("humidity_sensor") for z in new_zones
              if z.get(CONF_ZONE_NAME) == (new_name or msg["zone"])), None),
        next((z.get("floor") for z in new_zones
              if z.get(CONF_ZONE_NAME) == (new_name or msg["zone"])), None),
        next((z.get("heat_control") for z in new_zones
              if z.get(CONF_ZONE_NAME) == (new_name or msg["zone"])), None),
        len(new_zones),
    )
    hass.config_entries.async_update_entry(entry, options=new_options)
    ZonesBackup(hass).save(new_zones, hass)
    await hass.config_entries.async_reload(entry.entry_id)
    connection.send_result(msg["id"], {"ok": True, "status": await _async_collect_status(hass)})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/add_zone",
        vol.Optional("entry_id"): str,
        vol.Required("name"): str,
        # H2 (2026-12-21 re-audit): the panel's New Room dialog sends the
        # target field as `setpoint` — without this key voluptuous
        # PREVENT_EXTRA rejected the whole message and adding a room with
        # a setpoint failed with ERR_INVALID_FORMAT. (rename_zone already
        # declared it — the sibling drift.)
        vol.Optional("setpoint"): vol.Any(vol.Coerce(float), None),
        vol.Optional("heat_control", default=HEAT_CONTROL_SMART): vol.In(HEAT_CONTROLS),
        vol.Optional("floor", default=0): vol.All(vol.Coerce(int), vol.Range(min=0, max=FLOOR_MAX)),
        vol.Optional("trv_climates", default=[]): [str],
        vol.Optional("temp_sensor"): str,
        vol.Optional("humidity_sensor"): str,
        vol.Optional("window_sensors", default=[]): [str],
        vol.Optional("lux_sensor"): str,
        vol.Optional("co2_sensor"): str,
        vol.Optional("trv_position_entity"): str,
        vol.Optional("radiator_kw"): vol.Any(vol.Coerce(float), None),
        vol.Optional("radiator_w"): vol.Any(vol.Coerce(int), None),
        vol.Optional("floor_loop_entity"): vol.Any(str, None),
        vol.Optional("floor_mixer_entity"): vol.Any(str, None),
        vol.Optional("floor_surface_sensor"): vol.Any(str, None),
        vol.Optional("floor_flow_sensor"): vol.Any(str, None),
        vol.Optional("floor_pump_entity"): vol.Any(str, None),
        vol.Optional("floor_surface_max"): vol.Any(vol.Coerce(float), None),
    }
)
@websocket_api.async_response
async def ws_add_zone(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Create a room from the panel; the options reload adds its entity."""
    # Any configured entry owns the room list (single-install typical).
    _want_id, _want_dd = _pick_data(hass, msg)
    entry = (hass.config_entries.async_get_entry(_want_id)
             if _want_id else None)
    if entry is None:
        connection.send_error(msg["id"], "not_found", "No configured system found")
        return

    # Validate against OPTIONS (the source of truth), not the controller's
    # in-memory list — the controller can be empty when the platform has
    # crashed, which used to make every add pass and create duplicates.
    existing = [
        z.get(CONF_ZONE_NAME)
        for z in _dedupe_zones(entry.options.get(CONF_ZONES, []))
    ]

    try:
        # Auto-detect the valve-position entity when the user left the
        # field empty: when a TRV is added we look for its valve entity.
        auto_valve = msg.get("trv_position_entity")
        if not (auto_valve or "").strip():
            auto_valve = _detect_trv_position_entity(
                hass, msg["name"], msg.get("trv_climates") or []
            )
        zone = build_zone_config(
            existing,
            name=msg["name"],
            heat_control=msg["heat_control"],
            floor=msg["floor"],
            trv_climates=msg["trv_climates"],
            temp_sensor=msg.get("temp_sensor"),
            humidity_sensor=msg.get("humidity_sensor"),
            window_sensors=msg["window_sensors"],
            lux_sensor=msg.get("lux_sensor"),
            co2_sensor=msg.get("co2_sensor"),
            trv_position_entity=auto_valve,
            radiator_w=msg.get("radiator_w"),
            radiator_kw=msg.get("radiator_kw"),
            floor_loop_entity=msg.get("floor_loop_entity"),
            floor_mixer_entity=msg.get("floor_mixer_entity"),
            floor_surface_sensor=msg.get("floor_surface_sensor"),
            floor_flow_sensor=msg.get("floor_flow_sensor"),
            floor_pump_entity=msg.get("floor_pump_entity"),
            floor_surface_max=msg.get("floor_surface_max"),
            setpoint=msg.get("setpoint"),
        )
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_zone", str(err))
        return

    zones_cfg = _dedupe_zones(entry.options.get(CONF_ZONES, []))
    zones_cfg.append(zone)
    new_options = {**entry.options, CONF_ZONES: zones_cfg}
    hass.config_entries.async_update_entry(entry, options=new_options)
    ZonesBackup(hass).save(zones_cfg, hass)
    await hass.config_entries.async_reload(entry.entry_id)
    connection.send_result(msg["id"], {"ok": True, "status": await _async_collect_status(hass)})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/remove_zone",
        vol.Optional("entry_id"): str,
        vol.Required("zone"): str,
    }
)
@websocket_api.async_response
async def ws_remove_zone(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Remove a room card: drops it from options; the entry reload cleans up."""
    entry, _names = _zone_entry_and_names(
        hass, msg["zone"], msg.get("entry_id"))
    if entry is None:
        connection.send_error(msg["id"], "not_found", "Unknown zone")
        return
    zones_cfg = _dedupe_zones(entry.options.get(CONF_ZONES, []))
    new_zones = [z for z in zones_cfg if z.get(CONF_ZONE_NAME) != msg["zone"]]
    if len(new_zones) == len(zones_cfg):
        connection.send_error(msg["id"], "not_found", "Unknown zone")
        return
    if not new_zones:
        connection.send_error(
            msg["id"], "last_zone", "Cannot remove the last remaining room"
        )
        return
    new_options = {**entry.options, CONF_ZONES: new_zones}
    # A removed room's learned history must not resurrect if the name is
    # ever reused: purge per-room stores BEFORE the reload. Tolerates a
    # not-loaded controller (the options update is what matters).
    # M5 (2026-12-21 re-audit): scope to the OWNING entry — the old loop
    # swept every hub, so two hubs with same-named rooms wiped the OTHER
    # hub's learned setbacks/history too.
    if isinstance(data := hass.data.get(DOMAIN, {}).get(entry.entry_id), dict) \
            and data.get("controller"):
        data["controller"].forget_zone_learning(msg["zone"])
        hist = data.get("room_history")
        if hist is not None:
            hist.forget(msg["zone"])
    await _remove_balance_store(hass, entry, msg["zone"])
    hass.config_entries.async_update_entry(entry, options=new_options)
    ZonesBackup(hass).save(new_zones, hass)
    await hass.config_entries.async_reload(entry.entry_id)
    connection.send_result(msg["id"], {"ok": True, "status": await _async_collect_status(hass)})


async def _remove_balance_store(
    hass: HomeAssistant, entry, old: str
) -> None:
    """Delete the removed room's balance store so re-adding the name starts
    fresh instead of resurrecting stale auto-cap cooldowns (mirror of the
    rename migration)."""
    from homeassistant.helpers.storage import Store

    try:
        store = Store(hass, 1, f"{entry.entry_id}_room_{old}_balance")
        await store.async_remove()
    except Exception:  # noqa: BLE001
        _LOGGER.debug("balance-store removal failed", exc_info=True)


def _stats_controller(hass: HomeAssistant, want: str | None = None):
    if want:
        dd = (hass.data.get(DOMAIN) or {}).get(want) or {}
        if isinstance(dd, dict) and getattr(dd.get("controller"), "stats", None):
            return dd["controller"].stats
    for data in (hass.data.get(DOMAIN) or {}).values():
        if isinstance(data, dict) and getattr(data.get("controller"), "stats", None):
            return data["controller"].stats
    return None


def _room_history(hass: HomeAssistant, want: str | None = None):
    if want:
        dd = (hass.data.get(DOMAIN) or {}).get(want) or {}
        if isinstance(dd, dict) and dd.get("room_history") is not None:
            return dd["room_history"]
    for data in (hass.data.get(DOMAIN) or {}).values():
        if isinstance(data, dict) and data.get("room_history") is not None:
            return data["room_history"]
    return None


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/get_room_history",
        vol.Optional("entry_id"): str,
    }
)
@websocket_api.async_response
async def ws_get_room_history(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Per-room temperature history for the card sparkline and charts."""
    hist = _room_history(hass, msg.get("entry_id"))
    if hist is None:
        connection.send_result(msg["id"], {"available": False})
        return
    targets: dict[str, float | None] = {}
    for data in (hass.data.get(DOMAIN) or {}).values():
        if not isinstance(data, dict):
            continue
        for z in getattr(data.get("controller"), "zones", []) or []:
            try:
                targets[getattr(z, "name", "?")] = z.effective_setpoint()
            except Exception:  # noqa: BLE001
                targets[getattr(z, "name", "?")] = None
    connection.send_result(
        msg["id"], {"available": True, "rooms": hist.as_payload(targets)}
    )


def _meter_comparator(hass: HomeAssistant, want: str | None = None):
    """The entry's meter comparator, when a meter sensor is configured."""
    if want:
        dd = (hass.data.get(DOMAIN) or {}).get(want) or {}
        if isinstance(dd, dict) and dd.get("meter_comparator") is not None:
            return dd["meter_comparator"]
    for data in (hass.data.get(DOMAIN) or {}).values():
        if isinstance(data, dict) and data.get("meter_comparator") is not None:
            return data["meter_comparator"]
    return None


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/get_meter_comparison",
        vol.Optional("entry_id"): str,
    }
)
@websocket_api.async_response
async def ws_get_meter_comparison(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Read-only: estimated vs metered daily gas + calibration suggestion.

    The suggestion is never applied automatically — the panel's Apply
    button writes the calibration through the normal options path.
    """
    from .gascal import suggest_calibration

    cmp_ = _meter_comparator(hass, msg.get("entry_id"))
    if cmp_ is None:
        connection.send_result(msg["id"], {"available": False,
                                           "reason": "no meter sensor configured"})
        return
    # M3 (2026-12-21 re-audit): the stats series and the gas calibration
    # must come from the SAME hub as the metered series — the old code
    # paired the viewed hub's meter against the FIRST hub's estimates.
    stats = _stats_controller(hass, msg.get("entry_id"))
    estimated = {}
    if stats is not None:
        for r in stats.days_list():
            estimated[r["day"]] = r.get("gas_kwh") or 0.0
    metered = cmp_.daily_kwh()
    _want = str(msg.get("entry_id") or "").strip()
    current_calib = None
    for eid, data in (hass.data.get(DOMAIN) or {}).items():
        if isinstance(data, dict) and getattr(
                data.get("controller"), "gas", None) is not None:
            if _want and eid != _want:
                continue   # scope to the viewed hub
            current_calib = data["controller"].gas.calibration
            break
    common = sorted(set(estimated) & set(metered))
    pairs = [(d, estimated[d], metered[d]) for d in common]
    suggestion = suggest_calibration(
        pairs, current_calib if current_calib is not None else 1.0)
    connection.send_result(msg["id"], {
        "available": True,
        "meter_daily": metered,
        "days": suggestion["days"],
        "suggested": suggestion["suggested"],
        "enough_data": suggestion["enough_data"],
        "pairs": suggestion["pairs"],
        "current_calibration": current_calib,
    })


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/get_stats",
        vol.Optional("entry_id"): str,
    }
)
@websocket_api.async_response
async def ws_get_stats(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Daily gas / heat-demand / outdoor buckets + 30-day trend."""
    stats = _stats_controller(hass, msg.get("entry_id"))
    if stats is None:
        connection.send_result(msg["id"], {"available": False})
        return
    connection.send_result(msg["id"], {"available": True, **stats.as_dict()})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/reset_stats",
        vol.Optional("entry_id"): str,
    }
)
@websocket_api.async_response
async def ws_reset_stats(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Panel Reset button: clears all day buckets and the gas meter."""
    stats = _stats_controller(hass, msg.get("entry_id"))
    if stats is None:
        connection.send_error(msg["id"], "not_found", "Statistics unavailable")
        return
    stats.reset()
    connection.send_result(msg["id"], {"ok": True, **stats.as_dict()})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/set_failsafe",
        vol.Optional("entry_id"): str,
        vol.Required("enable"): bool,
        vol.Required("flow"): vol.All(vol.Coerce(float), vol.Range(min=10, max=90)),
        vol.Required("grace_min"): vol.All(vol.Coerce(int), vol.Range(min=1, max=120)),
    }
)
@websocket_api.async_response
async def ws_set_failsafe(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Push connection-loss failsafe values to the HCS device (persisted there)."""
    backend = None
    _want = str(msg.get("entry_id") or "").strip()
    _store = hass.data.get(DOMAIN, {})
    _vals = [_store.get(_want)] if _want else list(_store.values())
    for data in _vals:
        if not isinstance(data, dict):
            continue
        cand = data.get("backend")
        if cand is not None and hasattr(cand, "async_set_failsafe_cfg"):
            backend = cand
            break
    if backend is None:
        connection.send_error(
            msg["id"], "no_backend", "Failsafe requires the Home Climate System backend"
        )
        return
    await backend.async_set_failsafe_cfg(
        msg["enable"], msg["flow"], msg["grace_min"]
    )
    connection.send_result(msg["id"], {"ok": True})


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/list_devices", vol.Optional("entry_id"): str,})
@websocket_api.async_response
async def ws_list_devices(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    mgr = await async_setup_firmware_manager(hass)
    mgr.refresh_catalog_soon()  # M2: poll paths never stall inline
    connection.send_result(
        msg["id"],
        {"devices": mgr.list_devices(), "catalog": mgr.catalog},
    )


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/forget_device",
        vol.Optional("entry_id"): str,
        vol.Required("node_id"): str,
    }
)
@websocket_api.async_response
async def ws_forget_device(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Remove a board from the Firmware tab list (wipes retained MQTT)."""
    mgr = await async_setup_firmware_manager(hass)
    result = await mgr.async_forget(msg["node_id"])
    if not result.get("ok"):
        connection.send_error(msg["id"], "forget_failed", result.get("error", "?"))
        return
    connection.send_result(msg["id"], {"ok": True, "devices": mgr.list_devices()})


def _selected_hcs_entry(hass, entry_id: str | None):
    entries = [
        entry for entry in hass.config_entries.async_entries(DOMAIN)
        if (getattr(entry, "data", None) or {}).get("backend", "hcs") == "hcs"
    ]
    if entry_id:
        return next((entry for entry in entries if entry.entry_id == entry_id), None)
    if len(entries) == 1:
        return entries[0]
    return None


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/link_board",
        # entry_id declared ONCE — the duplicated key shadowed itself and
        # which declaration won was vol-implementation-dependent
        # (adjacent-drift flag, 2026-12-21 audit).
        vol.Optional("entry_id"): str,
        vol.Required("node_id"): str,
    }
)
@websocket_api.async_response
async def ws_link_board(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Explicitly bind one discovered HCS board to this installation."""
    node_id = str(msg["node_id"]).strip()
    if not valid_node_id(node_id):
        connection.send_error(msg["id"], "invalid_node_id", "That board id is not valid.")
        return
    mgr = await async_setup_firmware_manager(hass)
    if node_id not in (mgr.devices if mgr else {}):
        connection.send_error(msg["id"], "unknown_node", "No board with that id has been discovered.")
        return
    entry = _selected_hcs_entry(hass, msg.get("entry_id"))
    if entry is None:
        connection.send_error(msg["id"], "entry_not_found", "Could not pick a single HCS integration to link.")
        return
    current = str((entry.data or {}).get(CONF_NODE_ID) or "").strip()
    if current and current != node_id:
        connection.send_error(msg["id"], "board_already_linked", "Unlink the current board before linking a different one.")
        return
    data = dict(entry.data or {})
    data[CONF_NODE_ID] = node_id
    hass.config_entries.async_update_entry(entry, data=data)
    await hass.config_entries.async_reload(entry.entry_id)
    connection.send_result(msg["id"], {"ok": True, "node_id": node_id})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/unlink_board",
        vol.Optional("entry_id"): str,
    }
)
@websocket_api.async_response
async def ws_unlink_board(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Explicitly remove the board binding; boiler control remains inert."""
    entry = _selected_hcs_entry(hass, msg.get("entry_id"))
    if entry is None:
        connection.send_error(msg["id"], "entry_not_found", "Could not pick a single HCS integration to unlink.")
        return
    data = dict(entry.data or {})
    data[CONF_NODE_ID] = ""
    hass.config_entries.async_update_entry(entry, data=data)
    await hass.config_entries.async_reload(entry.entry_id)
    connection.send_result(msg["id"], {"ok": True})


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/ping_devices", vol.Optional("entry_id"): str,})
@websocket_api.async_response
async def ws_ping_devices(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    mgr = await async_setup_firmware_manager(hass)
    await mgr.async_ping()
    connection.send_result(msg["id"], {"ok": True, "devices": mgr.list_devices()})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/device_control",
        vol.Optional("entry_id"): str,
        vol.Required("node_id"): str,
        vol.Required("key"): str,
        vol.Optional("value"): vol.Any(bool, int, float, str, None),
        vol.Optional("curve"): dict,
    }
)
@websocket_api.async_response
async def ws_device_control(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    mgr = await async_setup_firmware_manager(hass)
    if msg.get("curve") is not None:
        result = await mgr.async_apply_wc_curve(msg["node_id"], msg["curve"])
    else:
        result = await mgr.async_send_control(msg["node_id"], msg["key"], msg.get("value"))
    if not result.get("ok"):
        connection.send_error(
            msg["id"], "control_failed", result.get("error") or "failed"
        )
        return
    connection.send_result(msg["id"], result)


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/set_device_settings",
        vol.Optional("entry_id"): str,
        vol.Required("node_id"): str,
        vol.Required("settings"): dict,
    }
)
@websocket_api.async_response
async def ws_set_device_settings(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    mgr = await async_setup_firmware_manager(hass)
    result = await mgr.async_push_settings(msg["node_id"], msg["settings"])
    if not result.get("ok"):
        connection.send_error(
            msg["id"], "settings_failed", result.get("error") or "failed"
        )
        return
    connection.send_result(msg["id"], result)


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/flash_device",
        vol.Optional("entry_id"): str,
        vol.Required("node_id"): str,
        vol.Optional("url"): str,
        vol.Optional("catalog_id"): str,
        vol.Optional("force"): bool,
    }
)
@websocket_api.async_response
async def ws_flash_device(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    mgr = await async_setup_firmware_manager(hass)
    url = msg.get("url") or ""
    if url:
        from urllib.parse import urlsplit

        scheme = urlsplit(url).scheme.lower()
        if scheme not in ("http", "https"):
            connection.send_error(
                msg["id"], "bad_url", f"Unsupported url scheme: {scheme or 'none'}"
            )
            return
    catalog_id = msg.get("catalog_id")
    item = None
    if catalog_id:
        item = catalog_item(mgr.catalog, catalog_id)
        if item and not url:
            url = item.get("url") or ""
        elif item is None:
            connection.send_error(
                msg["id"], "unknown_catalog_id", f"No such firmware: {catalog_id}"
            )
            return
    if not url:
        connection.send_error(msg["id"], "missing_url", "Provide url or catalog_id")
        return

    # Board guard: refuse images built for another board unless forced.
    # Prefix match allows e.g. lolin_c3_mini_gw image on lolin_c3_mini.
    dev = mgr.devices.get(msg["node_id"])
    if (
        item
        and dev is not None
        and dev.board
        and item.get("board")
        and dev.board != item["board"]
        and not dev.board.startswith(item["board"])
        and not item["board"].startswith(dev.board)
        and not msg.get("force", False)
    ):
        connection.send_error(
            msg["id"],
            "board_mismatch",
            f"Image is for '{item['board']}' but device reports "
            f"'{dev.board}'. Pass force=true to flash anyway.",
        )
        return

    result = await mgr.async_trigger_ota(
        msg["node_id"], url, target_version=(item or {}).get("version")
    )
    if not result.get("ok"):
        connection.send_error(
            msg["id"], "flash_failed", result.get("error") or "flash failed"
        )
        return
    connection.send_result(msg["id"], result)


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/reboot_device",
        vol.Optional("entry_id"): str,
        vol.Required("node_id"): str,
    }
)
@websocket_api.async_response
async def ws_reboot_device(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    mgr = await async_setup_firmware_manager(hass)
    if msg["node_id"] not in mgr.devices:
        connection.send_error(
            msg["id"], "unknown_node", f"No such device: {msg['node_id']}"
        )
        return
    result = await mgr.async_reboot(msg["node_id"])
    connection.send_result(msg["id"], result)


@websocket_api.require_admin
@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/retest_tset_cap", vol.Optional("entry_id"): str,}
)
@websocket_api.async_response
async def ws_retest_tset_cap(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """One-click re-test of the learned boiler CH ceiling.

    Publishes clear_tset_cap to the linked board (needs firmware 1.5.33+;
    older boards ignore the unknown topic and keep their ceiling). The
    board forgets the ceiling, the next TSet write goes out unclamped, and
    the echoes re-learn the real limit within seconds — a genuine ceiling
    re-latches on its own. Resets the gap watch so the alarm re-evaluates
    from zero; it dismisses itself when the gap closes.
    """
    entry = _primary_entry(hass, msg.get("entry_id"))
    data = (hass.data.get(DOMAIN) or {}).get(
        entry.entry_id, {}) if entry else {}
    controller = data.get("controller") if isinstance(data, dict) else None
    backend = getattr(controller, "backend", None)
    if backend is None or not hasattr(backend, "tset_cap"):
        connection.send_error(
            msg["id"], "not_supported",
            "No linked HCS board (demo mode has no ceiling to re-test)",
        )
        return
    await backend.async_clear_tset_cap()
    if controller is not None:
        controller._cap_gap_ticks = 0
    connection.send_result(msg["id"], {"ok": True})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/set_max_tset",
        vol.Optional("entry_id"): str,
        vol.Required("value"): vol.Any(vol.Coerce(float), int),
    }
)
@websocket_api.async_response
async def ws_set_max_tset(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Set the boiler's Max CH water setpoint (OT ID 57) via the board.

    Range-guarded 20–90 °C; the firmware clamps to the boiler's stated ID 49
    range when known and the next sweep's read-back is the verdict. Needs
    board firmware 1.5.35+ (older boards ignore the unknown topic).
    """
    try:
        value = float(msg["value"])
    except (TypeError, ValueError):
        connection.send_error(msg["id"], "invalid_value",
                              "value must be a number")
        return
    if not 20.0 <= value <= 90.0:
        connection.send_error(msg["id"], "invalid_value",
                              "value must be between 20 and 90")
        return
    entry = _primary_entry(hass)
    data = (hass.data.get(DOMAIN) or {}).get(
        entry.entry_id, {}) if entry else {}
    controller = data.get("controller") if isinstance(data, dict) else None
    backend = getattr(controller, "backend", None)
    if backend is None or not hasattr(backend, "tset_cap"):
        connection.send_error(
            msg["id"], "not_supported",
            "No linked HCS board (demo mode has no boiler ceiling)",
        )
        return
    await backend.async_set_max_tset(value)
    connection.send_result(msg["id"], {"ok": True, "value": value})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/board_check_update", vol.Optional("entry_id"): str,}
)
@websocket_api.async_response
async def ws_board_check_update(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Nudge the linked board to fetch the firmware catalog right now.

    Same pull path as the board's own 6 h cadence, just immediate — the
    answer to "push an update without waiting or clicking through a flash
    wizard". Deferred on the board while a burn or an OTA is in flight.
    Needs board firmware 1.5.36+; older boards ignore the unknown topic.
    """
    entry = _primary_entry(hass)
    data = (hass.data.get(DOMAIN) or {}).get(
        entry.entry_id, {}) if entry else {}
    controller = data.get("controller") if isinstance(data, dict) else None
    backend = getattr(controller, "backend", None)
    if backend is None or not hasattr(backend, "tset_cap"):
        connection.send_error(
            msg["id"], "not_supported",
            "No linked HCS board (demo mode has nothing to update)",
        )
        return
    await backend.async_check_update()
    connection.send_result(msg["id"], {"ok": True})


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/firmware_catalog", vol.Optional("entry_id"): str,})
@websocket_api.async_response
async def ws_firmware_catalog(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    mgr = await async_setup_firmware_manager(hass)
    connection.send_result(msg["id"], {"catalog": mgr.catalog})


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/get_boiler_catalog", vol.Optional("entry_id"): str,}
)
@websocket_api.async_response
async def ws_get_boiler_catalog(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Manufacturer/model catalog for the panel dropdowns."""
    from .boilers import catalog_payload

    connection.send_result(msg["id"], catalog_payload())


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/set_boiler_info",
        vol.Optional("entry_id"): str,
        vol.Optional("make"): str,
        vol.Optional("model"): str,
    }
)
@websocket_api.async_response
async def ws_set_boiler_info(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Persist the manually selected boiler make/model."""
    from .boiler_info import get_boiler_info

    bi = get_boiler_info(hass)
    if bi is None:
        connection.send_error(msg["id"], "not_ready", "Boiler info not set up")
        return
    await bi.async_set_selection(msg.get("make"), msg.get("model"))
    connection.send_result(msg["id"], {"ok": True, "info": bi.as_dict()})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/check_updates", vol.Optional("entry_id"): str,}
)
@websocket_api.async_response
async def ws_check_updates(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Force an immediate firmware-update check against GitHub releases."""
    from .firmware_manager import async_setup_firmware_manager
    from .update_checker import get_update_checker

    # Refresh the published firmware catalog too, so a freshly released
    # board image is selectable in the same pass.
    mgr = await async_setup_firmware_manager(hass)
    await mgr.async_refresh_catalog(force=True)

    uc = get_update_checker(hass)
    if uc is None:
        connection.send_error(msg["id"], "not_ready", "Checker not started")
        return
    info = await uc.async_check(force=True)
    connection.send_result(msg["id"], {"ok": True, "info": info})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/set_github_token",
        vol.Optional("entry_id"): str,
        vol.Optional("token"): str,
    }
)
@websocket_api.async_response
async def ws_set_github_token(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Store an optional personal access token (raises the API rate limit)."""
    from .update_checker import get_update_checker

    uc = get_update_checker(hass)
    if uc is None:
        connection.send_error(msg["id"], "not_ready", "Checker not started")
        return
    await uc.async_set_token(msg.get("token"))
    connection.send_result(msg["id"], {"ok": True})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/get_ot_log",
        vol.Optional("entry_id"): str,
        vol.Required("node_id"): str,
        vol.Optional("clear", default=False): bool,
    }
)
@websocket_api.async_response
async def ws_get_ot_log(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    mgr = await async_setup_firmware_manager(hass)
    result = await mgr.async_get_ot_log(msg["node_id"], msg["clear"])
    connection.send_result(msg["id"], result)


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/train_now",
        vol.Optional("entry_id"): str,
    }
)
@websocket_api.async_response
async def ws_train_now(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Immediately dispatch the per-house training (admin)."""
    _want = str(msg.get("entry_id") or "").strip()
    _store = hass.data.get(DOMAIN, {}) or {}
    _vals = [_store.get(_want)] if _want else list(_store.values())
    for data in _vals:
        controller = data.get("controller") if isinstance(data, dict) else None
        learner = getattr(controller, "learner", None)
        if learner is None:
            continue
        # H3: a no-op train (already training / no data dir) must never
        # read as success — surface the reason as a typed error so the
        # panel's catch shows it.
        reason = learner.force_train()
        if reason:
            connection.send_error(msg["id"], "train_skipped", reason)
            return
        connection.send_result(msg["id"], {"ok": True})
        return
    connection.send_error(msg["id"], "not_found", "no learner")


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/set_zone_schedule",
        vol.Optional("entry_id"): str,
        vol.Required("zone"): str,
        vol.Required("schedule"): list,
    }
)
@websocket_api.async_response
async def ws_set_zone_schedule(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Set one room's time program (per-room schedule).

    Segments: {days: [0-6] (0=Mon), start: 'HH:MM', end: 'HH:MM', temp: °C}.
    A start after its end wraps midnight (the window belongs to its start
    day). Overlapping windows on the same day are rejected — ambiguity in
    a program is a bug the user would otherwise never see. Empty list
    clears the program (the room returns to its constant setpoint).
    Applies through the same options-update + reload path as room edits.
    """
    from .zone import validate_zone_schedule, schedule_overlaps

    schedule = validate_zone_schedule(msg["schedule"])
    if msg["schedule"] and not schedule:
        connection.send_error(
            msg["id"], "invalid_schedule",
            "No valid segment in schedule (need days 0-6, HH:MM start/end, "
            "temp 5-30)")
        return
    if schedule_overlaps(schedule):
        connection.send_error(
            msg["id"], "overlapping_schedule",
            "Two windows overlap on the same day — adjust the times")
        return
    entry = _primary_entry(hass, msg.get("entry_id"))
    if entry is None:
        connection.send_error(msg["id"], "not_found", "No configured system")
        return
    zones = list((entry.options or {}).get(CONF_ZONES) or [])
    idx = next((i for i, z in enumerate(zones)
                if isinstance(z, dict)
                and str(z.get(CONF_ZONE_NAME, "")) == msg["zone"]), None)
    if idx is None:
        connection.send_error(
            msg["id"], "not_found", f"Unknown room: {msg['zone']}")
        return
    zone = dict(zones[idx])
    if schedule:
        zone["schedule"] = schedule
    else:
        zone.pop("schedule", None)
    zones[idx] = zone
    options = dict(entry.options or {})
    options[CONF_ZONES] = zones
    hass.config_entries.async_update_entry(entry, options=options)
    await hass.config_entries.async_reload(entry.entry_id)
    connection.send_result(msg["id"], {"ok": True, "schedule": schedule})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/exercise_valve",
        vol.Optional("entry_id"): str,
        vol.Required("zone"): str,
    }
)
@websocket_api.async_response
async def ws_exercise_valve(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Manual anti-stick valve maintenance (full travel sweep, ~2 min)."""
    _want = str(msg.get("entry_id") or "").strip()
    _store = hass.data.get(DOMAIN, {}) or {}
    _vals = [_store.get(_want)] if _want else list(_store.values())
    for data in _vals:
        controller = data.get("controller") if isinstance(data, dict) else None
        zones = getattr(controller, "zones", None) or []
        z = next((x for x in zones if getattr(x, "name", None) == msg["zone"]), None)
        if z is None:
            continue
        fn = getattr(z, "force_valve_exercise", None)
        if callable(fn):
            hass.async_create_task(fn())
            connection.send_result(msg["id"], {"ok": True})
            return
    connection.send_error(msg["id"], "not_found", "zone not found")


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/get_debug_log",
        vol.Optional("entry_id"): str,
    }
)
@websocket_api.async_response
async def ws_get_debug_log(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Rolling in-memory event feed for the secret debug screen."""
    events: list = []
    for data in (hass.data.get(DOMAIN, {}) or {}).values():
        controller = data.get("controller") if isinstance(data, dict) else None
        log = getattr(controller, "_debug_log", None)
        ring = getattr(controller, "_learner_ring", None)
        if isinstance(log, list) and log:
            # The AI's shadow trail lives in its own ring so control-tick
            # chatter can never bury it. Merge newest-first, no duplicates.
            if isinstance(ring, list) and ring:
                seen = {id(e) for e in ring}
                events = [e for e in log if id(e) not in seen] + list(ring)
            else:
                events.extend(log)
            break  # one system per install; take the configured controller
    # Newest first for a log-screen read.
    events.reverse()
    connection.send_result(msg["id"], {"ok": True, "events": events})
