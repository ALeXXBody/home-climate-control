"""Discover HCS devices via MQTT and trigger OTA from the Firmware tab."""

from __future__ import annotations

import json
import asyncio
import ipaddress
import logging
import math
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from homeassistant.components import mqtt
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import (
    async_get_clientsession,
)

from .const import BACKEND_HCS, CONF_BACKEND, CONF_NODE_ID, DOMAIN

_LOGGER = logging.getLogger(__name__)

DISCOVERY_PREFIX = "hcs/discovery/"
DISCOVERY_PING = "hcs/discovery/ping"
AVAILABILITY_TOPIC = "hcs/+/online"  # devices publish retained LWT here

RELEASES_API = (
    "https://api.github.com/repos/ALeXXBody/home-climate-system/releases"
)
CATALOG_TTL_S = 3600  # refresh published releases at most hourly
_FIRMWARE_ASSET_RE = None  # compiled lazily to keep import light

# Bundled offline fallback: last release whose assets were baked in here.
_RELEASE = "https://github.com/ALeXXBody/home-climate-system/releases/download/v1.0.2"
DEFAULT_CATALOG: list[dict[str, str]] = [
    {
        "id": "hcs-1.0.2-d1_mini",
        "version": "1.0.2",
        "board": "d1_mini",
        "description": "ESP8266 · Wi-Fi 4 · 4 MB flash · the classic budget board",
        "image": "/home_climate_control_static/boards/photos/d1_mini.png",
        "model": "D1 mini (ESP8266)",
        "title": "HCS 1.0.2 — ESP8266 D1 mini",
        "url": f"{_RELEASE}/firmware-d1_mini.bin",
        "notes": "OpenTherm master; weather comp; portal + OTA",
    },
    {
        "id": "hcs-1.0.2-lolin_s2_mini",
        "version": "1.0.2",
        "board": "lolin_s2_mini",
        "description": "ESP32-S2 · single core · USB-OTG · 4 MB flash",
        "image": "/home_climate_control_static/boards/photos/lolin_s2_mini.png",
        "model": "LOLIN S2 mini",
        "title": "HCS 1.0.2 — LOLIN S2 mini",
        "url": f"{_RELEASE}/firmware-lolin_s2_mini.bin",
        "notes": "OpenTherm master (stacked); weather comp; portal + OTA",
    },
    {
        "id": "hcs-1.0.2-lolin_c3_mini",
        "version": "1.0.2",
        "board": "lolin_c3_mini",
        "description": "ESP32-C3 · RISC-V · USB-C · direct DIYLess shield fitment",
        "image": "/home_climate_control_static/boards/photos/lolin_c3_mini.png",
        "model": "LOLIN C3 mini v2.1",
        "title": "HCS 1.0.2 — LOLIN C3 mini v2.1",
        "url": f"{_RELEASE}/firmware-lolin_c3_mini.bin",
        "notes": "Direct shield fitment (OT GPIO7/6); weather comp; portal + OTA",
    },
    {
        "id": "hcs-1.0.2-esp32_d1_mini",
        "version": "1.0.2",
        "board": "esp32_d1_mini",
        "model": "ESP32 D1 mini",
        "description": "ESP32 dual-core · Bluetooth + Wi-Fi · D1-mini footprint",
        "image": "/home_climate_control_static/boards/esp32_d1_mini.svg",
        "title": "HCS 1.0.2 — ESP32 D1 mini",
        "url": f"{_RELEASE}/firmware-esp32_d1_mini.bin",
        "notes": "OpenTherm master; weather comp; portal + OTA",
    },
    {
        "id": "hcs-1.0.2-esp32s3_zero",
        "version": "1.0.2",
        "board": "esp32s3_zero",
        "description": "ESP32-S3 · dual-core LX7 · vector instructions · tiny footprint",
        "image": "/home_climate_control_static/boards/photos/esp32s3_zero.png",
        "model": "ESP32-S3-Zero",
        "title": "HCS 1.0.2 — ESP32-S3-Zero",
        "url": f"{_RELEASE}/firmware-esp32s3_zero.bin",
        "notes": "Extra target (jumper wires); weather comp; portal + OTA",
    },
    {
        "id": "hcs-1.0.2-gw-lolin_s2_mini",
        "version": "1.0.2",
        "board": "lolin_s2_mini_gw",
        "description": "",
        "image": "/home_climate_control_static/boards/photos/lolin_s2_mini.png",
        "title": "HCS 1.0.2 GW — LOLIN S2 mini (gateway)",
        "url": f"{_RELEASE}/firmware-lolin_s2_mini_gw.bin",
        "notes": "Gateway build (HCS_GW_ENABLE): OT 4/5 + tstat tap 16/17",
    },
    {
        "id": "hcs-1.0.2-gw-esp32_d1_mini",
        "version": "1.0.2",
        "board": "esp32_d1_mini_gw",
        "description": "",
        "image": "/home_climate_control_static/boards/esp32_d1_mini_gw.svg",
        "title": "HCS 1.0.2 GW — ESP32 D1 mini (gateway)",
        "url": f"{_RELEASE}/firmware-esp32_d1_mini_gw.bin",
        "notes": "Gateway build (HCS_GW_ENABLE): OT 21/22 + tstat tap 26/27",
    },
    {
        "id": "hcs-1.0.2-gw-lolin_c3_mini",
        "version": "1.0.2",
        "board": "lolin_c3_mini_gw",
        "description": "",
        "image": "/home_climate_control_static/boards/photos/lolin_c3_mini.png",
        "title": "HCS 1.0.2 GW — LOLIN C3 mini v2.1 (gateway)",
        "url": f"{_RELEASE}/firmware-lolin_c3_mini_gw.bin",
        "notes": "Gateway build (HCS_GW_ENABLE): OT 7/6 + tstat tap 4/5",
    },
]


def _firmware_asset_re():
    global _FIRMWARE_ASSET_RE
    if _FIRMWARE_ASSET_RE is None:
        _FIRMWARE_ASSET_RE = re.compile(r"^firmware-([A-Za-z0-9_]+)\.bin$")
    return _FIRMWARE_ASSET_RE


def catalog_from_releases(
    releases: list[dict], base: list[dict[str, str]]
) -> list[dict[str, str]]:
    """Build a firmware catalog from GitHub /releases JSON.

    Newest release first; every ``firmware-<board>.bin`` asset becomes an
    entry whose version comes from the release tag. Metadata (model,
    description, image) is inherited from the bundled ``base`` entries by
    board; unknown boards get sensible defaults. Base entries whose
    (board, version) pair is already covered are not duplicated, so the
    bundled list remains an offline fallback only.
    """
    meta_by_board: dict[str, dict] = {}
    for b in base or []:
        meta_by_board.setdefault(b.get("board", ""), b)

    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    asset_re = _firmware_asset_re()
    for rel in releases or []:
        if not isinstance(rel, dict) or rel.get("draft") or rel.get("prerelease"):
            continue
        tag = str(rel.get("tag_name") or "").strip()
        ver = tag.lstrip("vV")
        if not ver:
            continue
        published = str(rel.get("published_at") or "")
        for asset in rel.get("assets") or []:
            name = str(asset.get("name") or "")
            m = asset_re.match(name)
            if not m:
                continue
            board = m.group(1)
            if (board, ver) in seen:
                continue
            seen.add((board, ver))
            meta = meta_by_board.get(board, {})
            model = meta.get("model") or board.replace("_", " ")
            gw = board.endswith("_gw")
            plain = board[:-3] if gw else board
            pretty_model = meta.get("model") or (
                plain.replace("_", " ") + (" (gateway)" if gw else "")
            )
            out.append(
                {
                    "id": f"hcs-{ver}-{board}",
                    "version": ver,
                    "board": board,
                    "description": meta.get("description", ""),
                    # Boards without bundled metadata fall back to the vector
                    # art — every shipped board has an SVG, photos do not
                    # (gateway variants would 404 otherwise).
                    "image": meta.get("image", "")
                    or f"/home_climate_control_static/boards/{board}.svg",
                    "model": model,
                    "title": f"HCS {ver} — {pretty_model}",
                    "sha256": str(asset.get("digest") or ""),
                    "size": str(asset.get("size") or ""),
                    "url": asset.get("browser_download_url")
                    or asset.get("url", ""),
                    "notes": meta.get("notes", "")
                    or (f"Published {published[:10]}" if published else ""),
                }
            )
    # offline fallback: bundled entries not covered by any fetched release
    merged = list(out)
    for b in base or []:
        key = (b.get("board"), b.get("version"))
        if key not in seen:
            merged.append(b)
            seen.add(key)
    return merged


def catalog_item(catalog: list[dict[str, str]], catalog_id: str) -> dict | None:
    for item in catalog:
        if item.get("id") == catalog_id:
            return item
    return None


# Board-derived ids look like "hcs-aabbcc112233"; anything outside this
# charset could smuggle MQTT topic separators/wildcards into
# "hcs/<node_id>/set/..." publishes.
_NODE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def valid_node_id(node_id: Any) -> bool:
    """True when node_id is safe to embed in MQTT topics."""
    return isinstance(node_id, str) and bool(_NODE_ID_RE.match(node_id))


def _safe_device_host(value: Any) -> bool:
    """True when a discovery-supplied host (bare IP or URL) is a private,
    non-loopback, non-link-local address. Untrusted MQTT discovery must
    never steer server-side HTTP at loopback/link-local/external hosts.

    HONEST SCOPE (F8, 2026-12-21 audit): the guard does NOT pin an
    allowlist of known boards — ANY private-range IP passes, so an
    attacker with MQTT access can still aim server-side HTTP at other
    LAN hosts. That is accepted because MQTT access is already
    privileged (the broker holds the fleet's commands); if the broker is
    ever exposed, tighten this to an allowlist."""
    if not isinstance(value, str):
        return False
    host = value.strip()
    if not host:
        return False
    if "://" in host:
        try:
            host = urlparse(host).hostname or ""
        except ValueError:
            return False
    try:
        a = ipaddress.ip_address(host)
    except ValueError:
        return False
    return a.is_private and not a.is_loopback and not a.is_link_local


