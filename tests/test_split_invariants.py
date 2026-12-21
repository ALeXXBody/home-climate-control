"""THE SPLIT INVARIANTS — the structural gates for the 2026-12-21 zone.py
split (zone.py + the three mixins + _fattr.py).

The split's two shipped wounds were both INVISIBLE to behavior tests
until they fired in the field:
  1. RestoreEntity dropped from the bases (restarts reset every room) —
     gated separately in test_restore_entity_gate.py;
  2. the helper consolidation never completed: every module kept a full
     copy of the import block and of the schedule-helper functions, and
     the dead imports actively MISLED the first investigation (the
     RestoreEntity import existed — unused — while the base was gone).

These gates pin the invariants so neither class can return:
  * no attribute collisions across the mixin classes (MRO shadowing);
  * each helper defined in exactly ONE module;
  * no dead imports in the five split modules (the breadcrumb trap).
"""
import ast
import os

from custom_components.home_climate_control._fattr import (
    DAYS_PER_WEEK,
    SCHEDULE_TEMP_MAX,
    SCHEDULE_TEMP_MIN,
    _as_list,
    _f_attr,
    _in_window,
    _now_minutes,
    _parse_hhmm,
    schedule_overlaps,
    validate_zone_schedule,
)
from custom_components.home_climate_control.zone import ZoneClimateEntity
from custom_components.home_climate_control.zone_schedule import ZoneScheduleMixin
from custom_components.home_climate_control.zone_sensors import ZoneSensorMixin
from custom_components.home_climate_control.zone_valve import ZoneValveMixin

ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "custom_components", "home_climate_control")
SPLIT_MODULES = ["zone.py", "zone_valve.py", "zone_schedule.py",
                 "zone_sensors.py", "_fattr.py"]


def _vars_of(cls):
    """The class's OWN names (not inherited)."""
    return {k for k in vars(cls).keys() if not k.startswith("__")}


def test_no_attribute_collisions_across_the_mixins():
    """A name defined by two mixins means the MRO silently picks the
    front one — a behavior change vs the monolith where one def existed.
    The class-attrs-lost incident class, gated structurally."""
    parts = [ZoneValveMixin, ZoneScheduleMixin, ZoneSensorMixin]
    for i, a in enumerate(parts):
        for b in parts[i + 1:]:
            shared = _vars_of(a) & _vars_of(b)
            assert not shared, (
                f"{a.__name__} and {b.__name__} both define {sorted(shared)} "
                "— the front mixin silently shadows the back one (MRO)"
            )


def test_no_collision_between_the_core_and_the_mixins():
    core = _vars_of(ZoneClimateEntity)
    for mixin in (ZoneValveMixin, ZoneScheduleMixin, ZoneSensorMixin):
        shared = core & _vars_of(mixin)
        assert not shared, (
            f"ZoneClimateEntity and {mixin.__name__} both define "
            f"{sorted(shared)}"
        )


def test_each_helper_is_defined_in_exactly_one_module():
    """The consolidation wound: _f_attr and the schedule helpers existed
    as identical copies in four modules. Any local re-definition is a
    future drift trap — the copies WILL diverge silently."""
    guarded = ["_f_attr", "_as_list", "_parse_hhmm", "validate_zone_schedule",
               "schedule_overlaps", "_now_minutes", "_in_window"]
    for name in guarded:
        homes = []
        for fname in SPLIT_MODULES:
            src = open(os.path.join(ROOT, fname)).read()
            tree = ast.parse(src)
            for node in tree.body:
                if isinstance(node, ast.FunctionDef) and node.name == name:
                    homes.append(fname)
                if isinstance(node, ast.Assign):
                    for t in node.targets:
                        if isinstance(t, ast.Name) and t.id == name:
                            homes.append(fname)
        assert homes == ["_fattr.py"], (
            f"{name} defined in {homes} — the single home is _fattr.py "
            "(the 2026-12-21 consolidation wound)"
        )


def test_no_dead_imports_in_the_split_modules():
    """Every imported name must be used — except the declared re-exports,
    which must then be imported by a real consumer (a positive contract,
    not a silent whitelist). The split's full-copy import blocks made the
    first RestoreEntity investigation MISLEAD itself: the import was
    there, the base was not."""
    # zone.py re-exports the schedule API for websocket_api/__init__/tests
    REEXPORTS = {"zone.py": {"schedule_overlaps", "validate_zone_schedule"}}
    reexport_users = {}  # name -> consumers that import it from its home
    for fname in SPLIT_MODULES:
        src = open(os.path.join(ROOT, fname)).read()
        tree = ast.parse(src)
        used = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                used.add(node.id)
            elif isinstance(node, ast.Attribute):
                used.add(node.attr)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                used.add(node.value)  # quoted annotations / dispatch strings
        for node in tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for a in node.names:
                    nm = (a.asname or a.name).split(".")[0]
                    if nm == "annotations":  # from __future__ — load-bearing
                        continue
                    if nm in REEXPORTS.get(fname, set()):
                        continue  # checked below by the consumer contract
                    assert nm in used, (
                        f"{fname}: dead import {nm} — the split's copy-paste "
                        "import blocks hid exactly this class of lie"
                    )
    # the re-export contract: each declared re-export must have a consumer
    pkg = ROOT
    for f2 in sorted(os.listdir(pkg)):
        if not f2.endswith(".py") or f2 in SPLIT_MODULES:
            continue
        t2 = ast.parse(open(os.path.join(pkg, f2)).read())
        for node in ast.walk(t2):
            if isinstance(node, ast.ImportFrom) and node.module in ("zone", ".zone"):
                for a in node.names:
                    nm = a.name
                    if nm in REEXPORTS.get("zone.py", set()):
                        reexport_users[nm] = reexport_users.get(nm, 0) + 1
    for nm in REEXPORTS["zone.py"]:
        assert reexport_users.get(nm, 0) > 0, (
            f"zone.py re-exports {nm} but NO consumer imports it from zone "
            "— remove the re-export or fix the consumer's import"
        )


def test_the_shared_helpers_behave():
    """The single-homed helpers keep their contract (the copies that were
    deleted were verified byte-identical before removal)."""
    assert _as_list("a b") == ["a b"]
    assert _as_list(None) == []
    assert _parse_hhmm("07:30") == 450
    assert _parse_hhmm("25:00") is None
    assert validate_zone_schedule("garbage") == []
    assert validate_zone_schedule(
        [{"days": [0, 1], "start": "07:00", "end": "22:00", "temp": 21.5}]
    ) == [{"days": [0, 1], "start": "07:00", "end": "22:00", "temp": 21.5}]
    assert schedule_overlaps([{"days": [0], "start": "07:00", "end": "09:00"},
                              {"days": [0], "start": "08:00", "end": "10:00"}])
    assert not schedule_overlaps([{"days": [0], "start": "07:00", "end": "09:00"},
                                  {"days": [1], "start": "08:00", "end": "10:00"}])
    minutes, weekday = _now_minutes(__import__("datetime").datetime(2026, 12, 21, 14, 30))
    assert (minutes, weekday) == (870, 0)  # a Monday 14:30
    assert _in_window({"days": [0], "start": "07:00", "end": "22:00"}, 800, 0)
    assert _f_attr("3.5", 0.0) == 3.5 and _f_attr(None, 4.0) == 4.0
    assert DAYS_PER_WEEK == 7 and SCHEDULE_TEMP_MIN == 5.0 and SCHEDULE_TEMP_MAX == 30.0
