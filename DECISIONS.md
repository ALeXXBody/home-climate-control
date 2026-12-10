# Home Climate Control — decisions log

Decisions that change the UI/behavior contract, so they are never
re-litigated by accident and never forgotten.

## Footer

| date | decision | status |
|---|---|---|
| 2026-12-08 (earlier) | No version number in the footer; the version reported from HA's loader only | superseded |
| 2026-12-09 | **Show the running version in the footer** (`v` + HA's loader value) | live since the next beta after b37 |
| 2026-12-09 (later) | **"HA up N min" stays for now** — useful for debugging — **but will be REMOVED in the future** (the owner's call, when they say) | pending removal |

## Naming

| date | decision | status |
|---|---|---|
| 2026-12-09 | The fault-finding senses (seep detector, landing watch, TRV-down, travel guard, silent-TRV…) unify under **HeatAngel** — the owner's vision: HeatAngel sees everything | frame accepted; the UI branding pending |
