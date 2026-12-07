# v2 feature plan

Redesign is complete (all surfaces in the glasshouse language). This
document tracks the v2 functional programme: what each feature is, why,
and where it stands. Statuses: `planned → mocked → building → shipped`.

| # | Feature | Kind | Status | Notes |
|---|---------|------|--------|-------|
| 1 | Holiday / away mode with return planning — "away until Sun 18:00", pre-heat before return | backend + panel | planned | builds on optimal-start (preheat.py); house-wide override with return time |
| 2 | Timed boost per room — "boost 1 h, then back to schedule" | backend + panel | **shipped** | backend timer survives browser close; verified live start/stop/revert |
| 3 | Schedule visual editor — 24 h timeline bar, live redraw, copy between rooms | panel | **shipped** | timeline paints from the draft and refreshes each second; copy verified end-to-end |
| 4 | Cost forecast & savings proof — projected month-end cost, last-month compare, € saved by tuning | panel | planned | stats store already holds daily gas + price |
| 5 | Tariff-aware gas price — day/night bands (wrap allowed), flat price fallback | backend + panel | **shipped** | gasmeter integrates per-band cost; the Gas metering card edits the bands |
| 6 | Boiler wellbeing panel — flame-on histogram, modulation, short-cycle detection + advice | backend + panel | planned | cycleguard + datalogger already produce the signals |
| 7 | Proactive warnings — window open >30 min, TRV battery <20 %, sensor offline >10 min → HA notifications | backend + panel | **shipped** | warnings.py on the control tick, 6 h cooldown, auto-clear; toggle in the Policy Desk + the Rooms alerts row |
| 8 | The learner's story — coefficient-over-time chart + adjustment log | backend + panel | **shipped** | history persisted in the tuner store; chart + log in the coefficient card |
| 9 | Data export — CSV of daily statistics rows | panel | **shipped** | verified: 32-row CSV downloaded from the bench |
| 10 | Assist intents — "set the living room to 22" | config | **shipped (verified)** | the zone climate entities already carry the right traits — voice works natively; verified live end-to-end |
| — | Sonoff TRV + external temperature sensor | backend | **shipped** | continuous local-calibration offset: the TRV tracks the room sensor |

## Rules carried from the ledger

- Visualise before building: every UI feature lands as a mock first.
- Rooms-page layout rules apply to any touch there.
- Never name SAT, Better Thermostat, Versatile Thermostat or OTGW-firmware
  in any public document, page, release note or code.
- Releases only when the owner says so.

| 11 | Weather-tagged learning — warm-rate samples carry their conditions (outdoor, flow setpoint); the setback depth uses condition-matched samples | backend | **shipped** | Gaussian condition-match, 60 d sample life; the learning tracks the changing world |
| 12 | Week forecast on the boiler card — the week ahead outdoor curve + seven day cards, curve coloured by temperature | backend + panel | **shipped** | get_forecast verb: configured weather entity from setup (config flow / options / Policy Desk), auto-discovery fallback; demo backend synthesizes a week. Verified live on the bench |
| 13 | Per-room device tracking — warning triangle on rooms whose linked devices have problems; hover lists them, click opens the devices-&-links card | backend + panel | **shipped** | zones expose linked_devices with live states; badge lives on the card wrapper (glow clipping untouched); room card layout unchanged |

## Open items — firmware update UX (noted 2026-12-07)

1. **The HCC app shows no firmware-update message.** With release
   `v2.0.0b5` published on GitHub (full release, 16 signed assets) and
   "Check updates" clicked in the panel, the board card still reads
   "UP TO DATE · v2.0.0b4" — no pill, no banner, no card anywhere in
   the app announces the update. The only update message the user sees
   comes from Home Assistant itself (its own update surface), not from
   the Home Climate app. Expected: the app's System page announces
   "v2.0.0b5 available" on the board card (and/or a header pill) once
   the checker has seen the release.
2. **The board's own webpage shows no update-available message.** The
   device UI (System tab) has OTA controls but never indicates that a
   newer release exists; the board's 6-hour pull is silent. Expected:
   the status page shows an "update available" line (version +
   date), with the existing flash-from-URL path beneath it.

Diagnosis so far: the checker's GitHub fetch works (API reachable,
release visible, draft/prerelease both false) — the break is between
the fetched release list and the per-device `update_info` the panel
renders, or in the version comparison. Not yet root-caused.
