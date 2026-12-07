"""Route monitor — the room's expected trajectory vs its actual one.

The behaviour the app's own diagnosis produced by hand, now standing
watch on every room: does the room follow the route its learned dynamics
predict? When it leaves the route — a plateau below the dial, a rise far
slower than the room itself proved capable of, an overshoot the coast
explains — the monitor names the cause, shows the evidence, and offers
the rectification. Guidance first; the auto-apply toggle (per system,
off by default) applies only the actions marked safe to automate.

Signatures (each ranked against the room's own learned data):

- ``plateau``   — room sits below the dial, demand present, flat for
  ~45 min. Cause ranking: (1) boiler ceiling pinned (cold-day demand
  exceeds it), (2) the room's own TRV opening-degree throttle holding
  the valve down (the Master-Bedroom 53 % case — auto-fixable in
  bounded steps), (3) distribution (bleed/balance checklist).
- ``slow_rise`` — valve wide, room rising at a fraction of its own
  learned capability at similar demand. Points at capacity, not the
  boiler: air, balancing, undersizing.
- ``coast``     — room over the dial after close: the learned coast
  explains it and the early-stop is already handling it. Informational,
  so the panel never shows a lying "over target" without the why.

Pure logic — no Home Assistant imports — host-tested like coast.py.
"""

from __future__ import annotations

from collections import deque
from typing import Any

RING_S = 24 * 3600          # per-room trajectory ring: one day
PLATEAU_BELOW_C = 0.5       # at least this far under the dial
PLATEAU_FLAT_CPH = 0.05     # rise under this = flat
PLATEAU_MIN_S = 45 * 60     # flat this long with demand = plateau
DEMAND_VALVE_PCT = 20.0     # valve at least this open = demanding
CLEAR_MIN_S = 10 * 60       # condition gone this long = clear the card
COOLDOWN_S = 6 * 3600       # after clear, same card waits before refire

SLOW_VALVE_PCT = 60.0       # valve this wide = full demand
SLOW_MIN_S = 30 * 60        # wide open this long
SLOW_WINDOW_S = 20 * 60     # rise measured over this window
SLOW_FRAC = 0.5             # rise under half of own capability = off-route
CAP_MIN_CPH = 0.3           # capability below this proves nothing
CAP_MIN_SAMPLES = 12        # capability needs at least this many rises

COAST_INFO_DEG = 0.8        # learned coast worth explaining
OVER_C = 0.3                # room over the dial by this = overshoot
COAST_IDLE_MIN_S = 10 * 60  # over target + shut this long = explain it
SHUT_VALVE_PCT = 5.0        # valve this closed = shut

CAP_STEP_PCT = 5            # auto-fix: raise the throttle this much
CAP_MAX_PCT = 100           # never past fully open
AUTO_REAPPLY_S = 24 * 3600  # auto-fix at most once a day per room


