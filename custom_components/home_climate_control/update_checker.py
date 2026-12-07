"""Automatic firmware-update discovery for Home Climate Control.

Periodically queries the GitHub releases of ALeXXBody/home-climate-system,
compares the latest tag against the versions reported by discovered HCS
devices (from their retained discovery JSON), and exposes:
  - availability + changelog (release notes) to the panel
  - a one-time persistent_notification in HA per new version
  - the list of outdated device node_ids for the "Update all" button
"""

from __future__ import annotations

import logging
import time
from datetime import timedelta

from homeassistant.core import HomeAssistant, callback
import aiohttp

from homeassistant.helpers import aiohttp_client
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

RELEASES_API = (
    "https://api.github.com/repos/ALeXXBody/home-climate-system/releases/latest"
)
CHECK_INTERVAL = timedelta(hours=6)
_STORE_VERSION = 1


def version_tuple(v):
    """(2,0,0b5) style versions: the beta suffix must count. Each dot
    chunk becomes (num, final, beta) — final releases sort above betas
    of the same number, and beta N+1 sorts above beta N:
      2.0.0b4 < 2.0.0b5 < 2.0.0 < 2.0.1
    The old parser dropped the suffix entirely, so b5 == b4 and the
    checker never saw a beta update."""
    parts = []
    for chunk in (v or "").strip().lstrip("vV").split("."):
        digits = ""
        i = 0
        for ch in chunk:
            if ch.isdigit():
                digits += ch
                i += 1
            else:
                break
        if not digits:
            break
        num = int(digits)
        tail = chunk[i:]
        if tail and tail[0].isalpha():
            bn = ""
            for ch in tail[1:]:
                if ch.isdigit():
                    bn += ch
                else:
                    break
            parts.append((num, 0, int(bn) if bn else 0))
        else:
            parts.append((num, 1, 0))
    return tuple(parts)


def is_newer(candidate: str | None, current: str | None) -> bool:
    return version_tuple(candidate) > version_tuple(current)


