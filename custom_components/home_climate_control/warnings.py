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
BATTERY_PCT = 20           # battery below this → warn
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
                    fired.append((
                        key,
                        f"Home Climate — {name} sensor offline",
                        f"The temperature sensor for {name} ({ent}) has been "
                        f"unavailable for {down_min} minutes. The room is "
                        "flying blind until it returns.",
                    ))
            else:
                self._since.pop(key, None)
            # 3. dying TRV batteries
            try:
                for b in zone_batteries(self.hass, getattr(z, "entity_id", None)) or []:
                    lvl = b.get("level")
                    if isinstance(lvl, (int, float)) and lvl < BATTERY_PCT:
                        true_keys.add(key)
                        key = f"battery:{b.get('entity') or name}"
                        if key in {w["key"] for w in self.active} or any(
                            k == key for k, _, _ in fired
                        ):
                            continue
                        fired.append((
                            key,
                            "Home Climate — TRV battery low",
                            f"{b.get('name') or name}: battery at {lvl}% — "
                            "replace it before the valve stops reporting.",
                        ))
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
            await self._deliver(key, title, message)
        del self.active[:-20]
        # a warning whose cause is gone leaves the active list
        self.active = [
            w for w in self.active
            if w["key"].split(":", 1)[0] not in ("window", "sensor", "battery")
            or w["key"] in true_keys
        ]
        return self.active

    def end_key(self, key: str) -> None:
        """A warning's cause is gone — drop it from the active list."""
        self.active = [w for w in self.active if w["key"] != key]

    def as_list(self) -> list[dict[str, Any]]:
        return list(self.active)
