def test_dbg_pw():
    from custom_components.home_climate_control.pressure_watch import evaluate_pressure
    days = {f"2026-12-{d:02d}": 1.60 - 0.05 * (d - 1) for d in range(1, 11)}
    temps = {"2026-12-01": 20.0, "2026-12-08": 20.0,
             "2026-12-09": 20.0, "2026-12-10": 20.0, "2026-12-11": 20.0}
    out = evaluate_pressure(dict(days), latest=1.20, temps=dict(temps))
    print("DBG out:", {k: v for k, v in out.items()})
    print("DBG keys[-1]:", sorted(days)[-1], "temps.get:", temps.get(sorted(days)[-1]))
