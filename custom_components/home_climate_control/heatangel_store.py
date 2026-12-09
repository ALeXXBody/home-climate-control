"""HeatAngel's persistent memory: an append-only JSONL log.

Every decision HeatAngel makes — drives, sweeps, warnings, verdicts,
audit lines — is appended here, timestamped, and survives restarts.
The panel's ring is restored from the tail at startup; the file itself
is the trace: one JSON object per line, greppable, rotatable.
"""
import json
import logging
import os
import shutil
from typing import Any

_LOGGER = logging.getLogger(__name__)

ROTATE_BYTES = 5 * 1024 * 1024   # one generation kept alongside


class HeatAngelPersist:
    """Append-only log + ring restore, on the HA config directory."""

    def __init__(self, hass, *, subdir="home_climate_control",
                 name="heatangel.jsonl"):
        self.hass = hass
        self.path = None
        try:
            cfg = hass.config.config_dir()
            self.path = os.path.join(cfg, subdir, name)
        except (AttributeError, TypeError):
            self.path = None

    # ----------------------------------------------------------------- write
    def append(self, ts: float, room: str, msg: str) -> None:
        if not self.path:
            return
        line = json.dumps({"ts": ts, "room": room, "msg": str(msg)[:300]},
                          ensure_ascii=False)
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            self._rotate_if_big()   # before the write: the active file
            # keeps its newest lines, the older generation moves aside
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            _LOGGER.debug("heatangel append failed", exc_info=True)

    def _rotate_if_big(self) -> None:
        try:
            if os.path.getsize(self.path) >= ROTATE_BYTES:
                shutil.move(self.path, self.path + ".1")
        except OSError:
            pass

    # ------------------------------------------------------------------ read
    def tail(self, count: int = 200) -> list[dict[str, Any]]:
        """The last `count` entries, oldest first."""
        if not self.path or not os.path.exists(self.path):
            return []
        try:
            with open(self.path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                back = min(size, max(count, 50) * 400)  # ~400 B per line
                f.seek(size - back)
                blob = f.read().decode("utf-8", "replace")
            lines = blob.splitlines()[-(count + 1):]
            out = []
            for ln in lines:
                try:
                    e = json.loads(ln)
                    if isinstance(e, dict) and "ts" in e:
                        out.append(e)
                except json.JSONDecodeError:
                    continue   # a rotated-file boundary line
            return out[-count:]
        except OSError:
            _LOGGER.debug("heatangel tail read failed", exc_info=True)
            return []