def _f(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def rise_cph(
    ring: deque, now: float, window_s: float, min_valve: float = -1.0
) -> float | None:
    """°C/h over the oldest sample inside the window (valve-gated)."""
    base = None
    for ts, temp, _v in ring:
        if now - ts <= window_s and (min_valve < 0 or _v >= min_valve):
            base = (ts, temp)
            break
    if base is None or len(ring) == 0:
        return None
    ts0, t0 = base
    cur_ts, cur_t, _ = ring[-1]
    if cur_ts <= ts0 or now - ts0 < window_s * 0.5:
        return None  # not enough span yet
    if cur_t == t0:
        return 0.0
    return (cur_t - t0) / ((cur_ts - ts0) / 3600.0)


def capability_cph(ring: deque) -> float | None:
    """The room's own proven rise at near-full demand (90th pct of the
    day's valve-wide rises). None until enough rises exist: a fresh
    install reports learning, never a verdict from thin data."""
    pts = [(ts, t) for ts, t, v in ring if v >= SLOW_VALVE_PCT]
    rises: list[float] = []
    j = 0
    for i in range(len(pts)):
        if j < i:
            j = i
        while j < len(pts) and pts[j][0] - pts[i][0] < 15 * 60:
            j += 1
        k = j
        while k < len(pts) and pts[k][0] - pts[i][0] <= 60 * 60:
            span_h = (pts[k][0] - pts[i][0]) / 3600.0
            if span_h > 0:
                r = (pts[k][1] - pts[i][1]) / span_h
                if r > 0:  # declines at wide valve are not capability
                    rises.append(r)
            k += 1
    if len(rises) < CAP_MIN_SAMPLES:
        return None
    if pts[-1][0] - pts[0][0] < 6 * 3600:
        return None  # less than ~6 h of wide-open history: still learning
    rises.sort()
    cap = rises[int(len(rises) * 0.9)]
    if cap < CAP_MIN_CPH:
        return None  # a room this weak cannot be judged against itself
    return cap


class RouteMonitor:
    """One room's trajectory watch: feed it, get guidance cards."""

    def __init__(self, name: str = "") -> None:
        self.name = name
        self._ring: deque = deque()
        self._plateau_since: float | None = None
        self._idle_over_since: float | None = None
        self._travel_open: float | None = None
        self._travel_close: float | None = None
        self._flat_since: float | None = None
        self._wide_since: float | None = None
        self._active: dict[str, dict] = {}      # id -> card
        self._cooldown: dict[str, float] = {}   # id -> ts when refire ok
        self._last_auto: dict[str, float] = {}  # id -> ts of last auto-fix

    # ------------------------------------------------------------ persistence
    def to_state(self) -> dict:
        return {
            "version": 1,
            "ring": [(round(t, 1), round(v, 2), round(p, 1)) for t, v, p in self._ring],
            "last_auto": self._last_auto,
        }

    def from_state(self, data) -> None:
        try:
            ring = [
                (float(t), float(v), float(p))
                for t, v, p in (data or {}).get("ring", [])
            ]
        except (TypeError, ValueError):
            return
        self._ring.clear()
        self._ring.extend(ring[-1500:])
        la = (data or {}).get("last_auto")
        if isinstance(la, dict):
            self._last_auto = {str(k): float(v) for k, v in la.items()}

    # -------------------------------------------------------------- the feed
    def feed(
        self,
        now: float,
        *,
        temp: float | None,
        target: float | None,
        valve: float | None,
        heating: bool,
        force_demand: bool = False,
        travel_open: float | None = None,
        travel_close: float | None = None,
        outdoor: float | None = None,
        flow_pinned: bool = False,
        flow_cap: float | None = None,
        valve_cap: float | None = None,
        coast_deg: float = 0.0,
        early_stop_sp: float | None = None,
    ) -> list[dict]:
        """Advance the watch by one tick; return the cards to show."""
        if temp is not None:
            v = _f(valve)
            self._ring.append((now, float(temp), 0.0 if v is None else v))
            while self._ring and now - self._ring[0][0] > RING_S:
                self._ring.popleft()

        self._eval_plateau(
            now, temp, target, valve, heating, outdoor, flow_pinned,
            flow_cap, valve_cap, force_demand=force_demand,
        )
        self._eval_slow_rise(now, temp, target, valve, heating)
        self._eval_travel(now, travel_open, travel_close)
        self._eval_coast_idle(now, temp, target, valve, heating)
        self._eval_coast(now, temp, target, coast_deg, early_stop_sp)
        return list(self._active.values())

    # ------------------------------------------------------------- signatures
    def _eval_plateau(
        self, now, temp, target, valve, heating, outdoor, flow_pinned,
        flow_cap, valve_cap, force_demand: bool = False,
    ) -> None:
        below = (
            temp is not None and target is not None
            and (target - temp) >= PLATEAU_BELOW_C
        )
        # Mode-aware: in valve-direct rooms the TRV's hvac_action is
        # meaningless (HCC bypasses its brain) and the commanded position
        # can sit below the smart-mode threshold while the room starves —
        # the zone's own wants-heat verdict decides.
        demanding = (
            heating
            or (valve is not None and valve >= DEMAND_VALVE_PCT)
            or force_demand
        )
        rise = rise_cph(self._ring, now, 60 * 60) if temp is not None else None
        flat = rise is not None and rise <= PLATEAU_FLAT_CPH

        if below and demanding and flat:
            if self._plateau_since is None:
                self._plateau_since = now
            if now - self._plateau_since >= PLATEAU_MIN_S:
                if "plateau" not in self._active and self._cooldown_ok(
                    "plateau", now
                ):
                    self._fire_plateau(
                        now, temp, target, valve, rise, outdoor,
                        flow_pinned, flow_cap, valve_cap,
                    )
        elif self._plateau_since is not None and not (below and demanding):
            self._plateau_since = None
            self._clear("plateau", now)
        elif not flat and self._plateau_since is not None:
            # still below and demanding but rising again — the route
            # resumed; give the card a grace window before clearing
            if "plateau" in self._active and now - self._plateau_since > \
                    PLATEAU_MIN_S + CLEAR_MIN_S:
                self._plateau_since = None
                self._clear("plateau", now)

    def _fire_plateau(
        self, now, temp, target, valve, rise, outdoor, flow_pinned,
        flow_cap, valve_cap,
    ) -> None:
        mins = int((now - self._plateau_since) / 60)
        ev = {
            "room": self.name,
            "below_c": round(target - temp, 1),
            "rise_cph": round(rise, 2),
            "plateau_min": mins,
        }
        if outdoor is not None:
            ev["outdoor_c"] = round(outdoor, 1)
        # 1) house ceiling pinned: cold-day demand exceeds the ceiling
        if flow_pinned:
            self._active["plateau"] = {
                "id": "plateau_ceiling",
                "title": "Plateau below target — the boiler ceiling is the limiter",
                "detail": (
                    f"Room sits {target - temp:.1f} °C under the dial, flat "
                    f"for {mins} min, while flow is pinned at the ceiling "
                    f"({flow_cap:.0f} °C). Cold-day demand exceeds the "
                    "ceiling — raise it (Device tab → Re-test boiler ceiling) "
                    "or the rooms stay cold all day."
                ),
                "evidence": ev,
                "action": "retest_ceiling",
                "auto_ok": False,
                "since": now,
            }
            return
        # 2) the room's own opening-degree throttle (the 53 % case)
        if valve_cap is not None and valve is not None and (
            valve >= valve_cap - 5 and valve_cap < CAP_MAX_PCT - CAP_STEP_PCT
        ):
            self._active["plateau"] = {
                "id": "plateau_roomcap",
                "title": "Plateau below target — the room's own valve throttle",
                "detail": (
                    f"Valve held at {valve_cap:.0f} % while "
                    f"the room sits {target - temp:.1f} °C under the dial "
                    f"(flat {mins} min). The valve — not the boiler — is the "
                    "bottleneck. Raise it in small steps and watch the room."
                ),
                "evidence": dict(ev, valve_pct=round(valve, 1),
                                 valve_cap_pct=round(valve_cap, 1)),
                "action": "raise_valve_cap",
                "auto_ok": True,   # bounded +5 %/day, fully reversible
                "since": now,
            }
            return
        # 3) distribution: the heat is arriving but not landing
        self._active["plateau"] = {
            "id": "plateau_distribution",
            "title": "Plateau below target — the heat is not landing",
            "detail": (
                f"Room sits {target - temp:.1f} °C under the dial, flat for "
                f"{mins} min, with the boiler delivering and the valve free "
                "to open. Classic distribution causes, in order: air in the "
                "radiator, lockshield balancing, radiator undersized for "
                "today's outdoor temperature."
            ),
            "evidence": ev,
            "action": "bleed_check",
            "auto_ok": False,
            "since": now,
        }

    def _eval_slow_rise(self, now, temp, target, valve, heating) -> None:
        wide = valve is not None and valve >= SLOW_VALVE_PCT
        if wide and temp is not None and target is not None and (
            target - temp) >= PLATEAU_BELOW_C:
            if self._wide_since is None:
                self._wide_since = now
        elif not wide:
            self._wide_since = None
        if (
            self._wide_since is not None
            and now - self._wide_since >= SLOW_MIN_S
        ):
            rise = rise_cph(self._ring, now, SLOW_WINDOW_S, min_valve=SLOW_VALVE_PCT)
            cap = capability_cph(self._ring)
            if (
                rise is not None and cap is not None
                and rise < cap * SLOW_FRAC
                and "slow_rise" not in self._active
                and self._cooldown_ok("slow_rise", now)
            ):
                self._active["slow_rise"] = {
                    "id": "slow_rise",
                    "title": "Rising far slower than this room's own route",
                    "detail": (
                        f"Valve wide open {int((now - self._wide_since) / 60)} "
                        f"min, rising {rise:.2f} °C/h — the room itself has "
                        f"proven {cap:.2f} °C/h at similar demand. The route "
                        "expects the room to make up its gap; it isn't. Air "
                        "in the radiator, lockshield balance, or undersizing "
                        "for cold days — check in that order."
                    ),
                    "evidence": {
                        "room": self.name,
                        "rise_cph": round(rise, 2),
                        "capable_cph": round(cap, 2),
                    },
                    "action": "bleed_check",
                    "auto_ok": False,
                    "since": now,
                }
        elif "slow_rise" in self._active and not wide:
            self._clear("slow_rise", now)

    def _eval_travel(self, now, travel_open, travel_close) -> None:
        """THE TRVZB travel guard — BOTH endpoints tested, per the
        OFFICIAL Sonoff documentation (zigbee2mqtt TRVZB page, verbatim):
          opening degree: "If the opening degree is set to 100%, the
            valve is fully open when it is opened."
          closing degree: "If the closing degree is set to 100%, the
            valve is fully closed when it is closed."
        The factory default 100/100 is therefore the CORRECT full-travel
        setting: the valve opens fully and SHUTS fully. A low closing
        degree leaves the valve partially open when closed — the radiator
        keeps passing water forever (the live incident: closing stuck at
        0 = "fully opened when it is closed", rooms 2-4 °C above dial
        with "closed" valves). Auto-fixable: 100/100."""
        if travel_open is None and travel_close is None:
            return
        open_bad = travel_open is not None and travel_open < 95
        close_bad = travel_close is not None and travel_close < 95
        if not open_bad and not close_bad:
            if "travel" in self._active:
                self._clear("travel", now)
            return
        if "travel" in self._active or not self._cooldown_ok("travel", now):
            return
        if open_bad and close_bad:
            detail = (f"The valve's open endpoint is {travel_open:.0f}% and "
                      f"its closed endpoint {travel_close:.0f}% open — it can "
                      "neither heat the room properly nor shut it off.")
        elif open_bad:
            detail = (f"The valve opens at most {travel_open:.0f}% — the "
                      "room can be heated only partially on cold days.")
        else:
            detail = (f"The valve's closed endpoint is {travel_close:.0f}% "
                      "OPEN (Sonoff: closing 0 = 'fully opened when it is "
                      "closed') — the radiator keeps passing water even "
                      "when the TRV closes it.")
        self._active["travel"] = {
            "id": "travel",
            "title": "The TRV's valve travel is restricted",
            "detail": detail + (
                " Full travel (opening 100, closing 0) is the correct "
                "setting for a HCC-controlled room: the app modulates the "
                "setpoint and the valve follows with its whole range."),
            "evidence": {
                "room": self.name,
                "opening_limit": None if travel_open is None else round(travel_open, 1),
                "closing_limit": None if travel_close is None else round(travel_close, 1),
            },
            "action": "full_travel",
            # full travel per the official docs = BOTH endpoints 100
            # (open fully when opening, close fully when closing)
            "auto_ok": True,
            "since": now,
        }

    def _eval_coast_idle(self, now, temp, target, valve, heating) -> None:
        """Over target + valve shut + no demand: the room is coasting
        down on heat that is ALREADY in it — the one state the owner
        kept asking about ('why is it not dropping?!'). Explain it, log
        it, and stand down: there is nothing to act on."""
        over = (
            temp is not None and target is not None
            and temp > target + OVER_C
        )
        shut = valve is not None and valve <= SHUT_VALVE_PCT
        if over and shut and not heating:
            if self._idle_over_since is None:
                self._idle_over_since = now
            if (
                now - self._idle_over_since >= COAST_IDLE_MIN_S
                and "coast_idle" not in self._active
                and self._cooldown_ok("coast_idle", now)
                and "coast" not in self._active   # the learned version wins
            ):
                mins = int((now - self._idle_over_since) / 60)
                self._active["coast_idle"] = {
                    "id": "coast_idle",
                    "title": "Over target — the valve is shut, the room is coasting down",
                    "detail": (
                        f"Over the dial for {mins} min with the valve shut "
                        "and no demand: the heat is ALREADY in the room — "
                        "the radiator mass keeps radiating and the "
                        "temperature decays on its own. Nothing to act "
                        "on. The early-stop prevents the next overshoot "
                        "once the room's coast is learned."
                    ),
                    "evidence": {
                        "room": self.name,
                        "over_c": round(temp - target, 1),
                        "valve_pct": round(valve, 1),
                    },
                    "action": "none",
                    "auto_ok": False,
                    "since": now,
                }
        elif "coast_idle" in self._active and (
                not over or not shut or heating):
            self._idle_over_since = None
            self._clear("coast_idle", now)
        elif not (over and shut and not heating):
            self._idle_over_since = None

    def _eval_coast(self, now, temp, target, coast_deg, early_stop_sp) -> None:
        over = (
            temp is not None and target is not None and temp > target + OVER_C
        )
        if over and coast_deg >= COAST_INFO_DEG:
            sp = f" — early-stop closes at {early_stop_sp:.1f} °C" \
                if early_stop_sp is not None else ""
            card = self._active.get("coast")
            if card is None and self._cooldown_ok("coast", now):
                self._active["coast"] = {
                    "id": "coast",
                    "title": f"Over target — the post-close coast explains it",
                    "detail": (
                        f"This room coasts +{coast_deg:.1f} °C after the "
                        f"valve closes{sp}. The early-stop push is active, "
                        "so the room should land on the dial as the coast "
                        "decays — watch the next cycle before intervening."
                    ),
                    "evidence": {
                        "room": self.name,
                        "coast_deg": round(coast_deg, 2),
                        "early_stop_sp": early_stop_sp,
                    },
                    "action": "none",
                    "auto_ok": False,
                    "since": now,
                }
            elif card is not None:
                card["detail"] = (
                    f"This room coasts +{coast_deg:.1f} °C after the "
                    f"valve closes{sp}. The early-stop push is active, so "
                    "the room should land on the dial as the coast decays "
                    "— watch the next cycle before intervening."
                )
        elif "coast" in self._active and (not over or coast_deg < COAST_INFO_DEG):
            self._clear("coast", now)

    # ------------------------------------------------------------- lifecycle
    def _cooldown_ok(self, key: str, now: float) -> bool:
        return now >= self._cooldown.get(key, 0.0)

    def _clear(self, key: str, now: float) -> None:
        if self._active.pop(key, None) is not None:
            self._cooldown[key] = now + COOLDOWN_S

    def auto_due(self, key: str, now: float) -> bool:
        """True when the auto-apply toggle may fire this fix again."""
        last = self._last_auto.get(key)
        return last is None or now - last >= AUTO_REAPPLY_S

    def mark_auto(self, key: str, now: float) -> None:
        self._last_auto[key] = now
