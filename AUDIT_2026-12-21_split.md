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

### H1 + the remaining queue — ALL RESOLVED (the owner's "do them all")

- **H1 — RESOLVED (owner decision, 2026-12-21): KEEP and DOCUMENT.** The
  fleet self-flash channel stays. Shipped: the behavior documented in
  `_async_write_latest_manifest` (owner-approved block) and made
  observable — `mirror_state()` (withheld, catalog age/size/error, the
  boards+versions the last manifest advertised) rides `get_status` as
  `firmware_mirror`.
- **H2(b)(c)**: grace now DROPS retained `hcs/+/ota` replays; entries
  created by a board-published payload (nobody started an attempt) are
  stamped `board_initiated` — display-only: the watchdog never fails
  them and never notifies from them, and they expire quietly at the
  hard timeout instead of pinning the node forever.
- **H3**: the device check runs FIRST (a typo'd node id no longer pays
  the download); mirror-first: a pair the manifest already placed and
  proved is re-proven LOCALLY (catalog sha256 + pinned ECDSA over the
  exact disk bytes) in milliseconds — only an absent/stale pair
  downloads. `test_stateless_every_flash_redownloads` rewritten to pin
  the new contract + a new test pins that a STALE pair still
  re-downloads (the staleness concern of the old stateless design is
  answered: reality is checked every flash; only the transfer is
  skipped).
- **M2**: catalog fetch failures are visible (`catalog_error` rides
  `mirror_state`); the two poll handlers use `refresh_catalog_soon()`
  (background when the TTL expired) and never stall 20 s inline; the
  explicit check-updates keeps `force=True`.
- **M3**: the cap applies BEFORE materialization — content-length
  check + streamed `iter_chunked` read with a running cap.
- **M4**: the mirror URL is built from the TARGET board's interface
  (falling back to any online board only when the target has none);
  the silent lan-url fallback now warns.
- **M8**: `_purge_mirror_pair` is an instance method on `self.MIRROR_DIR`
  (the class-attr version would unlink real firmware files under the
  instance-shadow test convention).
- **M9**: the ECDSA proof runs via `_async_blocking`; the sha256 fail-fast
  stays on-loop (cheap, and it preserves the old fail-before-sig order).
- **M11**: `async_stop` cancels the debounced check, the OTA verifiers
  and the post-grace ping; in-flight attempts read "integration
  reloaded during the update" (the old text blamed HA restarts).
- **M12**: retained cfg/ctl replays that arrive BEFORE discovery creates
  the device are buffered (`_early_mirror`) and applied at discovery —
  the controls cockpit starts with the board's real state.
- **Cleanup (F1–F10, all done)**: dead bookkeeping deleted
  (`STALE_AFTER`, `api_ota`, `last_ota_url` — the panel used none);
  16 function-local re-imports removed (module top already imports
  them); `_ver_tuple` deleted — ONE parser house-wide
  (update_checker.version_tuple, aliased at the manifest ranking);
  the `_async_blocking` MagicMock shim removed from prod — the F5
  contract is now "a test hass double must provide a real-shaped job",
  fixtures migrated, the pinning test rewritten; "flashing" maps to
  "downloading" (the board's write phase is a progress phase — it kept
  showing "rebooting" for the whole 2-minute write) while "done" still
  maps to "rebooting" (load-bearing for the watchdog's active set);
  the ot-log GET-clear documented as board-side contract (the panel
  only clears on an explicit button); the `_safe_device_host` docstring
  states its honest scope (any private-range IP passes — accepted
  because MQTT access is already privileged); malformed MQTT payloads
  warn by topic in all four parse sites; the `has_hcs` semantics are
  explicit (a legacy entry missing the backend key still counts as HCS).
- **Adjacent drift (fixed)**: `ws_link_board`'s vol schema declared
  `entry_id` twice (which one won was vol-implementation-dependent) —
  declared once; `tests/test_ota_trigger.py`'s dead `_make_hass`
  scaffolding documented as dead.

### Verdict honored

The mirror/crypto design and the watchdog are solid; the wounds were in
state ownership and lifecycle. The criticals' fix pattern (generation
tags + liveness gates + restart-on-zombie) matches the house rules:
every failure visible, cached values never impersonate live state.