@dataclass
class HcsDevice:
    node_id: str
    name: str = ""
    board: str = ""
    version: str = ""
    ip: str = ""
    ota_http: str = ""
    api_status: str = ""
    online: bool = True
    seen_lwt_offline: bool = False
    last_seen: str = ""
    last_error: str = ""
    # Live OTA progress (published by the board to hcs/<node>/ota) and
    # attempt bookkeeping maintained by the manager's watchdog.
    # Mirrored board settings (masked snapshot from hcs/<node>/cfg).
    # Secrets never appear here: passwords come only as *_set booleans.
    cfg: dict[str, Any] = field(default_factory=dict)
    # Live control-state mirror from hcs/<node>/ctl (retained JSON).
    ctl: dict[str, Any] = field(default_factory=dict)
    cfg_ts: str = ""
    ota_state: str = ""  # starting|downloading|rebooting|done|failed
    ota_progress: int | None = None  # 0..100 when known
    ota_error: str = ""
    ota_target_version: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class FirmwareManager:
    """Tracks HCS devices from MQTT discovery messages."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._check_task = None
        self.hass = hass
        self.devices: dict[str, HcsDevice] = {}
        # Per-INSTANCE board passwords: the old class-level dict was shared
        # across every manager ever constructed (tests, reloads) — the
        # cross-instance leak the comment below claimed fixed (M7).
        self._board_admin_pw: dict[str, str] = {}
        self._grace_until = 0.0  # monotonic; retained-replay window after start
        self._wiped: set[str] = set()
        self._flowed_nodes: set[str] = set()
        # Boards the user explicitly removed: ignored until the next manual
        # scan or HA restart, so live announcements cannot resurrect them.
        self._suppressed: set[str] = set()
        self._unsub = None
        self.catalog: list[dict[str, str]] = list(DEFAULT_CATALOG)
        self._catalog_at: float = 0.0
        self.catalog_error: str | None = None   # M2: visible fetch failures
        # node -> {"started_at","msg_at","went_offline","notified","gen"} for
        # the running OTA attempt (kept out of HcsDevice so to_dict stays
        # clean). "gen" tags the attempt: an older verifier must never write
        # state over a newer one (the 2026-12-21 false-success race).
        self._ota_rt: dict[str, dict[str, Any]] = {}
        self._ota_gen = 0
        # What the last manifest write advertised (board -> version row) —
        # surfaced by mirror_state() so the fleet self-flash channel (H1,
        # owner-approved) is observable in the panel.
        self._manifest_boards: dict[str, dict] = {}
        # M12: retained cfg/ctl snapshots that arrived before discovery
        # created the device (node -> {"cfg": {...}, "ctl": {...}}).
        self._early_mirror: dict[str, dict[str, dict]] = {}
        # node -> the live HTTP-verifier task; a new flash cancels the
        # previous one (two pollers writing the same card is the race).
        self._verify_tasks: dict[str, Any] = {}
        self._watchdog_task: Any = None
        self._unsub_ota = None
        # Entities (the firmware update entity) that re-read device versions
        # when discovery changes them — without this the entity stays frozen
        # at "unknown" from before the first device announcement.
        self._update_listeners: list = []

    def add_update_listener(self, cb) -> None:
        if cb not in self._update_listeners:
            self._update_listeners.append(cb)

    def remove_update_listener(self, cb) -> None:
        try:
            self._update_listeners.remove(cb)
        except ValueError:
            pass

    def _notify_update_listeners(self) -> None:
        for cb in list(self._update_listeners):
            try:
                cb()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("best-effort step failed", exc_info=True)
                pass

    def _in_grace(self) -> bool:
        return time.monotonic() < self._grace_until

    def _wipe_retained(self, topic: str, *, force: bool = False) -> None:
        """Clear a stale retained blob so it can never impersonate liveness."""
        if topic in self._wiped and not force:
            return
        self._wiped.add(topic)

        async def _do() -> None:
            await mqtt.async_publish(self.hass, topic, "", qos=0, retain=True)
            # Success is logged AFTER the publish: the old code logged the
            # wipe first and ran the publish fire-and-forget — a broker
            # hiccup left the stale blob alive while the log claimed it
            # was gone (M1, 2026-12-21 audit).
            _LOGGER.info("Wiped stale retained payload on %s", topic)

        self.hass.async_create_task(_do())

    async def _post_grace_ping(self) -> None:
        import asyncio
        await asyncio.sleep(5)
        self._grace_until = 0.0
        await mqtt.async_publish(self.hass, DISCOVERY_PING, "1", 0, False)
        self._prune_stale()
        _LOGGER.info("Firmware manager grace window closed")

    async def _async_load_board_admin_pw(self) -> None:
        from homeassistant.helpers.storage import Store

        store = Store(self.hass, 6, "hcc_board_admin_pw")
        try:
            data = await store.async_load() or {}
        except Exception:  # noqa: BLE001
            data = {}
        if isinstance(data, dict):
            self._board_admin_pw.update(
                {str(k): str(v) for k, v in data.items() if v}
            )
        self._board_admin_store = store
        self._board_admin_store_ready = True

    async def _async_save_board_admin_pw(self) -> None:
        from homeassistant.helpers.storage import Store

        store = getattr(self, "_board_admin_store", None)
        if store is None:
            store = Store(self.hass, 6, "hcc_board_admin_pw")
            self._board_admin_store = store
        if not self._board_admin_store_ready:
            # A dropped password resurfaces only as a later "board requires
            # auth" flash error — name the real cause here (M7).
            _LOGGER.warning(
                "board admin password could not be saved (the password "
                "store is not loaded yet) — it will be lost on restart")
            return
        try:
            await store.async_save(dict(self._board_admin_pw))
        except Exception:  # noqa: BLE001
            _LOGGER.warning("board admin password store save failed",
                            exc_info=True)

    def _demo_mode(self) -> bool:
        return any(
            e.domain == "home_climate_control" and e.data.get("backend") == "demo"
            for e in self.hass.config_entries.async_entries()
        )

    def _refresh_demo_device(self, force: bool = False) -> None:
        if not self._demo_mode():
            return
        from .const import INTEGRATION_VERSION

        dev = self.devices.get("demo") or HcsDevice(node_id="demo")
        dev.name = "Demo board"
        dev.board = "demo"
        dev.version = INTEGRATION_VERSION
        dev.ip = ""
        dev.ota_http = ""
        dev.api_status = ""
        dev.online = True
        dev.seen_lwt_offline = False
        dev.last_seen = datetime.now(timezone.utc).isoformat()
        if force or not dev.ctl:
            dev.ctl = {
                "ch_enable": True,
                "dhw_enable": True,
                "dhw_setpoint": 48,
                "flow_setpoint": 46,
                "max_modulation": 80,
                "wc_enable": False,
            }
        self.devices["demo"] = dev
        self._notify_update_listeners()

    async def async_start(self) -> None:
        await self._async_load_board_admin_pw()

        if self._unsub is not None:
            return
        # Retained replays poison BOTH discovery and availability topics —
        # a board that died weeks ago still has retained "online" at the
        # broker. Ignore everything for a short window after start while we
        # wipe those blobs; live boards re-announce right after the ping.
        self._grace_until = time.monotonic() + 5.0
        self._wiped.clear()
        # MQTT may still be initialising on a cold HA boot (the integration
        # loads after this one) — wait for the client instead of crashing
        # the whole entry setup on a KeyError. Older HA cores lack the
        # wait helper; there the subscriber already ran after MQTT loaded.
        _wait_mqtt = getattr(mqtt, "async_wait_for_mqtt_client", None)
        if _wait_mqtt is not None:
            try:
                ready = await _wait_mqtt(self.hass)
            except TypeError:  # older signature variants
                ready = self.hass.data.get(mqtt.DATA_MQTT) is not None
            if not ready:
                _LOGGER.warning(
                    "MQTT not available — firmware manager retrying on next reload"
                )
                return
        # Nothing is trusted as online until it announces fresh — retained
        # discovery payloads can be hours old (board powered off long ago).
        for dev in self.devices.values():
            dev.online = False
        self._unsub = await mqtt.async_subscribe(
            self.hass, f"{DISCOVERY_PREFIX}+", self._on_discovery, 0
        )
        self._unsub_avail = await mqtt.async_subscribe(
            self.hass, AVAILABILITY_TOPIC, self._on_availability, 0
        )
        self._unsub_ota = await mqtt.async_subscribe(
            self.hass, "hcs/+/ota", self._on_ota, 0
        )
        self._unsub_cfg = await mqtt.async_subscribe(
            self.hass, "hcs/+/cfg", self._on_cfg, 0
        )
        self._unsub_ctl = await mqtt.async_subscribe(
            self.hass, "hcs/+/ctl", self._on_ctl, 0
        )
        # Demo installs have no real board: register a virtual one so the
        # System page's cockpit, controls and gauges render with live demo
        # data. _prune_stale keeps it alive for as long as demo mode lasts.
        self._refresh_demo_device(force=True)
        if self._watchdog_task is None:
            import asyncio
            self._watchdog_task = asyncio.ensure_future(self._ota_watchdog())
        # Ask devices to announce themselves (answers during grace are wiped
        # + ignored; the post-grace ping re-triggers them within seconds)
        await mqtt.async_publish(self.hass, DISCOVERY_PING, "1", 0, False)
        self._post_grace_task = self.hass.async_create_task(
            self._post_grace_ping())
        self.hass.async_create_task(self.async_refresh_catalog(force=True))
        _LOGGER.info("Firmware manager listening on %s+", DISCOVERY_PREFIX)

    async def async_refresh_catalog(self, force: bool = False) -> None:
        """Pull the published-release catalog from GitHub (TTL-gated).

        Never raises: on failure the last known catalog (bundled fallback)
        stays active so the Firmware tab keeps working offline.
        """
        import asyncio
        now = time.monotonic()
        if not force and now - self._catalog_at < CATALOG_TTL_S:
            return
        try:
            session = async_get_clientsession(self._hass)
            async with asyncio.timeout(20):
                resp = await session.get(
                    RELEASES_API,
                    headers={"Accept": "application/vnd.github+json"},
                )
                resp.raise_for_status()
                releases = await resp.json()
            entries = catalog_from_releases(releases, DEFAULT_CATALOG)
            if entries:
                self.catalog = entries
                self._catalog_at = now
                self.catalog_error = None   # M2: the failure surface clears
                await self._async_write_latest_manifest(entries)
                versions = sorted({e["version"] for e in entries}, reverse=True)
                _LOGGER.info(
                    "Firmware catalog refreshed from releases (%s)", versions[0]
                )
        except Exception:  # noqa: BLE001
            self._catalog_at = now  # back off even on failure
            # M2 (2026-12-21 audit): the failure was debug-only — the tab
            # silently served a stale catalog with no signal anywhere.
            # The error now rides mirror_state() → get_status.
            self.catalog_error = (
                f"catalog fetch failed at {datetime.now(timezone.utc)
                .strftime('%H:%M')} — serving the last known catalog")
            _LOGGER.warning("Firmware catalog fetch failed", exc_info=True)

    def refresh_catalog_soon(self) -> None:
        """M2: a POLL path must never stall 20 s inline on an expired TTL —
        kick the refresh to the background; the next poll sees the result.
        Explicit user actions (Check for updates) keep awaiting force=True.
        """
        if time.monotonic() - self._catalog_at < CATALOG_TTL_S:
            return  # fresh — nothing to do
        self._hass.async_create_task(self.async_refresh_catalog())

    @callback
    def _on_availability(self, msg) -> None:
        """LWT: instant offline on power-loss, online on (re)connect."""
        try:
            node = msg.topic.split("/")[1]
        except IndexError:
            return
        if node in self._suppressed:
            return
        raw = msg.payload or b""
        state = raw.decode("utf-8", errors="replace").strip() if isinstance(raw, bytes) else str(raw).strip()
        if self._in_grace():
            # Retained replay — wipe and ignore; live boards answer the
            # post-grace ping within seconds.
            self._wipe_retained(msg.topic)
            return
        dev = self.devices.get(node)
        if dev is None:
            if state == "online":
                dev = HcsDevice(node_id=node, last_seen=datetime.now(timezone.utc).isoformat())
                self.devices[node] = dev
            else:
                return
        went_online = state == "online" and not dev.online
        dev.online = state == "online"
        dev.seen_lwt_offline = state != "online"
        if dev.online:
            dev.last_seen = datetime.now(timezone.utc).isoformat()
        if not dev.online and node in self._ota_rt:
            rt = self._ota_rt[node]
            rt["went_offline"] = True
            if dev.ota_state in {"starting", "downloading"}:
                dev.ota_state = "rebooting"
        elif went_online:
            self._ota_resolve_reboot(node)

    async def async_stop(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None
        if getattr(self, "_unsub_avail", None):
            self._unsub_avail()
            self._unsub_avail = None
        if getattr(self, "_unsub_ota", None):
            self._unsub_ota()
            self._unsub_ota = None
        if getattr(self, "_unsub_cfg", None):
            self._unsub_cfg()
            self._unsub_cfg = None
        if getattr(self, "_unsub_ctl", None):
            self._unsub_ctl()
            self._unsub_ctl = None
        if self._watchdog_task is not None:
            self._watchdog_task.cancel()
            self._watchdog_task = None
        # M11 (2026-12-21 audit): everything else the manager spawned kept
        # running after stop — a post-stop verifier could still publish
        # device state, the post-grace ping could still publish discovery
        # to a manager that no longer exists.
        if self._check_task is not None and not self._check_task.done():
            self._check_task.cancel()
        self._check_task = None
        for task in list(self._verify_tasks.values()):
            if not task.done():
                task.cancel()
        self._verify_tasks.clear()
        post_grace = getattr(self, "_post_grace_task", None)
        if post_grace is not None and not post_grace.done():
            post_grace.cancel()
        self._post_grace_task = None
        for dev in self.devices.values():
            if dev.ota_state in {"starting", "downloading", "rebooting"}:
                dev.ota_state = "failed"
                dev.ota_error = "integration reloaded during the update"

    CONTROL_KEYS = {
        # key -> payload formatter
        "ch_enable": lambda v: "true" if v else "false",
        "dhw_enable": lambda v: "true" if v else "false",
        "weather_comp": lambda v: "true" if v else "false",
        "max_modulation": lambda v: str(int(v)),
        "flow_setpoint": lambda v: str(round(float(v), 1)),
        "dhw_setpoint": lambda v: (
            "auto" if isinstance(v, str) and v.lower() in {"auto", "off"}
            else str(round(float(v), 1))
        ),
    }

    @callback
    def _on_ctl(self, msg) -> None:
        """Board control-state mirror (retained JSON)."""
        try:
            node = msg.topic.split("/")[1]
        except IndexError:
            return
        dev = self.devices.get(node)
        if dev is None:
            self._buffer_early_mirror("ctl", node, msg)
            return
        try:
            payload = msg.payload
            if isinstance(payload, bytes):
                payload = payload.decode("utf-8", errors="replace")
            data = json.loads(payload)
        except (ValueError, TypeError):
            # F9: a board emitting corrupt JSON must be visible — the
            # silent drop made a misbehaving board undiagnosable.
            _LOGGER.warning("malformed MQTT payload on %s — dropped",
                            getattr(msg, "topic", "?"))
            return
        if isinstance(data, dict):
            dev.ctl = data

    async def async_send_control(
        self, node_id: str, key: str, value: Any
    ) -> dict[str, Any]:
        """Replicate a board Control-page action over MQTT."""
        if not valid_node_id(node_id):
            return {"ok": False, "error": "invalid node id"}
        dev = self.devices.get(node_id)
        if key in ("wc_ref", "wc_design", "wc_fmax", "wc_fmin",
                   "weather_comp_cfg"):
            # A routed error, not "unsupported": these keys belong to
            # async_apply_wc_curve. The old check sat AFTER the
            # CONTROL_KEYS lookup and was unreachable (M6, 2026-12-21
            # audit) — a caller got the misleading unsupported-key text.
            return {"ok": False, "error": "use async_apply_wc_curve"}
        fmt = self.CONTROL_KEYS.get(key)
        if not fmt or not dev:
            return {"ok": False, "error": f"unsupported key: {key}"}
        if not dev.online:
            # A non-retained publish to a sleeping board is lost forever,
            # yet the old code echoed the value into the local mirror —
            # the panel then showed state the board never received
            # (2026-12-21 audit, C4: the cached-value-vs-live-state class).
            return {"ok": False, "error": "board is offline — command not sent"}
        try:
            payload = fmt(value)
        except (TypeError, ValueError):
            return {"ok": False, "error": "bad value"}

        await mqtt.async_publish(
            self.hass, f"hcs/{node_id}/set/{key}", payload, 0, False
        )
        _LOGGER.info("Control MQTT %s set/%s = %s", node_id, key, payload)
        # optimistic echo; authoritative state arrives via retained ctl
        dev.ctl = {**dev.ctl, **{key: value}}
        return {"ok": True, "node_id": node_id}

    async def async_apply_wc_curve(
        self, node_id: str, curve: dict[str, Any]
    ) -> dict[str, Any]:
        """Push the weather-compensation curve (ref/design/fmax/fmin)."""
        if not valid_node_id(node_id):
            return {"ok": False, "error": "invalid node id"}
        dev = self.devices.get(node_id)
        if not dev:
            return {"ok": False, "error": "unknown device"}
        try:
            vals = [float(curve[k]) for k in ("wc_ref", "wc_design", "wc_fmax", "wc_fmin")]
        except (KeyError, TypeError, ValueError):
            return {"ok": False, "error": "curve needs wc_ref/wc_design/wc_fmax/wc_fmin"}
        # NaN/inf and absurd magnitudes must never reach heating hardware
        if not all(math.isfinite(v) and abs(v) <= 200.0 for v in vals):
            return {"ok": False, "error": "curve values out of range"}
        if not dev.online:
            # Same C4 gate as async_send_control: a lost publish must not
            # echo into the mirror as if the board accepted the curve.
            return {"ok": False, "error": "board is offline — curve not sent"}
        body = ",".join(f"{round(v, 1)}" for v in vals)
        await mqtt.async_publish(
            self.hass, f"hcs/{node_id}/set/weather_comp_cfg", body, 0, False
        )
        _LOGGER.info("WC curve MQTT %s -> %s", node_id, body)
        dev.ctl = {
            **dev.ctl,
            **{
                "wc_ref": curve["wc_ref"],
                "wc_design": curve["wc_design"],
                "wc_fmax": curve["wc_fmax"],
                "wc_fmin": curve["wc_fmin"],
            },
        }
        return {"ok": True, "node_id": node_id}

    SETTINGS_KEYS = (
        "device_name",
        "mqtt_host",
        "mqtt_port",
        "mqtt_user",
        "mqtt_pass",
        "mqtt_prefix",
        "ota_password",
    )

    @callback
    def _on_cfg(self, msg) -> None:
        """Retained masked-settings snapshot published by the board."""
        try:
            node = msg.topic.split("/")[1]
        except IndexError:
            return
        dev = self.devices.get(node)
        if dev is None:
            self._buffer_early_mirror("cfg", node, msg)
            return
        try:
            payload = msg.payload
            if isinstance(payload, bytes):
                payload = payload.decode("utf-8", errors="replace")
            data = json.loads(payload)
        except (ValueError, TypeError):
            # F9: a board emitting corrupt JSON must be visible — the
            # silent drop made a misbehaving board undiagnosable.
            _LOGGER.warning("malformed MQTT payload on %s — dropped",
                            getattr(msg, "topic", "?"))
            return
        if not isinstance(data, dict):
            return
        dev.cfg = data
        dev.cfg_ts = datetime.now(timezone.utc).isoformat()

    async def async_push_settings(
        self, node_id: str, settings: dict[str, Any]
    ) -> dict[str, Any]:
        """Push a partial settings update to a board (MQTT + HTTP fallback).

        Only whitelisted keys are forwarded; secrets are write-only (the
        board echoes *_set flags instead of values).
        """
        if not valid_node_id(node_id):
            return {"ok": False, "error": "invalid node id"}
        dev = self.devices.get(node_id)
        if not dev:
            return {"ok": False, "error": "unknown device"}
        clean = {
            k: v for k, v in (settings or {}).items() if k in self.SETTINGS_KEYS
        }
        if not clean:
            return {"ok": False, "error": "no supported settings provided"}

        # Retain the board admin password for the update path: the direct
        # OTA channel authenticates to the board's own portal with it
        # (HTTP Basic against /api/ota). Stored alongside the hub's other
        # integration secrets; the user typed it once in the panel.
        if clean.get("ota_password"):
            self._board_admin_pw[node_id] = str(clean["ota_password"])
            self.hass.async_create_task(self._async_save_board_admin_pw())

        if not dev.online:
            # The password above is stored regardless (local bookkeeping the
            # user typed once); but the push itself to a sleeping board is
            # lost forever and the old code still echoed the settings into
            # the mirror (C4, 2026-12-21 audit).
            return {"ok": False,
                    "error": "board is offline — settings not sent"}

        topic = f"hcs/{node_id}/set/settings"
        await mqtt.async_publish(
            self.hass, topic, json.dumps(clean), 0, False
        )
        _LOGGER.info("Settings MQTT %s -> %d field(s)", node_id, len(clean))

        # Boards apply settings at boot: they save and reboot themselves.
        http_ok = False
        http_err = ""
        if dev.api_status or dev.ip:
            api = f"http://{dev.ip}/api/settings"
            session = async_get_clientsession(self.hass)
            try:
                async with session.post(api, json=clean, timeout=30) as resp:
                    http_ok = resp.status < 300
                    if not http_ok:
                        http_err = f"HTTP {resp.status}"
            except Exception as err:  # noqa: BLE001
                http_err = str(err)

        # Optimistic local echo (secrets stay masked); authoritative state
        # arrives via the retained cfg snapshot after the board reboots.
        merged = dict(dev.cfg)
        merged.update({k: v for k, v in clean.items() if "pass" not in k})
        merged["mqtt_user_set"] = bool(merged.get("mqtt_user"))
        merged["ota_password_set"] = merged.get("ota_password_set", False) or (
            "ota_password" in clean
        )
        dev.cfg = merged
        if "device_name" in clean and isinstance(clean["device_name"], str):
            dev.name = clean["device_name"]

        return {"ok": True, "mqtt": True, "http": http_ok,
                "http_error": http_err or None, "node_id": node_id}

    OTA_ACK_TIMEOUT_S = 45  # command sent, board never said anything
    OTA_STALL_S = 120  # progress stopped mid-update
    OTA_HARD_TIMEOUT_S = 900  # absolute cap for one attempt

    @callback
    def _on_ota(self, msg) -> None:
        """Board-published progress: hcs/<node>/ota JSON."""
        try:
            node = msg.topic.split("/")[1]
        except IndexError:
            return
        try:
            payload = msg.payload
            if isinstance(payload, bytes):
                payload = payload.decode("utf-8", errors="replace")
            data = json.loads(payload)
        except (ValueError, TypeError):
            # F9: a board emitting corrupt JSON must be visible — the
            # silent drop made a misbehaving board undiagnosable.
            _LOGGER.warning("malformed MQTT payload on %s — dropped",
                            getattr(msg, "topic", "?"))
            return
        dev = self.devices.get(node)
        if dev is None or not isinstance(data, dict):
            return
        state = str(data.get("state") or "")
        if self._in_grace():
            # H2b: a retained ota payload replaying at subscribe time is a
            # STALE attempt (the grace wipes discovery/online for exactly
            # this reason) — it must not start any attempt bookkeeping.
            # A board actively flashing re-publishes progress continuously;
            # missing 5 s of it costs nothing.
            return
        self._ota_gen += 1
        existing = self._ota_rt.get(node)
        rt = self._ota_rt.setdefault(
            node,
            {
                "started_at": time.monotonic(),
                "msg_at": None,
                "went_offline": False,
                "notified": False,
                # A board-initiated attempt gets its OWN generation: any
                # older verifier for a manager-started flash self-retires
                # instead of writing over this one (C1's guard contract).
                "gen": self._ota_gen,
            },
        )
        if existing is None:
            # H2c: nobody started an attempt — this is a board-published
            # state (progress replay or a self-driven flash). Display-only:
            # the watchdog never fails it and never notifies from it.
            rt["board_initiated"] = True
        rt["msg_at"] = time.monotonic()

        if state == "failed":
            reason = str(data.get("error") or "update failed on the board")
            self._ota_fail(node, reason)
            return
        dev.ota_state = (
            # F6: "flashing" is the board's WRITE phase — a progress phase,
            # not a reboot. Mapping it to "rebooting" showed "Flashing
            # finished — board is rebooting…" for the entire 2-minute
            # write. "downloading" keeps the watchdog's active-state set
            # honest and renders the real progress percentage. A board's
            # own "done" still maps to "rebooting" (the write finished;
            # the reboot follows).
            "downloading" if state == "flashing" else
            "rebooting" if state == "done" else state or dev.ota_state
        )
        prog = data.get("progress")
        dev.ota_progress = int(prog) if isinstance(prog, (int, float)) else None
        if state == "done":
            dev.ota_progress = 100

    def _ota_fail(self, node: str, reason: str) -> None:
        """Mark attempt failed once; surface the reason via notification."""
        dev = self.devices.get(node)
        if dev is None:
            return
        rt = self._ota_rt.get(node) or {}
        first_failure = dev.ota_state != "failed"
        dev.ota_state = "failed"
        dev.ota_error = reason
        dev.online = dev.online and not rt.get("went_offline", False)
        if first_failure and not rt.get("notified", False):
            rt["notified"] = True
            self.hass.async_create_task(self._async_notify_failure(dev))
        _LOGGER.warning("OTA to %s failed: %s", node, reason)

    async def _async_notify_failure(self, dev: HcsDevice) -> None:
        title = f"Firmware update failed — {dev.name or dev.node_id}"
        message = (
            f"Board `{dev.node_id}` ({dev.board or 'unknown board'}) did not "
            f"complete its firmware update"
            + (f" to v{dev.ota_target_version}" if dev.ota_target_version else "")
            + f".\n\n**Reason:** {dev.ota_error}\n\nYou can retry from the "
            "Firmware tab. If it keeps failing, check the board's web portal "
            "(Settings → Firmware update over the air) while powered on."
        )
        try:
            await self.hass.services.async_call(
                "persistent_notification",
                "create",
                {"title": title, "message": message, "notification_id": f"hcs_ota_{dev.node_id}"},
                blocking=False,
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("OTA failure notification failed", exc_info=True)

    def _ota_resolve_reboot(self, node: str) -> None:
        """Board came back online after an update attempt: judge outcome.

        LWT ``online`` often arrives *before* the post-reboot discovery
        JSON that carries the new ``version``. Comparing the stale cached
        version here used to false-fail successful flashes. When the MQTT
        version already matches the target we mark done immediately;
        otherwise defer to an HTTP probe (with retries) instead of failing.
        """
        dev = self.devices.get(node)
        rt = self._ota_rt.get(node)
        if dev is None or rt is None:
            return
        if dev.ota_state not in {"starting", "downloading", "rebooting"}:
            return
        from .update_checker import version_tuple as vt

        target = (dev.ota_target_version or "").lstrip("vV")
        current = (dev.version or "").lstrip("vV")

        if not target:
            # No expected version (custom URL) — reboot alone is success.
            dev.ota_state = "done"
            dev.ota_progress = 100
            self._ota_rt.pop(node, None)
            return
        if current and vt(current) >= vt(target):
            dev.ota_state = "done"
            dev.ota_progress = 100
            self._ota_rt.pop(node, None)
            return
        # Stale or missing MQTT version: confirm over HTTP before failing.
        if not rt.get("verify_scheduled"):
            rt["verify_scheduled"] = True
            reason = (
                f"board rebooted but still reports v{current or '?'} "
                f"(expected v{target}) — the image may not have been written"
                if current
                else f"board rebooted; confirming v{target} over HTTP"
            )
            self.hass.async_create_task(
                self._async_verify_before_fail(
                    node, reason, gen=rt.get("gen", 0))
            )

    async def _ota_watchdog(self) -> None:
        """Detect silent OTA failures (old firmware publishes nothing)."""
        import asyncio
        while True:
            await asyncio.sleep(2)
            now = time.monotonic()
            for node in list(self._ota_rt):
                dev = self.devices.get(node)
                rt = self._ota_rt[node]
                if dev is None:
                    continue
                if dev.ota_state not in {"starting", "downloading", "rebooting"}:
                    continue
                age = now - rt.get("started_at", now)
                last_msg = rt.get("msg_at")
                # H2c (2026-12-21 audit): a BOARD-initiated entry (a stale
                # retained ota replay at reconnect) is DISPLAY-ONLY — the
                # watchdog must neither fail it (ghost "Firmware update
                # failed" notifications for an update nobody started) nor
                # pin the node forever. It expires quietly.
                if rt.get("board_initiated"):
                    if age > self.OTA_HARD_TIMEOUT_S:
                        self._ota_rt.pop(node, None)
                        # The card's last board-published state is 15 min
                        # stale — displaying "downloading" forever would be
                        # a UI lie. Clear it; fresh progress re-creates the
                        # entry (and re-stamps board_initiated) if the
                        # board is genuinely still working.
                        dev.ota_state = ""
                        dev.ota_progress = None
                        _LOGGER.info(
                            "stale board-published OTA state for %s expired "
                            "quietly (display-only, never failed; card "
                            "reset)", node)
                    continue
                if last_msg is None and age > self.OTA_ACK_TIMEOUT_S:
                    if rt.get("verify_scheduled"):
                        continue
                    rt["verify_scheduled"] = True
                    self.hass.async_create_task(
                        self._async_verify_before_fail(
                            node,
                            "board did not acknowledge the update command "
                            "(offline, or running firmware older than v1.1.1)",
                            gen=rt.get("gen", 0),
                        )
                    )
                elif (
                    last_msg is not None
                    and now - last_msg > self.OTA_STALL_S
                    and not rt.get("went_offline")
                    and dev.online
                ):
                    if rt.get("verify_scheduled"):
                        continue
                    rt["verify_scheduled"] = True
                    self.hass.async_create_task(
                        self._async_verify_before_fail(
                            node, "update stalled (no progress for 2 min)",
                            gen=rt.get("gen", 0),
                        )
                    )
                elif age > self.OTA_HARD_TIMEOUT_S:
                    self._ota_fail(node, "timed out after 15 minutes")

    async def _async_http_version(self, dev: HcsDevice) -> str | None:
        """Board-reported firmware version from its LAN status API."""
        import asyncio
        if not dev.api_status and not dev.ip:
            return None
        url = dev.api_status or f"http://{dev.ip}/api/status"
        try:
            session = async_get_clientsession(self.hass)
            async with asyncio.timeout(8):
                async with session.get(url) as resp:
                    resp.raise_for_status()
                    data = await resp.json(content_type=None)
            version = (data or {}).get("version")
            return str(version) if version else None
        except Exception:  # noqa: BLE001
            return None

    async def _async_verify_before_fail(
        self, node: str, reason: str, gen: int = 0
    ) -> None:
        """Last-chance check before the watchdog fails an attempt.

        Some boards never publish recognizable state transitions to the ota
        topic — they go silent across the reboot and re-announce via
        discovery. Before declaring a stall/ack failure, ask the board over
        HTTP which version it actually runs.

        Retries briefly: right after reboot the HTTP stack is often still
        down while MQTT LWT already says online (false-fail race).

        An attempt older than the current generation must never fail a
        NEWER attempt (the C1 race class): bail when the node's rt has
        moved on."""
        import asyncio
        rt = self._ota_rt.get(node)
        dev = self.devices.get(node)
        if rt is None or dev is None:
            return
        if dev.ota_state not in {"starting", "downloading", "rebooting"}:
            return  # already resolved while we were checking

        target = (dev.ota_target_version or "").lstrip("vV")
        http_version: str | None = None
        # Up to ~25s of probes while the board finishes boot / HTTP.
        for attempt in range(5):
            if (self._ota_rt.get(node) or {}).get("gen") != gen:
                return  # a newer attempt owns this node now
            if dev.ota_state not in {"starting", "downloading", "rebooting"}:
                return
            # Fresh MQTT version may have landed while we waited.
            from .update_checker import version_tuple as vt

            current = (dev.version or "").lstrip("vV")
            if target and current and vt(current) >= vt(target):
                dev.ota_state = "done"
                dev.ota_progress = 100
                self._ota_rt.pop(node, None)
                _LOGGER.info(
                    "OTA to %s verified via MQTT version: running v%s",
                    node,
                    current,
                )
                return
            http_version = await self._async_http_version(dev)
            if http_version:
                break
            await asyncio.sleep(5)

        if dev.ota_state not in {"starting", "downloading", "rebooting"}:
            return
        if not http_version or not target:
            self._ota_fail(node, reason)
            return
        from .update_checker import is_newer

        if is_newer(target, http_version):
            # Board runs something older than the target image: genuine fail.
            self._ota_fail(
                node,
                f"board reports v{http_version} but v{target} was requested "
                f"({reason})",
            )
            return
        dev.ota_state = "done"
        dev.ota_progress = 100
        dev.version = http_version
        self._ota_rt.pop(node, None)
        _LOGGER.info(
            "OTA to %s verified over HTTP: running v%s", node, http_version
        )

    def _ota_maybe_recover_false_fail(self, node: str) -> None:
        """If we false-failed on a stale version, promote to done when fixed."""
        dev = self.devices.get(node)
        if dev is None or dev.ota_state != "failed":
            return
        target = (dev.ota_target_version or "").lstrip("vV")
        current = (dev.version or "").lstrip("vV")
        if not target or not current:
            return
        from .update_checker import version_tuple as vt

        if vt(current) < vt(target):
            return
        dev.ota_state = "done"
        dev.ota_progress = 100
        dev.ota_error = ""
        self._ota_rt.pop(node, None)
        _LOGGER.info(
            "OTA to %s recovered: board now reports v%s (target v%s)",
            node,
            current,
            target,
        )

    DEVICE_TTL = 600  # seconds; boards announce every ~30 s when online

    def _prune_stale(self) -> None:
        """Forget boards that stopped announcing.

        Retained discovery messages otherwise keep powered-off boards listed
        forever. Live boards re-announce within seconds, so pruning is safe;
        a board that powers back on re-registers instantly.
        """
        now = datetime.now(timezone.utc)
        for node in list(self.devices):
            dev = self.devices[node]
            if node == "demo":
                self._refresh_demo_device()
                continue
            try:
                seen = datetime.fromisoformat(dev.last_seen)
            except (ValueError, TypeError):
                continue
            if (now - seen).total_seconds() > self.DEVICE_TTL:
                # A live OTA attempt pins its board: DEVICE_TTL (600 s) is
                # SHORTER than OTA_HARD_TIMEOUT_S (900 s), so pruning a
                # mid-flash board deleted the attempt, blinded the watchdog
                # and swallowed the failure notification (2026-12-21
                # audit, C3) — a flash that died at minute 11 left NO trace.
                if node in self._ota_rt:
                    _LOGGER.info(
                        "board %s went silent during an OTA attempt — kept "
                        "for the attempt's failure path", node)
                    continue
                _LOGGER.debug("pruning stale device %s", node)
                del self.devices[node]
                # An in-flight OTA attempt must not outlive its device.
                self._ota_rt.pop(node, None)
                self._early_mirror.pop(node, None)   # M12: dead buffers go

    def _buffer_early_mirror(self, kind: str, node: str, msg) -> None:
        """M12 (2026-12-21 audit): retained cfg/ctl replay at SUBSCRIBE
        time arrives BEFORE discovery creates the device — the old code
        dropped every snapshot and the controls cockpit started blank
        after each HA restart. Buffer the payload; _on_discovery applies
        it when the device exists; _prune_stale evicts dead buffers."""
        try:
            payload = msg.payload
            if isinstance(payload, bytes):
                payload = payload.decode("utf-8", errors="replace")
            data = json.loads(payload)
        except (ValueError, TypeError):
            # F9: a board emitting corrupt JSON must be visible — the
            # silent drop made a misbehaving board undiagnosable.
            _LOGGER.warning("malformed MQTT payload on %s — dropped",
                            getattr(msg, "topic", "?"))
            return
        if isinstance(data, dict) and node and valid_node_id(node):
            buf = self._early_mirror.setdefault(node, {})
            buf[kind] = data
            # Bounded: a node that never announces discovery must not pin
            # its buffers forever (the re-audit leak). 32 nodes is far
            # beyond any real fleet; the oldest node's buffers drop first.
            while len(self._early_mirror) > 32:
                oldest = next(iter(self._early_mirror))
                del self._early_mirror[oldest]
                _LOGGER.debug("early-mirror buffer for %r evicted (cap)", oldest)

    @callback
    def _on_discovery(self, msg) -> None:
        try:
            payload = msg.payload
            if isinstance(payload, bytes):
                payload = payload.decode("utf-8", errors="replace")
            if not payload or payload == "offline":
                # retained clear
                node = msg.topic.rsplit("/", 1)[-1]
                if node in self.devices:
                    self.devices[node].online = False
                return
            data = json.loads(payload)
        except (json.JSONDecodeError, UnicodeError) as err:
            _LOGGER.debug("bad discovery payload: %s", err)
            return

        if not isinstance(data, dict):
            _LOGGER.debug("unexpected discovery payload type: %s", type(data).__name__)
            return

        if self._in_grace():
            self._wipe_retained(msg.topic)
            return

        topic_node = msg.topic.rsplit("/", 1)[-1]
        on_disc = "/discovery" in msg.topic
        node = data.get("node_id") or topic_node
        # Discovery input is LAN-untrusted: a rogue MQTT client must not
        # hijack another board's identity or inject arbitrary strings.
        if not valid_node_id(node):
            _LOGGER.warning("Discovery: invalid node_id %r ignored", node)
            self._wipe_retained(msg.topic)
            return
        if on_disc and topic_node and data.get("node_id") and node != topic_node:
            # Only on the actual discovery topic the payload may NOT name a
            # different board — identity comes from the topic there.
            _LOGGER.warning(
                "Discovery: node_id %r does not match topic %r — using topic",
                node, topic_node,
            )
            node = topic_node
        if node in self._suppressed:
            _LOGGER.debug("ignoring announcement from removed board %s", node)
            return
        def _meta(key, current):
            v = data.get(key)
            if not isinstance(v, str) or not v or len(v) > 60:
                return current
            return v
        ip = data.get("ip") or ""
        if not _safe_device_host(ip):
            ip = ""
        dev = self.devices.get(node) or HcsDevice(node_id=node)
        dev.name = _meta("name", dev.name or node)
        dev.board = _meta("board", dev.board)
        dev.version = _meta("version", dev.version)
        dev.ip = ip or dev.ip
        dev.ota_http = (
            data.get("ota_http") if _safe_device_host(data.get("ota_http"))
            else (f"http://{ip}/update" if ip else dev.ota_http)
        )
        dev.api_status = (
            data.get("api_status") if _safe_device_host(data.get("api_status"))
            else (f"http://{ip}/api/status" if ip else dev.api_status)
        )
        dev.online = not dev.seen_lwt_offline
        dev.last_seen = datetime.now(timezone.utc).isoformat()
        self.devices[node] = dev
        # M12: apply the retained cfg/ctl snapshots that arrived before
        # the device existed — the cockpit starts with the board's REAL
        # state instead of blank after every restart.
        early = self._early_mirror.pop(node, None)
        if early:
            if "cfg" in early and isinstance(early["cfg"], dict):
                dev.cfg = early["cfg"]
            if "ctl" in early and isinstance(early["ctl"], dict):
                dev.ctl = early["ctl"]
            _LOGGER.info(
                "board %s: applied %d buffered mirror snapshot(s) that "
                "arrived before discovery", node, len(early))
        self._prune_stale()
        self._notify_update_listeners()

        # Graceful-disconnect boards never fire an LWT, so the offline ->
        # online transition that drives _ota_resolve_reboot() never happens;
        # judge the outcome when the board re-announces itself post-reboot.
        # Boards that publish no recognizable ota-state transitions stay in
        # "starting" forever, so also treat "run active + ota topic silent
        # for 75+ s + attempt older than 60 s" as a reboot signature.
        # Prefer resolving on rebooting / post-offline / long silence — not
        # on every discovery while still downloading (same-version reflash
        # would otherwise flip to done mid-pull).
        if node in self._ota_rt:
            rt = self._ota_rt[node]
            silent_for = (
                time.monotonic() - rt["msg_at"] if rt.get("msg_at") else None
            )
            post_reboot = (
                dev.ota_state == "rebooting"
                or rt.get("went_offline")
                or (
                    silent_for is not None
                    and silent_for > 75
                    and time.monotonic() - rt["started_at"] > 60
                )
            )
            if (
                dev.ota_state in {"starting", "downloading", "rebooting"}
                and post_reboot
            ):
                # Fresh discovery version → allow another HTTP verify pass.
                if data.get("version"):
                    rt.pop("verify_scheduled", None)
                self._ota_resolve_reboot(node)
        # Recover false-fails when discovery finally reports the new version.
        if dev.ota_state == "failed" and data.get("version"):
            self._ota_maybe_recover_false_fail(node)

        # Re-check (debounced) when a device announces a version — but skip
        # during post-install cooldown so reboot churn does not thrash HA.
        if data.get("version") and self._hass:
            try:
                from .update_checker import get_update_checker

                uc = get_update_checker(self._hass)
                if uc is not None and uc._in_install_cooldown():
                    pass
                else:
                    self._hass.async_create_task(self._trigger_update_check())
            except Exception:  # noqa: BLE001
                # Fail CLOSED to the quiet behavior: the cooldown exists to
                # stop reboot churn from thrashing update checks — an error
                # here must not bypass it and fire one (M10, 2026-12-21).
                _LOGGER.info("update-check cooldown probe failed — staying "
                             "quiet for this cycle", exc_info=True)

        # HA discovery: only offer a setup card when NO HCS integration
        # exists yet. One HCS entry already follows every live board — a
        # rediscovery of the same (or any) board must not look like a new one.
        try:
            entries = [
                e
                for e in self._hass.config_entries.async_entries(DOMAIN)
                if getattr(e, "data", None)
            ]
            # F10: an entry MISSING the backend key counts as HCS (the
            # legacy config shape) — the default-arg form encodes that.
            # Written explicitly so the semantics are visible, not hidden
            # in a default value.
            has_hcs = any(
                e.data.get(CONF_BACKEND, BACKEND_HCS) == BACKEND_HCS
                or CONF_BACKEND not in e.data
                for e in entries
            )
            if has_hcs:
                return
            claimed = set()
            for e in entries:
                nid = e.data.get(CONF_NODE_ID)
                if nid:
                    claimed.add(nid)
                uid = getattr(e, "unique_id", None) or ""
                if uid.startswith("hcs_"):
                    claimed.add(uid[4:])
                elif uid:
                    claimed.add(uid)
            if node not in claimed and node not in self._flowed_nodes:
                self._flowed_nodes.add(node)
                self._hass.async_create_task(
                    self._hass.config_entries.flow.async_init(
                        DOMAIN,
                        context={"source": "discovery"},
                        data={"node_id": node},
                    )
                )
        except Exception:  # noqa: BLE001 - stubbed hass in unit tests
            _LOGGER.debug("best-effort step failed", exc_info=True)
            pass

    def list_devices(self) -> list[dict[str, Any]]:
        return [d.to_dict() for d in self.devices.values()]

    def mirror_state(self) -> dict[str, Any]:
        """The fleet self-flash channel's visibility surface (H1, the
        owner-approved keep-and-document decision): what the boards will
        pull, and whether the last manifest write had proven pairs."""
        return {
            "withheld": bool(getattr(self, "mirror_withheld", False)),
            "catalog_at": self._catalog_at,
            "catalog_size": len(self.catalog or []),
            "catalog_error": self.catalog_error,
            "boards_in_manifest": dict(getattr(self, "_manifest_boards", {}) or {}),
        }

    async def _trigger_update_check(self) -> None:
        """Debounced re-check so discovery bursts cause one run."""
        import asyncio
        from .update_checker import get_update_checker

        uc = get_update_checker(self._hass)
        if uc is None:
            return
        if self._check_task:
            return  # already pending
        self._check_task = asyncio.ensure_future(self._debounced_check(uc))

    async def _debounced_check(self, uc) -> None:
        import asyncio
        await asyncio.sleep(5)
        self._check_task = None
        try:
            await uc.async_check()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("update re-check failed", exc_info=True)

    async def async_ping(self) -> None:
        # A manual scan means the user wants everything back — clear any
        # forget-suppressions so removed-but-alive boards can re-announce.
        self._suppressed.clear()
        await mqtt.async_publish(self.hass, DISCOVERY_PING, "1", 0, False)

    async def async_forget(self, node_id: str) -> dict[str, Any]:
        """Remove a board from the list and wipe what would resurrect it.

        Wipes the retained discovery/online/cfg/ctl topics for the node and
        suppresses live announcements until the next manual scan (or HA
        restart). A powered-off board stays gone permanently; a still-running
        board reappears after 'Scan now' or restart — by design, since its
        retained state is genuinely gone.
        """
        if not valid_node_id(node_id):
            return {"ok": False, "error": "invalid node id"}
        self.devices.pop(node_id, None)
        self._ota_rt.pop(node_id, None)
        self._suppressed.add(node_id)
        for topic in (
            f"hcs/discovery/{node_id}",
            f"hcs/{node_id}/online",
            f"hcs/{node_id}/cfg",
            f"hcs/{node_id}/ctl",
            f"hcs/{node_id}/ota",   # a stale retained progress blob would
            # replay a ghost "downloading" on the next reconnect (H2)
        ):
            self._wipe_retained(topic, force=True)
        _LOGGER.info("Board %s removed from device list", node_id)
        return {"ok": True, "node_id": node_id}

    _board_admin_store_ready = False
    # Instance-level: test suites patch this per-instance; a global class
    # attr assignment from one test leaked into every later test.
    MIRROR_DIR = Path(__file__).parent / "www" / "firmware"
    mirror_withheld = False   # last manifest write had no proven pairs

    @staticmethod
    def _mirror_fname(url: str) -> str | None:
        """firmware-<board>.bin asset names only (basename, no path traversal)."""
        if "/releases/download/" not in url:
            return None
        fname = Path(url.rsplit("/", 1)[-1]).name
        if re.fullmatch(r"firmware-[A-Za-z0-9_]+\.bin", fname):
            return fname
        return None

    # The ECDSA public key pinned in board firmware (ota_verify.h). The
    # hub runs the board's exact check before serving anything, so a
    # mirror-served image can no longer be ECDSA-rejected on-device.
    OTA_PUBLIC_KEY_PEM = """-----BEGIN PUBLIC KEY-----
MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE5bvkWKdqM7AkuYonK92bL/naJv1y
a7Skubyu+fkIUdnt2V5g/0KrpU1p0bALmvk5njO+2S3M/E/POKKz7Y1Suw==
-----END PUBLIC KEY-----"""

    MIRROR_CAP = 10 * 1024 * 1024

    def _catalog_meta_for(self, url: str, fname: str) -> dict | None:
        """Catalog entry for this asset (newest release wins), if complete."""
        board = fname[len("firmware-"):-len(".bin")]
        for item in self.catalog:
            if item.get("url") == url or item.get("board") == board:
                size = None
                try:
                    size = int(item.get("size") or "")
                except (TypeError, ValueError):
                    pass
                sha = str(item.get("sha256") or "")
                if sha.startswith("sha256:"):
                    sha = sha.split(":", 1)[1]
                return {"size": size or None, "sha256": sha or None}
        return None

    def _purge_mirror_pair(self, fname: str) -> None:
        """Purge one mirror pair — an INSTANCE method on purpose (M8): the
        class-attr version ignored per-instance MIRROR_DIR and, under the
        instance-shadow test convention, would unlink the REAL integration
        firmware files."""
        base = self.MIRROR_DIR
        for name in (fname, fname + ".sig", fname + ".tmp", fname + ".sig.tmp"):
            try:
                (base / name).unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def _verify_ecdsa(image: bytes, sig: bytes) -> None:
        """Replay the board's signature check over the exact bytes we hold."""
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import (
            encode_dss_signature,
        )
        from cryptography.hazmat.primitives.serialization import (
            load_pem_public_key,
        )

        if len(sig) != 64:
            raise ValueError(f"signature not 64 bytes ({len(sig)}B)")
        r = int.from_bytes(sig[:32], "big")
        s = int.from_bytes(sig[32:], "big")
        key = load_pem_public_key(FirmwareManager.OTA_PUBLIC_KEY_PEM.encode())
        try:
            key.verify(
                encode_dss_signature(r, s), image, ec.ECDSA(hashes.SHA256())
            )
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"ECDSA verification failed: {exc}") from exc

    async def _async_verified_pair(self, url: str, fname: str) -> bool:
        """Download + prove the image/signature pair; place it if valid.

        Returns True when the mirror holds a fully verified pair. Every
        failure path purges the local files — the mirror is never left
        holding bytes that were not proven.

        ── Mirror-first (2026-12-21 audit, H3) ────────────────────────────
        The manifest's pre-mirror usually placed and PROVED this pair
        already; re-proving the bytes ON DISK (sha256 + pinned ECDSA, in
        the executor) takes milliseconds, while re-downloading blocked the
        flash command for up to four minutes inline. Only an absent or
        stale pair falls through to the download, which now streams under
        the cap instead of reading the whole body into RAM first (M3:
        a hostile asset must not OOM the hub before the cap applies).
        ──────────────────────────────────────────────────────────────────
        """
        import asyncio
        import hashlib

        meta = self._catalog_meta_for(url, fname)
        if not meta or not meta["sha256"] or not meta["size"]:
            _LOGGER.warning(
                "OTA delivery: %s has no catalog sha256+size — no mirror",
                url,
            )
            await self._async_blocking(self._purge_mirror_pair, fname)
            return False

        local = self.MIRROR_DIR / fname
        sig_local = local.with_name(local.name + ".sig")

        def _prove_local() -> bool:
            """Re-prove the pair already on disk against the catalog row."""
            try:
                img = local.read_bytes()
                sig = sig_local.read_bytes()
            except OSError:
                return False
            if len(img) != meta["size"]:
                return False
            if hashlib.sha256(img).hexdigest() != meta["sha256"]:
                return False
            try:
                self._verify_ecdsa(img, sig)
            except Exception:  # noqa: BLE001 - any proof error → download
                return False
            return True

        try:
            if await self._async_blocking(_prove_local):
                _LOGGER.info(
                    "OTA delivery: mirror re-proven locally for %s — no "
                    "download needed", fname)
                return True
        except Exception as exc:  # noqa: BLE001 - fall through to download
            _LOGGER.debug("mirror-first proof for %s failed: %s", fname, exc)

        session = async_get_clientsession(self.hass)
        image: bytes | None = None
        sig: bytes | None = None
        try:
            async with asyncio.timeout(180):
                async with session.get(url) as resp:
                    resp.raise_for_status()
                    # read(n) returns AT MOST one buffered chunk — 16384 B
                    # of a 1.4 MB image. The body must be read to EOF.
                    # M3: cap BEFORE materializing — content-length first,
                    # then a streamed read with a running cap.
                    if (resp.content_length
                            and resp.content_length > self.MIRROR_CAP):
                        raise ValueError(
                            f"content-length {resp.content_length}B exceeds "
                            f"the {self.MIRROR_CAP}B cap")
                    buf = bytearray()
                    async for chunk in resp.content.iter_chunked(65536):
                        buf += chunk
                        if len(buf) > self.MIRROR_CAP:
                            raise ValueError(
                                f"image exceeds the {self.MIRROR_CAP}B cap")
                    image = bytes(buf)
            if len(image) != meta["size"]:
                raise ValueError(
                    f"image size {len(image)}B != catalog {meta['size']}B"
                )
            # Fail fast on the digest BEFORE fetching the signature — the
            # old order, preserved: a hostile asset costs one download, not
            # a download + a sig fetch. (sha256 over ≤10 MB is ~30 ms;
            # the ECDSA math below is what leaves the loop.)
            if hashlib.sha256(image).hexdigest() != meta["sha256"]:
                raise ValueError("image fails the catalog sha256")
            async with asyncio.timeout(60):
                async with session.get(url + ".sig") as resp:
                    resp.raise_for_status()
                    sig = await resp.read()
            if len(sig) > 512:
                raise ValueError("signature exceeds 512 bytes")

            # M9: the ECDSA math over the full image off the event loop.
            await self._async_blocking(self._verify_ecdsa, image, sig)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(
                "OTA delivery: %s could not be proven (%s) — no mirror",
                url,
                exc,
            )
            await self._async_blocking(self._purge_mirror_pair, fname)
            return False

        local = self.MIRROR_DIR / fname
        sig_local = local.with_name(local.name + ".sig")
        try:
            tmp_img = local.with_name(local.name + ".tmp")
            tmp_sig = sig_local.with_name(sig_local.name + ".tmp")

            def _sync_place_pair() -> None:
                tmp_img.write_bytes(image)
                tmp_sig.write_bytes(sig)
                tmp_sig.replace(sig_local)
                tmp_img.replace(local)

            await self._async_blocking(_sync_place_pair)
        except OSError as exc:
            _LOGGER.error("OTA delivery: cannot write mirror files: %s", exc)
            await self._async_blocking(self._purge_mirror_pair, fname)
            return False
        _LOGGER.info(
            "OTA delivery: verified pair placed for %s (%d bytes)",
            fname,
            len(image),
        )
        return True

    async def _async_ota_url(self, url: str, node_id: str | None = None) -> str:
        """Hand the board a LAN URL only over a proven image+signature pair.

        Stateless by design: every flash re-downloads from the source and
        re-verifies (catalog sha256+size, then the board's ECDSA check on
        the exact bytes). There is no cached-staleness heuristic left to
        disagree with reality. Since the mirror-first path (H3), a pair
        the manifest already placed is re-proven locally instead of
        re-downloaded — the proof discipline is unchanged.
        """
        fname = self._mirror_fname(url)
        if not fname:
            return url
        # Verified-delivery: a fresh download is proven (catalog digest +
        # the board's own ECDSA check) before it may be served at all.
        # Anything unprovable — network, size, digest or signature — wipes
        # the local files and hands the board the original URL, which by
        # construction pairs its image with its own release signature.
        if not await self._async_verified_pair(url, fname):
            return url

        # M4 (2026-12-21 audit): the mirror URL must be reachable BY THE
        # TARGET BOARD — the old code took ANY online board's IP (dict
        # order decided), so on a multi-homed hub the handed URL could
        # point at an interface the target cannot reach.
        tgt = self.devices.get(node_id) if node_id else None
        if tgt and tgt.online and tgt.ip:
            dev_ip = tgt.ip
        else:
            dev_ip = next(
                (d.ip for d in self.devices.values() if d.online and d.ip),
                None
            )
        try:
            from homeassistant.helpers.network import get_url

            # WebSocket-triggered flashes have no HTTP request context;
            # get_url() raises unless internal/external URLs are configured,
            # so fall back to building the base from the interface address
            # that reaches the device.
            base = None
            for kwargs in (
                {"allow_cloud": False, "prefer_internal": True},
                {"allow_cloud": False},
            ):
                try:
                    base = get_url(self.hass, **kwargs)
                    break
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            base = None
        if not base:
            ip = self._lan_source_ip(dev_ip) if dev_ip else None
            api_cfg = getattr(self.hass.config, "api", None)
            try:
                port = int(getattr(api_cfg, "port", None) or 0) or 8123
            except (TypeError, ValueError):
                port = 8123
            if not ip:
                _LOGGER.warning(
                    "OTA mirror cannot determine a board-reachable URL; "
                    "handing board %s",
                    url,
                )
                return url
            base = f"http://{ip}:{port}"
        mirrored = f"{base}/home_climate_control_static/firmware/{fname}"
        # ESP boards cannot resolve mDNS/external names; give them the
        # interface address that actually reaches them.
        if dev_ip:
            mirrored = await self._async_lan_url(mirrored, dev_ip)
        _LOGGER.warning("OTA mirror engaged: %s -> %s", url, mirrored)
        return mirrored

    @staticmethod
    def _lan_source_ip(device_ip: str) -> str | None:
        """Interface IP that would reach device_ip (no packets sent)."""
        import socket

        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((device_ip, 9))  # discard port; nothing is transmitted
            ip = s.getsockname()[0]
            return ip if ip and not ip.startswith("127.") else None
        except OSError:
            return None
        finally:
            s.close()

    async def _async_lan_url(self, base_url: str, device_ip: str) -> str:
        """Swap the hostname in base_url for a board-reachable IP."""
        from urllib.parse import urlsplit, urlunsplit

        try:
            ip = await self.hass.async_add_executor_job(
                self._lan_source_ip, device_ip
            )
        except Exception:  # noqa: BLE001
            ip = None
        if not ip:
            # M4: the silent fallthrough handed the board a hostname URL
            # it cannot resolve — say so, or the flash fails with no trace.
            _LOGGER.warning(
                "cannot determine a board-reachable interface for %s — "
                "handing the hostname URL as-is", device_ip)
            return base_url
        parts = urlsplit(base_url)
        host = parts.hostname or ""
        if host == ip:
            return base_url
        netloc = ip if parts.port is None else f"{ip}:{parts.port}"
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))

    async def async_trigger_ota(
        self, node_id: str, url: str, target_version: str | None = None
    ) -> dict[str, Any]:
        """Tell device to pull firmware from URL over MQTT."""
        if not valid_node_id(node_id):
            return {"ok": False, "error": "invalid node id"}
        # H3 (2026-12-21 audit): the device check runs FIRST — the old
        # order spent up to four minutes refreshing the catalog and
        # verifying the mirror before telling the caller the node id was
        # a typo.
        dev = self.devices.get(node_id)
        if not dev:
            return {"ok": False, "error": "unknown device"}
        # Refresh the catalog first so the mirror has fresh size/digest
        # metadata and the version really is the one the user picked.
        await self.async_refresh_catalog(force=True)
        url = await self._async_ota_url(url, node_id)
        if not url:
            return {"ok": False, "error": "missing url"}

        # Fresh attempt bookkeeping for the progress bar + watchdog.
        dev.ota_state = "starting"
        dev.ota_progress = 0
        dev.ota_error = ""
        dev.ota_target_version = target_version or ""
        self._ota_gen += 1
        gen = self._ota_gen
        self._ota_rt[node_id] = {
            "started_at": time.monotonic(),
            "msg_at": None,
            "went_offline": False,
            "notified": False,
            "gen": gen,
        }

        # Quiet update-entity / notification thrash while the board reboots.
        try:
            from .update_checker import get_update_checker

            uc = get_update_checker(self.hass)
            if uc is not None:
                uc.mark_install_started()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("best-effort step failed", exc_info=True)
            pass

        # ── Delivery is DUAL-CHANNEL with independent proof. ────────────
        # October 2026's ten failed updates came from the MQTT-only path:
        # a zombie session swallows the publish with a clean-looking
        # success, the HTTP fallback that existed on paper never fired,
        # and the board sat on its old firmware forever. The board's own
        # web server is the channel that has never silently failed —
        # HTTP-direct is the primary; MQTT is the fallback for a board
        # whose HTTP is unreachable but whose broker leg is alive.
        mqtt_sent = False
        try:
            topic = f"hcs/{node_id}/set/ota_url"
            await mqtt.async_publish(self.hass, topic, url, 1, False)
            _LOGGER.info("OTA MQTT %s -> %s", node_id, url)
            mqtt_sent = True
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("OTA MQTT publish failed (%s) — HTTP only", err)

        http_ok = False
        http_err = None
        if dev.ip and _safe_device_host(dev.ip):
            api = f"http://{dev.ip}/api/ota"
            session = async_get_clientsession(self.hass)
            # AIOHTTP: session for the ping/ota bearer dance. The board is
            # the board's own password-protected portal; auth = HTTP Basic
            # ("admin", the OTA password the user stored in the panel).
            from aiohttp import BasicAuth  # noqa: PLC0415

            pw = self._board_admin_pw.get(node_id)
            auth = BasicAuth("admin", pw) if pw else None
            for attempt in ("basic", "login"):
                try:
                    kwargs = {"json": {"url": url}}
                    if attempt == "basic" and auth is not None:
                        kwargs["auth"] = auth
                    elif attempt == "login":
                        if auth is None:
                            http_err = (
                                "board requires auth — set the Board admin "
                                "password in the panel device settings so "
                                "the direct channel can log in"
                            )
                            break
                        login = f"http://{dev.ip}/api/login"
                        async with asyncio.timeout(10):
                            async with session.post(
                                login, json={"password": pw}
                            ) as lresp:
                                lresp.raise_for_status()
                        kwargs.pop("auth", None)
                    async with asyncio.timeout(20):
                        async with session.post(api, **kwargs) as resp:
                            if resp.status < 300:
                                http_ok = True
                                _LOGGER.info(
                                    "OTA HTTP direct %s -> %s (delivered, attempt %s)",
                                    api, url, attempt,
                                )
                            else:
                                http_err = f"HTTP {resp.status}"
                                _LOGGER.warning(
                                    "OTA HTTP direct %s: %s", api, http_err
                                )
                    if http_ok:
                        break
                    if attempt == "basic" and auth is not None:
                        continue  # credentials were wrong: try the login dance
                except Exception as err:  # noqa: BLE001
                    http_err = str(err)
                    _LOGGER.warning(
                        "OTA HTTP direct %s unreachable: %s — relying on MQTT",
                        api, err,
                    )
                    break
        else:
            http_err = "no board ip on record"
        # "starting" is a state the panel and the watchdog already understand.
        # "delivered" was neither, so a command that only reached MQTT sat
        # on the card as "Downloading — 0%" forever.
        dev.ota_state = "starting" if (http_ok or mqtt_sent) else "failed"
        dev.ota_error = "" if (http_ok or mqtt_sent) else (http_err or "no channel")

        # Independent delivery proof: read the version straight from the
        # board's portal over HTTP. MQTT progress feeds can be blind (same
        # zombie class), so the only trustworthy verification is direct.
        # A NEW flash cancels the previous verifier — two pollers writing
        # one card is the false-success race (2026-12-21 audit, C1).
        old = self._verify_tasks.pop(node_id, None)
        if old is not None and not old.done():
            old.cancel()
        self._verify_tasks[node_id] = self.hass.async_create_task(
            self._async_verify_ota_over_http(node_id, target_version, gen)
        )

        return {
            "ok": bool(http_ok or mqtt_sent),
            "mqtt": mqtt_sent,
            "http": http_ok,
            "http_error": http_err,
            "node_id": node_id,
            "url": url,
        }

    @staticmethod
    def _mirror_looks_stale(local_path, sha: str) -> bool:
        """True when the mirrored file's digest differs from the catalog row."""
        import hashlib

        h = hashlib.sha256(local_path.read_bytes()).hexdigest()
        return h != sha

    async def _async_blocking(self, func, *args):
        """Run a short filesystem/CPU call off the event loop.

        Real HA's async_add_executor_job returns an awaitable (a Future,
        not a coroutine — asyncio.iscoroutine() is False for it), which is
        awaited here. The old MagicMock special-case is GONE (F5, the
        2026-12-21 audit: test scaffolding shipped in prod) — a unit-test
        hass double must provide a job that runs the function directly or
        returns an awaitable; a bare MagicMock hands back its own call
        result, which surfaces loudly in the tests instead of silently
        skipping the work in production.
        """
        import inspect

        job = getattr(self.hass, "async_add_executor_job", None)
        if not callable(job):
            return func(*args)
        result = job(func, *args)
        if inspect.isawaitable(result):
            return await result
        return result

    async def _async_fetch_bin(self, url: str) -> bytes:
        """Production fetch through the hub's aiohttp session.

        resp.content.read(n) returns AT MOST one buffered chunk — a full
        body must be read to EOF, otherwise a 1.4 MB image lands as a
        16 KB stub (exactly what the mirror held)."""
        session = async_get_clientsession(self.hass)
        async with asyncio.timeout(300):
            async with session.get(url) as resp:
                resp.raise_for_status()
                return await resp.read()

    async def _async_write_latest_manifest(self, entries: list[dict]) -> None:
        """Write latest.json beside the mirrored firmware: the boards' own
        pull-based self-update reads THIS file over plain LAN HTTP. Newest
        release per board wins; the URL stays on the hub's own static route
        (LAN, plain HTTP, sha pinned in the catalog row).

        ══ THE FLEET SELF-FLASH CHANNEL — owner-approved 2026-12-21 ══════
        Publishing a release puts the newest signed image in front of
        EVERY board: each board pulls latest.json on its own ~6 h cadence
        and reflashes itself without anyone clicking Install. This is
        INTENTIONAL (the owner chose keep-and-document over gating), it is
        secure (sha256 + size + pinned-ECDSA proof before anything is
        served; drafts and prereleases never reach the manifest), and it
        is visible: the mirror state rides get_status / the device list
        (mirror_withheld flags a write that had no proven pair).
        ══════════════════════════════════════════════════════════════════
        """

        newest: dict[str, dict] = {}
        # F3: ONE version parser — update_checker.version_tuple is the
        # house convention; a second implementation here would drift and
        # rank the manifest's "newest" differently than the OTA verify.
        from .update_checker import version_tuple as _ver_tuple

        for e in entries:
            board = e.get("board")
            ver = e.get("version") or ""
            prior = newest.get(board, {}).get("version")
            if prior is None or _ver_tuple(ver) > _ver_tuple(prior):
                if not e.get("sha256"):      # signed-asset gate: no digest, no pull
                    continue
                newest[board] = {
                    "version": ver,
                    "url": f"/home_climate_control_static/firmware/"
                           f"firmware-{board}.bin",
                    "sha256": e.get("sha256"),
                }
        if not newest:
            return

        # Pre-mirror every board's binary BEFORE the manifest lands: the
        # boards pull latest.json → then the .bin from the same static
        # route. A manifest pointing at a missing bin is a 404 for every
        # board in the fleet (the exact hole found on the live server one
        # day after shipping 1.26.0).
        session = None
        try:
            session = async_get_clientsession(self.hass)
        except Exception:  # noqa: BLE001
            session = None
        manifest_boards = {}
        for board, item in list(newest.items()):
            fname = f"firmware-{board}.bin"
            local = self.MIRROR_DIR / fname
            sha = str(item["sha256"]).replace("sha256:", "")

            def _sync_needs(
                _local=local, _sha=sha,
            ) -> bool:
                # stat + read off the event loop; HA flags both as blocking
                if not _local.is_file():
                    return True
                return self._mirror_looks_stale(_local, _sha)

            needs = await self._async_blocking(_sync_needs)
            if needs and session is None:
                _LOGGER.warning(
                    "pre-mirror %s: no aiohttp session available — the "
                    "manifest waits for the next refresh", fname)
            if not needs:
                manifest_boards[board] = item
                continue
            src_url = next(
                (e.get("url") for e in entries
                 if e.get("board") == board and e.get("version") == item["version"]),
                None,
            )
            if not src_url:
                continue
            try:
                # the VERIFIED pair path: download, check size + sha256
                # against the catalog, fetch the .sig, prove the ECDSA,
                # then place bin+sig atomically. The old loop wrote raw
                # bytes with no signature at all — a board pulling them
                # reported "signature is missing" and refused the update.
                ok = await self._async_verified_pair(src_url, fname)
                if ok:
                    manifest_boards[board] = item   # row only after a proven pair
                    local = self.MIRROR_DIR / fname
                    _LOGGER.info("pre-mirrored %s (%s, %d bytes, signed)",
                                 fname, item["version"], local.stat().st_size)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("pre-mirror %s failed: %s — the manifest "
                                "will not advertise this board", fname, err)

        if not manifest_boards:
            self.mirror_withheld = True
            _LOGGER.warning(
                "latest.json withheld — no board image was pre-mirrored this "
                "cycle; the boards keep their current firmware instead of "
                "pulling a 404")
            return
        self.mirror_withheld = False

        path = self.MIRROR_DIR / "latest.json"
        tmp = path.with_suffix(".tmp")
        payload = json.dumps({
            "generated": datetime.now().isoformat(timespec="seconds"),
            "boards": manifest_boards,
        })

        def _write_manifest() -> None:
            tmp.write_text(payload)
            tmp.replace(path)

        await self._async_blocking(_write_manifest)
        self._manifest_boards = dict(manifest_boards)   # the visibility surface
        _LOGGER.debug("latest.json updated: %s", dict(manifest_boards))

    async def _async_verify_ota_over_http(
        self, node_id: str, target_version: str | None, gen: int = 0
    ) -> None:
        """Direct HTTP proof the update really installed.

        Polls the board's own portal for the version; when it matches the
        target this writes the ota_state even if the MQTT progress feed
        never arrived (the zombie-session class blinded the progress bar
        on the exact updates users watch fail).

        An attempt older than the current generation must never write
        state: the owner re-flashed and the old verifier seeing the board
        at ITS target is exactly the false-success that hides a failed
        update (2026-12-21 audit, C1)."""
        import asyncio
        target = (target_version or "").strip().lstrip("vV")
        version = None
        for attempt in range(24):
            # A newer attempt owns the card now — this poller is history.
            # Checked BEFORE the sleep: a stale verifier dies instantly,
            # it must not even wait out its first 20 s tick.
            if (self._ota_rt.get(node_id) or {}).get("gen") != gen:
                return
            await asyncio.sleep(20)
            dev = self.devices.get(node_id)  # fresh each poll: the device
            if dev is None or not dev.ip or not _safe_device_host(dev.ip):
                return  # may have been re-created mid-attempt
            api = f"http://{dev.ip}/api/status"
            session = async_get_clientsession(self.hass)
            try:
                async with session.get(api, timeout=8) as resp:
                    data = await resp.json(content_type=None)
            except Exception:  # noqa: BLE001  # reboot in progress: keep polling
                continue
            version = str(data.get("version") or "").strip().lstrip("vV")
            if target and version == target:
                dev.ota_state = "done"
                dev.ota_progress = 100
                dev.ota_error = ""
                _LOGGER.info(
                    "OTA verified over direct HTTP: board at %s (%s)",
                    version, node_id,
                )
                return
        # MQTT progress reporting may still land; leave its state alone.
        _LOGGER.info(
            "OTA HTTP verification window closed for %s (last seen version %r)",
            node_id, version,
        )

    async def async_get_ot_log(self, node_id: str, clear: bool = False) -> dict[str, Any]:
        """Proxy the board's OpenTherm frame console (server-side fetch —
        the panel cannot hit board HTTP directly across origins).

        F7 note: `clear` rides a GET query because that is the BOARD's
        contract (unverified whether it accepts POST) — the REST smell is
        real but board-side. The panel only sends clear on an explicit
        button action, never on a routine poll; tightening further means
        a board-side firmware change.
        """
        import asyncio
        dev = self.devices.get(node_id)
        if (
            not valid_node_id(node_id)
            or not dev
            or not dev.ip
            or not _safe_device_host(dev.ip)
        ):
            return {"ok": False, "error": "unknown or unreachable device"}
        url = f"http://{dev.ip}/api/otlog" + ("?clear=1" if clear else "")
        try:
            session = async_get_clientsession(self.hass)
            async with asyncio.timeout(8):
                async with session.get(url) as resp:
                    if resp.status != 200:
                        return {"ok": False, "error": f"HTTP {resp.status}"}
                    data = await resp.json(content_type=None)
                    return {"ok": True, "lines": data.get("lines", [])}
        except Exception as err:  # noqa: BLE001
            return {"ok": False, "error": str(err)}

    async def async_reboot(self, node_id: str) -> dict[str, Any]:
        """Dual-channel reboot (the OTA-zombie class also ate MQTT-only
        reboots): HTTP POST to the board's portal first, MQTT fallback."""
        import asyncio
        if not valid_node_id(node_id):
            return {"ok": False, "error": "invalid node id"}
        dev = self.devices.get(node_id)
        http_ok = False
        http_err = None
        if dev and dev.ip and _safe_device_host(dev.ip):
            session = async_get_clientsession(self.hass)
            try:
                async with asyncio.timeout(10):
                    async with session.post(
                        f"http://{dev.ip}/api/reboot", json={}
                    ) as resp:
                        http_ok = resp.status < 300
                        if not http_ok:
                            http_err = f"HTTP {resp.status}"
                        else:
                            _LOGGER.info("reboot over HTTP direct to %s", dev.ip)
            except Exception as err:  # noqa: BLE001
                http_err = str(err)
        if not http_ok:
            await mqtt.async_publish(
                self.hass, f"hcs/{node_id}/set/reboot", "1", 0, False
            )
            _LOGGER.info("reboot over MQTT for %s (fallback%s)",
                         node_id, f": {http_err}" if http_err else "")
        return {"ok": True, "http": http_ok, "http_error": http_err}


def get_firmware_manager(hass: HomeAssistant) -> FirmwareManager | None:
    return hass.data.get(DOMAIN, {}).get("firmware_manager")


async def async_setup_firmware_manager(hass: HomeAssistant) -> FirmwareManager:
    store = hass.data.setdefault(DOMAIN, {})
    mgr = store.get("firmware_manager")
    if mgr is None:
        mgr = FirmwareManager(hass)
        store["firmware_manager"] = mgr
        await mgr.async_start()
    elif mgr._unsub is None:
        # Cold-boot MQTT race: the first start bailed before subscribing
        # and the old comment promised "retrying on next reload" that the
        # cache made impossible — a zombie manager serving empty lists and
        # (worse) silently disabling the boiler backend's HTTP status poll
        # (2026-12-21 audit, C2). async_start is idempotent, so re-starting
        # a live manager is a no-op.
        _LOGGER.warning("firmware manager was never started (MQTT race at "
                        "boot) — restarting it now")
        await mgr.async_start()
    return mgr