class UpdateChecker:
    MIN_CHECK_INTERVAL_S = 600  # never hammer the API more often than this
    # After an Install/flash, suppress "update available" noise while boards reboot.
    POST_INSTALL_COOLDOWN_S = 180

    EMPTY_DEVICE_RETRY_S = 120  # re-check shortly when discovery lags

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._devices_seen_once = False
        self._empty_retry_unsub = None
        self.info: dict = {"available": False}
        self._store = Store(hass, _STORE_VERSION, f"{DOMAIN}/update_checker")
        self._notified_tag: str | None = None
        self._token: str | None = None
        self._last_fetch: float = 0.0
        self._install_quiet_until: float = 0.0
        self._unsub = None
        self._unsub_delay = None

    async def async_start(self) -> None:
        data = await self._store.async_load() or {}
        self._notified_tag = data.get("notified_tag")
        self._token = data.get("token")
        # Delayed startup check: retained MQTT discovery needs a moment to
        # populate device versions — an immediate check always saw zero
        # devices and reported "up to date" until the next 6h tick.
        async def _delayed_first(now=None):
            await self.async_check()

        self._unsub_delay = async_call_later(self.hass, 15, _delayed_first)
        self._unsub = async_track_time_interval(
            self.hass, self._on_interval, CHECK_INTERVAL
        )

    async def async_set_token(self, token: str | None) -> None:
        """Optional personal access token — raises the API rate limit."""
        self._token = token or None
        await self._store.async_save(
            {"notified_tag": self._notified_tag, "token": self._token}
        )

    def mark_install_started(self) -> None:
        """Call when OTA starts — stops notification/state thrash during reboot."""
        self._install_quiet_until = time.monotonic() + self.POST_INSTALL_COOLDOWN_S
        # Keep the tag so we do not recreate the same notification mid-flash.
        self.info = {
            **self.info,
            "available": False,
            "outdated_devices": [],
            "installing": True,
        }

    def _in_install_cooldown(self) -> bool:
        return time.monotonic() < self._install_quiet_until

    async def async_stop(self) -> None:
        if self._unsub_delay:
            self._unsub_delay()
            self._unsub_delay = None
        if self._unsub:
            self._unsub()
            self._unsub = None
        if self._empty_retry_unsub:
            self._empty_retry_unsub()
            self._empty_retry_unsub = None

    @callback
    async def _on_interval(self, _now) -> None:
        await self.async_check()

    def _outdated_devices(self, latest: str) -> list[dict]:
        from .firmware_manager import get_firmware_manager

        mgr = get_firmware_manager(self.hass)
        out = []
        if not mgr:
            return out
        for node_id, dev in getattr(mgr, "devices", {}).items():
            ver = getattr(dev, "version", None)
            if ver and is_newer(latest, ver):
                out.append(
                    {
                        "node_id": node_id,
                        "version": ver,
                        "board": getattr(dev, "board", ""),
                    }
                )
        return out

    async def async_check(self, force: bool = False) -> dict:
        now = time.monotonic()
        if not force and now - self._last_fetch < self.MIN_CHECK_INTERVAL_S:
            # Still refresh the local outdated list cheaply (no GitHub hit),
            # unless an install is in flight — that path owns the flags.
            if not self._in_install_cooldown():
                latest = self.info.get("latest_version")
                if latest:
                    outdated = self._outdated_devices(latest)
                    self.info = {
                        **self.info,
                        "available": bool(outdated),
                        "outdated_devices": outdated,
                        "installing": False,
                    }
            return self.info

        if self._in_install_cooldown() and not force:
            return self.info

        session = aiohttp_client.async_get_clientsession(self.hass)
        headers = {"Accept": "application/vnd.github+json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        try:
            resp = await session.get(
                RELEASES_API,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=10),
            )
            if resp.status == 403:
                raise RateLimit("GitHub rate limit reached — it will clear "
                                "automatically; optionally add a personal "
                                "access token in the panel")
            if resp.status != 200:
                raise ConnectionError(f"GitHub returned {resp.status}")
            data = await resp.json()
        except RateLimit as err:
            _LOGGER.debug("update check rate-limited")
            self.info = {**self.info, "available": False,
                         "error": str(err), "rate_limited": True}
            return self.info
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Update check failed: %s", err)
            self.info = {**self.info, "available": False, "error": str(err)}
            return self.info
        finally:
            self._last_fetch = time.monotonic()

        tag = data.get("tag_name") or ""
        body = (data.get("body") or "").strip()
        latest = tag.lstrip("vV")

        outdated = self._outdated_devices(latest)
        # Fleet knowledge: MQTT discovery populates the device list AFTER
        # a HA restart, and a check 15 s in always raced it — the empty
        # answer then froze "up to date" for the whole 6 h cadence. When
        # the release is seen but no devices are known yet, retry shortly;
        # once ANY device is known, the normal cadence applies.
        from .firmware_manager import get_firmware_manager
        _mgr = get_firmware_manager(self.hass)
        any_devices = bool(getattr(_mgr, "devices", {}) or {})
        if not any_devices:
            if not self._empty_retry_unsub:
                async def _retry_empty(now=None):
                    self._empty_retry_unsub = None
                    await self.async_check()
                self._empty_retry_unsub = async_call_later(
                    self.hass, self.EMPTY_DEVICE_RETRY_S, _retry_empty)
        else:
            self._devices_seen_once = True
            if self._empty_retry_unsub:
                self._empty_retry_unsub()
                self._empty_retry_unsub = None
        if self._in_install_cooldown() and not force:
            # Boards still report the pre-flash version during reboot — do not
            # flip available/back and spam HA notifications/toasts.
            any_outdated = False
            outdated = []
        else:
            any_outdated = bool(outdated)

        self.info = {
            "available": any_outdated,
            "latest_tag": tag,
            "latest_version": latest,
            "title": data.get("name") or tag,
            "changelog": body[:4000],
            "url": data.get("html_url"),
            "published_at": data.get("published_at"),
            "outdated_devices": outdated,
            "installing": self._in_install_cooldown(),
            "checked_at": None,
        }

        # One-time HA notification per new release tag (never recreate mid-flash).
        if any_outdated and tag and tag != self._notified_tag:
            from homeassistant.components import persistent_notification

            persistent_notification.async_create(
                self.hass,
                f"Firmware {tag} is available for "
                f"{len(outdated)} device(s): "
                + ", ".join(d["node_id"] for d in outdated)
                + ". Open the Home Climate panel → System to update.",
                title="Home Climate Control — firmware update",
                notification_id=f"{DOMAIN}_fw_{tag}",
            )
            self._notified_tag = tag
            await self._store.async_save(
                {"notified_tag": tag, "token": self._token}
            )

        # Dismiss only when every known device is genuinely on the latest tag.
        if not any_outdated and self._notified_tag and not self._in_install_cooldown():
            from homeassistant.components import persistent_notification

            persistent_notification.async_dismiss(
                self.hass, f"{DOMAIN}_fw_{self._notified_tag}"
            )
            self._notified_tag = None
            await self._store.async_save(
                {"notified_tag": None, "token": self._token}
            )

        _LOGGER.info("Firmware check: latest=%s outdated=%d", tag, len(outdated))
        return self.info


class RateLimit(ConnectionError):
    """Raised when GitHub answers 403."""


_ACTIVE: UpdateChecker | None = None


async def async_setup_update_checker(hass: HomeAssistant) -> None:
    global _ACTIVE
    if _ACTIVE is None:
        _ACTIVE = UpdateChecker(hass)
        await _ACTIVE.async_start()


def get_update_checker(hass: HomeAssistant) -> UpdateChecker | None:
    return _ACTIVE
