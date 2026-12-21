"""Home Assistant repair issues for conditions the panel badges also show.

Badges live inside the panel; repair issues surface the same conditions in
Settings → Repairs, where HA users actually look. The evaluator is a pure
function over plain values so it can be matrix-tested; the watcher only
translates its output into issue-registry calls.

Issue ids (stable, additive):
* ``board_telemetry_stalled`` — no board telemetry for 15+ minutes while the
  integration is loaded (never in demo mode);
* ``outdoor_temperature_missing`` — heating is on and no outdoor source is
  available;
* ``room_temperature_missing_<room>`` — a smart room in Heat mode has no
  usable temperature reading and its TRV reports no heating
  (heating_blocked_by() == "no_temperature").
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from homeassistant.components.climate import HVACMode
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# Mirrors the backend's deaf-watch threshold (15 min without any leaf).
BOARD_STALLED_AFTER_S = 900.0

RECHECK_INTERVAL_S = 300.0


@dataclass(frozen=True)
class RepairSpec:
    """One repair issue the watcher should keep alive."""

    issue_id: str
    severity: str  # ir.IssueSeverity value as a plain string
    translation_key: str
    placeholders: dict = field(default_factory=dict)


def evaluate_repairs(
    *,
    board_last_rx_age: float | None,
    board_ever_online: bool,
    deaf_threshold_s: float,
    ch_on: bool,
    outdoor_temp: float | None,
    rooms: list[tuple[str, bool, str | None]],
    boiler_fault: bool = False,
    fault_text: str | None = None,
    pressure_facts: dict | None = None,
) -> list[RepairSpec]:
    """Pure evaluation — no HA objects inside.

    board_last_rx_age: seconds since the last board telemetry frame
        (None = nothing has ever arrived).
    board_ever_online: whether the board has announced itself at all.
    rooms: (name, hvac_heat, blocked_by) triples for every zone.
    """
    out: list[RepairSpec] = []

    stalled = board_last_rx_age is None or board_last_rx_age > deaf_threshold_s
    if stalled and board_ever_online:
        node = "board"
        out.append(RepairSpec(
            issue_id="board_telemetry_stalled",
            severity="error",
            translation_key="board_telemetry_stalled",
            placeholders={"node": node},
        ))
    elif stalled and board_last_rx_age is None:
        # nothing has ever arrived: only complain once the board was
        # expected — i.e. when heating is on and we cannot see anything
        if ch_on:
            out.append(RepairSpec(
                issue_id="board_telemetry_stalled",
                severity="error",
                translation_key="board_telemetry_stalled",
                placeholders={"node": "board"},
            ))

    if ch_on and outdoor_temp is None:
        out.append(RepairSpec(
            issue_id="outdoor_temperature_missing",
            severity="warning",
            translation_key="outdoor_temperature_missing",
            placeholders={},
        ))

    for name, hvac_heat, blocked_by in rooms:
        if hvac_heat and blocked_by == "no_temperature":
            out.append(RepairSpec(
                issue_id=f"room_temperature_missing_{name}",
                severity="warning",
                translation_key="room_temperature_missing",
                placeholders={"room": name},
            ))

    # Boiler health (2026-12-04): faults and pressure trends.
    if boiler_fault:
        out.append(RepairSpec(
            issue_id="boiler_fault_active",
            severity="error",
            translation_key="boiler_fault_active",
            placeholders={"detail": fault_text or "fault reported"},
        ))
    pf = pressure_facts or {}
    if pf.get("low_now"):
        out.append(RepairSpec(
            issue_id="boiler_pressure_low",
            severity="error",
            translation_key="boiler_pressure_low",
            placeholders={"pressure": str(pf.get("latest", ""))},
        ))
    if pf.get("slow_loss"):
        out.append(RepairSpec(
            issue_id="boiler_pressure_slow_loss",
            severity="warning",
            translation_key="boiler_pressure_slow_loss",
            placeholders={},
        ))
    if (pf.get("topups_30d") or 0) >= 3:
        out.append(RepairSpec(
            issue_id="boiler_pressure_topups",
            severity="warning",
            translation_key="boiler_pressure_topups",
            placeholders={"count": str(pf.get("topups_30d"))},
        ))
    return out


class RepairsWatch:
    """Keeps the issue registry in step with the evaluator's output."""

    def __init__(self, hass: HomeAssistant, controller, backend) -> None:
        self._hass = hass
        self._controller = controller
        self._backend = backend
        self._active: dict[str, RepairSpec] = {}
        from .pressure_watch import PressureWatch

        self._pressure = PressureWatch(hass)
        self._pressure_loaded = False

    def _collect(self) -> list[RepairSpec]:
        c = self._controller
        ch_on = bool(getattr(c, "_ch_on", False))
        try:
            outdoor = c.outdoor_temp() if hasattr(c, "outdoor_temp") else None
        except Exception:  # noqa: BLE001
            outdoor = None
        rooms: list[tuple[str, bool, str | None]] = []
        for z in getattr(c, "zones", []) or []:
            try:
                blocked = z.heating_blocked_by() if hasattr(
                    z, "heating_blocked_by") else None
            except Exception:  # noqa: BLE001
                blocked = None
            rooms.append((
                getattr(z, "name", None) or "?",
                getattr(z, "_hvac_mode", None) == HVACMode.HEAT
                and getattr(z, "heater_control", "") != "manual",
                blocked,
            ))
        # board telemetry state (demo backends have no node state at all)
        age: float | None = None
        ever_online = False
        fault = False
        fault_text: str | None = None
        pressure: float | None = None
        try:
            st = getattr(self._backend, "_state", lambda: None)()
            if st is not None:
                last_rx = getattr(st, "last_rx", None)
                ever_online = bool(getattr(st, "online", False)) or last_rx is not None
                if last_rx is not None:
                    import time as _t
                    age = max(0.0, _t.monotonic() - last_rx)
                else:
                    age = None
                # Boiler fault: the board's own verdict (fault/ok/unknown);
                # fall back to the diagnostic text for older firmware.
                diag_state = getattr(st, "diag_state", None)
                fault_text = getattr(st, "fault_text", None)
                if diag_state == "fault":
                    fault = True
                elif diag_state is None and fault_text:
                    fault = True
                pressure = getattr(st, "pressure", None)
        except Exception:  # noqa: BLE001
            age = None
        deaf = getattr(
            type(self._backend), "DEAF_WATCH_INACTIVE_S", BOARD_STALLED_AFTER_S
        )

        # Pressure history: one sample per local day, persisted.
        pressure_facts: dict | None = None
        try:
            if self._pressure.observe(
                    pressure,
                    temp=getattr(self._backend, "flow_temp", None)):
                self._hass.async_create_task(self._pressure.async_save())
            facts = self._pressure.evaluate()
            pressure_facts = facts if facts.get("days") else None
        except Exception:  # noqa: BLE001
            pressure_facts = None

        return evaluate_repairs(
            board_last_rx_age=age,
            board_ever_online=ever_online,
            deaf_threshold_s=deaf,
            ch_on=ch_on,
            outdoor_temp=outdoor,
            rooms=rooms,
            boiler_fault=fault,
            fault_text=fault_text,
            pressure_facts=pressure_facts,
        )

    async def async_tick(self, now=None) -> None:
        """Create new issues and delete resolved ones."""
        if not self._pressure_loaded:
            try:
                await self._pressure.async_load()
            except Exception:  # noqa: BLE001 - the watch still runs, but
                # on an EMPTY pressure history: a failed load must be
                # visible or a pressure incident reads as "no data" with
                # no reason why (2026-12-21 audit).
                _LOGGER.warning(
                    "the pressure store failed to load — the pressure "
                    "watch starts blind this session", exc_info=True)
            self._pressure_loaded = True
        desired: dict[str, RepairSpec] = {
            s.issue_id: s for s in self._collect()
        }
        for issue_id, spec in desired.items():
            if issue_id in self._active:
                continue
            self._active[issue_id] = spec
            try:
                ir.async_create_issue(
                    self._hass,
                    DOMAIN,
                    issue_id,
                    is_fixable=False,
                    severity=ir.IssueSeverity(spec.severity),
                    translation_key=spec.translation_key,
                    translation_placeholders={
                        k: str(v) for k, v in spec.placeholders.items()
                    },
                )
            except Exception:  # noqa: BLE001
                self._active.pop(issue_id, None)
        for issue_id in list(self._active):
            if issue_id not in desired:
                self._active.pop(issue_id, None)
                try:
                    ir.async_delete_issue(self._hass, DOMAIN, issue_id)
                except Exception:  # noqa: BLE001 - best-effort cleanup
                    _LOGGER.debug("repair issue %s delete failed", issue_id,
                                  exc_info=True)

    async def async_stop(self) -> None:
        """Clear every issue we created (integration unload)."""
        for issue_id in list(self._active):
            self._active.pop(issue_id, None)
            try:
                ir.async_delete_issue(self._hass, DOMAIN, issue_id)
            except Exception:  # noqa: BLE001 - best-effort cleanup
                _LOGGER.debug("repair issue %s delete failed on unload",
                              issue_id, exc_info=True)
