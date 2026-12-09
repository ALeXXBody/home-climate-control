"""Proactive warnings — the house speaks before the human notices.

The control loop already knows when something is wrong: a window left
open, a dying TRV battery, a temperature sensor gone dark. Those signals
should reach the user, not sit in a checklist. This module evaluates the
obvious ones on a slow cadence, de-duplicates them (each warning at most
once per cooldown), and delivers new ones as Home Assistant
persistent notifications. The active list also lands in the status so
the panel can show what is currently wrong.
"""
from __future__ import annotations

import logging
import time
from typing import Any

from homeassistant.core import HomeAssistant

from .battery import zone_batteries

_LOGGER = logging.getLogger(__name__)

WINDOW_OPEN_MIN = 30       # window open this long → warn
SENSOR_DOWN_MIN = 10       # temp sensor unavailable this long → warn
TRV_DOWN_MIN = 15          # TRV not accepting control this long → warn
BATTERY_PCT = 20           # battery below this → warn
BATTERY_LOW_SUSTAIN_S = 1800   # low must PERSIST this long → warn
BATTERY_CLEAR_HYS = 10     # cleared only at BATTERY_PCT + this
COOLDOWN_S = 6 * 3600      # same warning at most once per cooldown
CHECK_EVERY_S = 60         # internal throttle


