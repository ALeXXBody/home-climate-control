# AUDIT 2026-12-21 (b) — the zone.py split damage sweep

Trigger: the owner's report "heat was set to off after update" — which
uncovered that **b41's restart reset every room's mode AND setpoint**, and
that the cause was the split (the audit's own architecture item) shipping
a structural wound. The owner ordered a full re-audit: "the split did
some real damage and I want everything to be found and fixed."

Method: mechanical AST diffs (pre-split monolith `c07e08d` vs the union
of the five split modules), consumer-import closure, `self.X` closure,
swallow census, orphan analysis, manual reading at every fix site.
**One process lesson recorded honestly:** a scripted import-pruner
mangled absolute imports and a second scripted "repair" compounded it —
the owner banned scripted source rewrites. Every change since went
through explicit edits verified by reading; read-only analysis scripts
remain in use.

## Wounds found & fixed

| # | Finding | Root cause | Fix | Gate |
|---|---------|-----------|-----|------|
| 1 | **RestoreEntity dropped from the bases** — every restart reset modes + setpoints; the restore block's `except Exception: last = None` swallowed the AttributeError with no log | the split's header rewrite | base restored (`ClimateEntity, RestoreEntity` order preserved); the swallow now warns by name | `tests/test_restore_entity_gate.py` (MRO presence + order + method existence) |
| 2 | **The `_fattr` consolidation never completed** — `def _f_attr` copied in all five modules (byte-identical, no drift), one dead import | the split's copy-then-consolidate ordering | single home in `_fattr.py`; copies deleted | `test_split_invariants.py::test_each_helper_is_defined_in_exactly_one_module` |
| 3 | **The schedule-helper cluster duplicated ×4** — `_as_list`, `_parse_hhmm`, `validate_zone_schedule`, `schedule_overlaps`, `_now_minutes`, `_in_window` + 3 constants; in zone_valve/zone_sensors the copies were dead (only mutual references); zone_schedule live-uses `_now_minutes`/`_in_window`/`_parse_hhmm`; consumers import the API **from zone** | same | single home in `_fattr.py` (verbatim, behavior-neutral); zone.py re-exports `validate_zone_schedule`/`schedule_overlaps`; ~560 duplicated lines removed (union 4,442 → 3,882) | the single-home gate + `test_the_shared_helpers_behave` |
| 4 | **Dead import blocks in all four split modules** (45+ names each) — the breadcrumb trap that actively misled the RestoreEntity investigation (the import existed, unused, while the base was gone) | same | pruned to actual usage (annotations whitelisted) | `test_no_dead_imports_in_the_split_modules` — with an honest re-export contract: a re-export must be imported by a real consumer or it fails |
| 5 | **Broad `except Exception: pass` ×4** — pressure-store load (the watch ran blind with no log), two issue-deletes, and a **dropped user preset apply** in select.py (a user action silently lost) | pre-existing, exposed by the census | named logs: warning (blind pressure watch; dropped preset), debug (issue deletes); `repairs_watch.py` and `select.py` had no logger at all — added | suite + the census convention (broad swallows never silent) |
| 6 | **Dead property `humidity_sensor_entity`** — zero references in production or frontend; only tests touched it | leftover from a removed learner read | removed + test line removed | — |
| 7 | **test_floor double-executed conftest** — `from tests.conftest import install_ha_stubs` re-ran the stub install as a second module object, rebinding every stub class mid-collection (broke identity checks; latent since the split's test batch) | module-identity accident | redundant call removed | incidentally: the RestoreEntity gate failed loudly because of it |
| 8 | **test_seep_watch assigned-as-restored** — `ZoneClimateEntity._seep_watch = orig` in `finally` left the spy slot as a permanent OWN attribute on the core (MRO shadowing structure); plus DBG print residue | patch semantics | restore = `del`; DBG prints removed | the collision gate caught this on its first run — proof the gates work |
| 9 | `coast.py` dead `Any` import | — | removed | package-wide dead-import scan now clean (the four split modules are gate-enforced; the rest verified manually) |

## Proven sound (the scans that came back clean)

- **Class surface**: zero methods/properties/class-attrs/`self.X` writes
  lost in the split vs `c07e08d`; zero duplicate defs (no MRO shadowing
  in the shipped tree); decorator kinds preserved.
- **Module-level names**: nothing the original defined is missing from
  the union; every consumer `from .zone import` resolves.
- **True ghost reads**: only `async_get_last_state` (RestoreEntity —
  restored) and `async_write_ha_state` (Entity) — both inherited, both
  legitimate.
- **Orphans**: `_holiday_self_revert` (timer callback),
  `_seep_watch`/`_sp_landing_watch` (bound-method dispatch at
  zone.py:1010) all reachable; nothing else dead.
- **Consumer getattr closure**: every `getattr(zone, "...")` literal
  resolves (the `_trv_closing_limit` class is covered by the existing
  three-layer gates).
- **Swallow census (current tree)**: 108 debug-logged + 30 narrow
  (TypeError/ValueError/KeyError parse guards — accepted pattern: the
  value is simply unparseable, the caller proceeds) + the 4 broad ones
  now named. Broad-Exception-pass in the package: **0**.

## Process rules this audit set (per the owner's order)

1. **No scripted source rewrites.** Analysis scripts (read-only) yes;
   any change to code goes through explicit edits, verified by reading.
2. Every structural invariant the split broke now has a gate that fails
   with a message naming the wound class and the date.
3. A dead import is a lie about what a module needs — the gate treats it
   as a failure, re-exports must be consumed to exist.

## Release state

- All of the above is committed, 852 tests green, bench synced and
  running the audit-clean build (bench ring clean — one benign
  "HCS board link restored" line at restart).
- **b42 queue**: the restore fix (the split regression), the pill/chip
  consistency fix, this audit's cleanups. Ships when the owner calls
  it — no same-day release trains.
- **The live box (.20) runs b41 and must NOT be restarted until b42** —
  every restart before b42 resets modes + setpoints (wound #1). The
  owner's setpoints fell back to creation-time defaults in today's
  restart and need re-setting by hand (or by b42's restore from the
  saved states — note: b42 restores what b41 SAVED, which is the
  already-reset values; the dials must be re-set once regardless).
- Pending: the firmware_manager.py deep read — DONE, see below.

## firmware_manager.py — the deep read (2026-12-21, second pass)

The module manages the **HCS ESP boiler boards** (not TRVZB firmware —
the briefing corrected on arrival). Findings ranked; all four criticals
FIXED and gated the same day. 862 tests green.

### Critical — fixed + gated (`tests/test_firmware_audit_gates.py`)

| # | Finding | Fix |
|---|---------|-----|
| C1 | **False-success OTA race**: every flash spawned an 8-minute HTTP verifier; a re-flash left the OLD verifier alive, seeing the board at ITS target and flipping the NEW attempt to "done/100%" — a silent false success | generation counter on every attempt (`_ota_rt[...]["gen"]`); the verifier + the watchdog's before-fail probes bail when the node's generation moved on; the new trigger cancels the previous verifier task; the board-initiated attempts get their own generation |
| C2 | **Zombie manager**: a cold-boot MQTT race left the manager cached-but-never-started forever — empty device lists and, worse, the boiler backend's HTTP status poll silently disabled (its IP comes only from `mgr.devices`) | `async_setup_firmware_manager` restarts a cached manager whose `_unsub is None` (start is idempotent); warns by name |
| C3 | **Mid-flash prune**: DEVICE_TTL (600 s) < OTA_HARD_TIMEOUT (900 s) — a silent board at minute 11 was pruned with its attempt, watchdog and failure notification | `_prune_stale` never prunes a node with a live `_ota_rt` entry |
| C4 | **Phantom control state**: control/curve/settings writes to an OFFLINE board published into the void yet echoed into the local mirror — the panel showed state the board never received | all three write paths refuse with `{"ok": False, "error": "board is offline …"}`; the typed OTA password is still kept (local bookkeeping) |
| M6 | The routed WC-key error was unreachable (sat after the CONTROL_KEYS lookup) | moved before the lookup — callers get "use async_apply_wc_curve" |
| M1 | `_wipe_retained` logged success BEFORE the publish (fire-and-forget) | logs after; a failed wipe is no longer claimed done |
| M7 | `_board_admin_pw` was a CLASS-level dict (cross-instance leak) + silent save failures | instance dict in `__init__`; save failures warn |
| M10 | The cooldown probe's except path bypassed the cooldown and fired an update check | fails CLOSED: logs and stays quiet |
| H2(a) | `async_forget` left the retained `hcs/<node>/ota` blob — a ghost "downloading" replaying on reconnect | the ota topic joins the wipe list |

### Remaining queue (found, NOT yet fixed — next batch)

- **H1 — RESOLVED (owner decision, 2026-12-21): KEEP and DOCUMENT.** The
  fleet self-flash channel stays (the owner approved it explicitly).
  Shipped: the behavior is documented in `_async_write_latest_manifest`
  (owner-approved block), and the channel is now observable —
  `mirror_state()` (withheld flag, catalog age/size, the boards+versions
  the last manifest advertised) rides `get_status` as
  `firmware_mirror` for the panel.
- **H2(b)(c)**: the grace window replays retained `hcs/+/ota` (ghost
  attempts → ghost failure notifications); partial fix shipped (the
  forget wipe + per-attempt generations); the watchdog's display-only
  handling for board-initiated attempts is queued.
- **H3**: the flash WS command blocks minutes (catalog refresh + image
  download + ECDSA verify inline before the board is told anything).
- **M2** catalog fetch failure is invisible (debug-only) + two WS
  handlers can hang 20 s on it; **M3** full-body read before the 10 MB
  cap (OOM vector); **M4** mirror URL built from an arbitrary online
  board's IP; **M8** `_purge_mirror_pair` ignores instance MIRROR_DIR;
  **M9** on-loop hashing/ECDSA/stat/socket work; **M11** `async_stop`
  orphans the debounced check + verifiers + post-grace ping; **M12**
  retained cfg/ctl replays dropped during grace (cockpit starts empty).
- **Cleanup**: F1 dead bookkeeping (`STALE_AFTER`, `api_ota`,
  `last_ota_url`, `mirror_withheld` write-only); F2 16 function-local
  re-imports; F3 two version parsers (`_ver_tuple` vs
  update_checker.version_tuple); F5 MagicMock test shim in prod; F6
  "flashing" displayed as "rebooting"; F7 GET with a clearing side
  effect; F8 the SSRF docstring oversells the guard (any private-range
  IP passes — acceptable given MQTT privilege, but say so); F9 malformed
  MQTT payloads dropped silently; F10 `has_hcs` default-arg semantics.
- **Adjacent drift (flagged)**: `websocket_api.py:2633-2639`
  `ws_link_board`'s vol schema declares `entry_id` twice;
  `tests/test_ota_trigger.py` `_make_hass` is broken/dead scaffolding.

### Verdict honored

The mirror/crypto design and the watchdog are solid; the wounds were in
state ownership and lifecycle. The criticals' fix pattern (generation
tags + liveness gates + restart-on-zombie) matches the house rules:
every failure visible, cached values never impersonate live state.