## RE-AUDIT (second pass, same day) — verify the fixes, hunt the fixes

The owner ordered a repeat. Method: the full mechanical battery re-run on
the current tree + targeted self-probes of every judgment call in the
fix batches + deep reads of the two giants never audited (central.py,
websocket_api.py — reviewers running in parallel, findings below).

### Mechanical battery — clean, with intentional deltas

- Surface diff vs `c07e08d`: the ONLY deltas are the deliberate ones
  (`humidity_sensor_entity` removed as dead; `_aio` — a dead module
  alias — gone with the import prune; `schedule_overlaps` flagged by the
  raw scan but gate-enforced as a consumed re-export).
- No duplicate defs, no duplicate class attrs, no new ghost reads, the
  RestoreEntity bases hold, consumer imports all resolve, the consumer
  getattr closure is clean.
- Swallow census: **zero broad `except Exception: pass`** in the whole
  package (187 broad handlers, all logging/handling).
- Package-wide dead imports: none outside the gate-enforced re-export.
- The split-invariants gates, the RestoreEntity gate and the firmware
  audit gates all pass (864 tests green).

## RE-AUDIT pass 2 — the two never-audited giants (both reviewers delivered)

### websocket_api.py (3,260 lines, 38 commands)

**Auth verified clean**: every mutating command carries require_admin in
the canonical order; the token is never echoed; the GitHub token never
re-enters payloads.