class HccWarnings:
    """Evaluates warning conditions, de-duplicates, delivers, remembers."""

    def __init__(self, hass: HomeAssistant | None) -> None:
        self.hass = hass
        self.enabled = True
        self.active: list[dict[str, Any]] = []
        self._last_run = 0.0
        self._since: dict[str, float] = {}
        self._fired_at: dict[str, float] = {}
        # battery flap control: a TRVZB's reported % dips while its valve
        # motor runs (the cells sag under load) and recovers at rest —
        # 19 % → 100 % → 19 % within minutes. The warning needs a low
        # reading that PERSISTS, and clears only on a real recovery.
        self._bat_low_since: dict[str, float] = {}
        self._bat_warned: set[str] = set()

    # ------------------------------------------------------------- delivery
    async def _deliver(self, key: str, title: str, message: str) -> None:
        if self.hass is None:
            return
        try:
            await self.hass.services.async_call(
                "persistent_notification",
                "create",
                {
                    "title": title,
                    "message": message,
                    "notification_id": f"home_climate_control_{key}",
                },
                blocking=False,
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("warning delivery failed: %s", key, exc_info=True)

    # ---------------------------------------------------------------- check
    async def check(self, controller, options: dict[str, Any] | None = None) -> list[dict]:
        now = time.time()
        if now - self._last_run < CHECK_EVERY_S:
            return self.active
        self._last_run = now
        if not self.enabled:
            return self.active

        fired: list[tuple[str, str, str]] = []
        true_keys: set[str] = set()  # conditions that hold right now
        zones = getattr(controller, "zones", []) or []
        for z in zones:
            name = getattr(z, "name", None) or "?"
            # 1. window open too long (heating paused behind it)
            key = f"window:{name}"
            if callable(getattr(z, "paused", None)) and z.paused():
                true_keys.add(key)
                since = self._since.setdefault(key, now)
                open_min = int((now - since) / 60)
                if open_min >= WINDOW_OPEN_MIN and key not in {
                    w["key"] for w in self.active
                } and not any(k == key for k, _, _ in fired):
                    if self._cooldown_ok(key, now):
                        fired.append((
                            key,
                            f"Home Climate — window open in {name}",
                            f"The {name} window has been open for {open_min} minutes "
                            "and heating is paused behind it. Close it to resume.",
                        ))
            else:
                self._since.pop(key, None)
            # 2. temperature sensor gone dark
            key = f"sensor:{name}"
            ent = getattr(z, "_temp_sensor", None)
            state = (
                self.hass.states.get(ent)
                if ent and self.hass
                else None
            )
            if ent and (state is None or state.state in ("unavailable", "unknown")):
                true_keys.add(key)
                since = self._since.setdefault(key, now)
                down_min = int((now - since) / 60)
                if down_min >= SENSOR_DOWN_MIN and not any(
                    k == key for k, _, _ in fired
                ) and key not in {w["key"] for w in self.active}:
                    if self._cooldown_ok(key, now):
                        fired.append((
                            key,
                            f"Home Climate — {name} sensor offline",
                            f"The temperature sensor for {name} ({ent}) has been "
                            f"unavailable for {down_min} minutes. The room is "
                            "flying blind until it returns.",
                        ))
            else:
                self._since.pop(key, None)
            # 2b. a TRV that stopped accepting control: the room is
            # flying blind — heat cannot be commanded into it (the
            # Master Bedroom degraded silently at 23:28; its select
            # vanished, its setpoint writes stopped landing — nothing
            # warned for hours). Detected by the TRV climate entity
            # being unavailable or having no setpoint to hold.
            try:
                trv_ent = getattr(z, "trv_entity", None)
                if not trv_ent:
                    trvs2 = list(getattr(z, "trv_entities", None) or [])
                    trv_ent = trvs2[0] if trvs2 else None
                if trv_ent:
                    tst = self.hass.states.get(trv_ent) if self.hass else None
                    tstate = getattr(tst, "state", None)
                    tsp = (getattr(tst, "attributes", {}) or {}).get("temperature") \
                        if tst is not None else None
                    dead = (tst is None or tstate in ("unavailable", "unknown")
                            or tsp is None)
                    tkey = f"trvdown:{trv_ent}"
                    if dead:
                        true_keys.add(tkey)
                        since = self._since.setdefault(tkey, now)
                        down_min = int((now - since) / 60)
                        if (down_min >= TRV_DOWN_MIN
                                and tkey not in {w["key"] for w in self.active}
                                and not any(k == tkey for k, _, _ in fired)
                                and self._cooldown_ok(tkey, now)):
                            fired.append((
                                tkey,
                                f"Home Climate — {name} TRV not responding",
                                f"The TRV for {name} ({trv_ent}) has not "
                                f"accepted a setpoint for {down_min} minutes "
                                "— the room cannot be commanded. Wake the "
                                "device (a button press) or check the "
                                "Zigbee bridge.",
                            ))
                    else:
                        self._since.pop(tkey, None)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("trv-down check failed", exc_info=True)
            # 3. dying TRV batteries — the batteries helper is keyword-only;
            # it must be fed the room's TRVs and temp sensor, not a bare
            # positional entity id (the old call raised on every cycle and
            # was silently swallowed — battery warnings never fired).
            try:
                trvs = list(getattr(z, "trv_entities", None) or [])
                if not trvs and getattr(z, "trv_entity", None):
                    trvs = [getattr(z, "trv_entity", None)]
                if not trvs and getattr(z, "entity_id", None):
                    trvs = [getattr(z, "entity_id", None)]
                for b in zone_batteries(
                    self.hass,
                    trvs=trvs,
                    temp_sensor=getattr(z, "_temp_sensor", None),
                ) or []:
                    lvl = b.get("level")
                    bkey = f"battery:{b.get('entity') or name}"
                    low = isinstance(lvl, (int, float)) and lvl < BATTERY_PCT
                    recovered = (isinstance(lvl, (int, float))
                                 and lvl >= BATTERY_PCT + BATTERY_CLEAR_HYS)
                    if low:
                        # a motor-driven voltage sag dips the reported %
                        # for minutes and recovers — only a low reading
                        # that PERSISTS warns (the flap incident: the
                        # alert rode 19 % ↔ 100 % motor cycles)
                        since = self._bat_low_since.setdefault(bkey, now)
                        if (now - since) < BATTERY_LOW_SUSTAIN_S:
                            continue
                        true_keys.add(bkey)
                        if bkey in {w["key"] for w in self.active} or any(
                            k == bkey for k, _, _ in fired
                        ):
                            continue
                        if self._cooldown_ok(bkey, now):
                            fired.append((
                                bkey,
                                "Home Climate — TRV battery low",
                                f"{b.get('name') or name}: battery at {lvl}% — "
                                "replace it before the valve stops reporting.",
                            ))
                            self._bat_warned.add(bkey)
                    elif recovered:
                        # a real recovery: reset the flap state entirely
                        self._bat_low_since.pop(bkey, None)
                        self._bat_warned.discard(bkey)
                    elif bkey in self._bat_warned:
                        # between fire (20 %) and clear (30 %): HOLD the
                        # warning — a boundary recovery is not a recovery
                        true_keys.add(bkey)
                    else:
                        self._bat_low_since.pop(bkey, None)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("battery check failed", exc_info=True)

        known = {w["key"] for w in self.active}
        now_ts = round(now)
        for key, title, message in fired:
            if key in known:
                continue
            self.active.append(
                {"key": key, "title": title, "message": message, "ts": now_ts}
            )
            self._fired_at[key] = now
            await self._deliver(key, title, message)
        del self.active[:-20]
        # a warning whose cause is gone leaves the active list
        self.active = [
            w for w in self.active
            if w["key"].split(":", 1)[0] not in ("window", "sensor", "battery", "trvdown")
            or w["key"] in true_keys
        ]
        return self.active

    def _cooldown_ok(self, key: str, now: float) -> bool:
        """The same warning re-fires at most once per COOLDOWN_S.

        Without this a flapping condition (sensor on the availability
        edge, battery hovering at the threshold) re-delivers every time
        it dips back under its trigger — notification spam.
        """
        last = self._fired_at.get(key)
        if last is not None and now - last < COOLDOWN_S:
            return False
        return True

    def end_key(self, key: str) -> None:
        """A warning's cause is gone — drop it from the active list."""
        self.active = [w for w in self.active if w["key"] != key]

    def as_list(self) -> list[dict[str, Any]]:
        return list(self.active)
