# POSTMORTEM — the seep detector's outdoor reference was None on the live box

**Date:** 2026-12-09 · **The bet:** LOST (term 4) · **Found by:** the 24h
settlement protocol, reading the ring

## What was promised
The fallback-k physics conviction: a satisfied room that climbs while it
owes k × (indoor − outdoor) of decay gets convicted, with the outdoor
value IN the verdict line.

## What happened
The Master Bedroom climbed (21.88 → 22.08, satisfied, the circuit hot)
for the entire evening. Zero `unexplained heat` lines. Zero fault-finder
failure lines either — a silent miss.

## The root cause chain
1. The seep watch receives its outdoor reference from
   `controller.outdoor_temp` — **the app's configured outdoor sensor**.
2. The owner's house gets its outdoor temperature from the **HCS board's
   OpenTherm sensor** — no app outdoor sensor is configured →
   `outdoor_temp` is **None** on the live box.
3. With `outdoor=None` the physics reference cannot compute → the
   detector falls back to the legacy rule (an outright ≥0.5 K rise) →
   the slow seep (+0.2–0.3 K/h) never crosses it.
4. Why the tests never caught it: every seep test passes the outdoor
   explicitly. The wiring question — *"what if outdoor_temp is None on
   the real box?"* — was never asked. The field answered it first.

## The fix direction (bench-first)
The outdoor reference must fall back to the **backend's OpenTherm
outdoor sensor** (the board reports it — the panel displays it) when the
app's sensor is not configured. The wiring repro runs on the bench
(the bench has no outdoor sensor either — the None path reproduces
exactly), then the field verdict re-runs on the next climb window.

## The meta-failure
The bet's terms were written hours after the feature shipped. The
detector lost within its first evening — on a wiring assumption, in a
house whose outdoor sensor was visible in the panel the whole time.