| # | Finding | Fix |
|---|---------|-----|
| H1 | **My own morning fix reintroduced a documented hazard**: the status poll's `valve_want_pct()` chain reached `_update_preheat()` — arming/disarming preheat AND pushing TRV setpoints from the poll path, outside the tick (polls fire every 300 ms–2 s) | `from_tick` threads down the four-call chain; the WS path is a PURE read (the tick owns the state; the display reads tick-maintained state, computed fresh) |
| H2 | **`add_zone` rejected `setpoint`** — voluptuous PREVENT_EXTRA killed the New Room dialog whenever a target was set (the rename sibling declared it; drift) | the schema declares `setpoint` |
| H3 | **`train_now` reported ok on no-op paths** (already training / no data dir) | `force_train()` returns the reason; the handler sends a typed `train_skipped` error |
| M1 | 8 log-less broad swallows — worst: a failed balance-store migration load **silently orphaned a room's history** | the migration load warns; the rest debug |
| M2 | ONE zone raising killed the whole status (panel: "Reconnecting…") | the failing row degrades to a minimal honest row (`status_error: true`), the failure named |
| M3 | meter comparison paired the viewed hub's meter against the FIRST hub's stats + another hub's calibration | stats + calibration scoped to `entry_id` |
| M4 | ending a holiday ignored the hub selector (ended the demo hub too) | both branches filter by `entry_id` |
| M5 | removing a room purged its learning on EVERY hub | scoped to the owning entry |
| dead | **the forecast hourly fallback was a dead branch** (`d.get("hi")` — no source has `hi` at that point) → daily-only integrations always got an empty curve | uses `temperature`; the duplicate-if + redeclare residue removed |
| LOWs | dead `Optional("id")` in set_options (HA pre-validates id); the floor-less error text; the version-refresh ran the executor every poll WITH a MagicMock isinstance (F5's pattern again) → TTL-cached (5 min) + mock-awareness gone; the envelope test migrated to mirror HA's merged schema | done |

### central.py (1,909 lines — the engine)

No criticals; the reviewer's verdict was "block" on three HIGHs, all fixed:

| # | Finding | Fix |
|---|---------|-----|
| H1 | **4 broad silent swallows** — worst: a failed DHW scan silently turned the DHW gate OFF (condense_pull would then act on the plate-exchanger return and shave the flow — the exact wrong-action the gate exists for); also the TRV-internal read, the learner shadow, the backend diagnostics | warning (DHW) / debug ×3 |
| H2 | **Stop/reload race**: a tick that entered before `async_stop` could still command the boiler after the stop sent CH off (the code's own comment claimed this was closed) | `_stopping` re-checked before EVERY backend write |
| H3 | **One zone exception killed the whole tick** — CH/flow/health/dispatch froze for ALL rooms; the ring deaf (the snapshot, dispatch conditions and balance.sample ran unguarded) | the snapshot is per-zone guarded: the failing room drops out for the tick and the failure lands in HeatAngel BY NAME |
| M | stale zone names during a CycleGuard rest (cached posing as live); the valve-cap write reported success with `blocking=False` + stamped the cooldown anyway (now awaits, stamps only after, failure warns + ring, cooldown NOT armed → retry); the calibration session armed BEFORE the boost write (failed write = stuck session → rolled back + re-raised); the floor-room deficit pinned the house at full flow (excluded, mirroring the curve/PID/trim); the failsafe scan degraded silently; 2 narrow passes logged; the audit watch never closed (self-expires at 48 h); the curve ring stored the wind-trimmed/fallback outdoor as the reading (`_raw_outdoor` + `wind_trim_c` now stored separately); the flowcap window could sample a stale condense flag (`_condense_fresh` per-tick marker) | all done |
| LOW | the falsy-zero temperature reads (a genuine **0.0 °C** room read as missing — explicit None checks ×4); double `valve_direct_active()` calls → once; `curve_data` lets a window-open room set the reference line (paused check added); dead `estimated_gas_percent` + `ha_log_clear` deleted; the 45-vs-50 °C comment drift → const; the hardcoded "1.5.33" → `RETEST_MIN_VERSION` in const; the dead `or self._ch_on` / no-op max / `+0.0` cleaned | done |

**Zone-surface verification**: the reviewer cross-checked all ~45 zone
attribute/method accesses against the mixin union — **no unresolved
name found** (the `_trv_closing_limit` class is clean in this file).

### Deliberately NOT changed (documented)

- **L7** (demo-room photo hash varies per process) — demo-only cosmetic.
- **L8** (non-admin `get_status`/`list_devices` expose board IPs +
  mirrors) — the credentials never leak (verified); the panel is
  owner-only in this house. If the sidebar ever gains other users, gate
  the devices block.
- **L9** (a half-applied holiday when one zone's start raises) — the
  panel sees the error; making holiday transactional is a bigger change
  with no field evidence of harm.

**864 tests green.** Bench synced and restarted on the build — ring clean.

### Wounds found IN the fix batches — fixed same pass (pass 1 of the re-audit)

1. **Board-initiated expiry left a lying card** (my own H2c fix): the
   quiet expiry popped the attempt but left the card showing the last
   board-published state — "downloading" forever after a board died
   mid-self-flash. The expiry now also resets `ota_state`/`progress`
   (honest unknown); fresh progress re-creates the entry.
2. **Unbounded `_early_mirror`** (my own M12 fix): buffers for nodes
   that never announce discovery were only evicted with their device —
   never-discovered nodes pinned memory forever. Capped at 32 nodes,
   oldest evicted (gated by a test).
3. **Panel result-checks (defensive, not a bug)**: the audit had
   claimed "the panel renders ok:False" — TRUE, but only because the
   WS handlers convert refusals to `send_error` (exceptions). The
   panel's own result-checking was absent: `_sendCtl`, the WC apply,
   `set_device_settings` and `flash_device` now ALSO check
   `res.ok === false` and surface the refusal text — belt-and-braces
   against any future handler that forgets the send_error convention;
   the settings draft is kept on refusal instead of claiming "Settings
   sent".
