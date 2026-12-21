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
- Pending: the firmware_manager.py deep read (running separately) —
  findings land in the next revision of this document.
