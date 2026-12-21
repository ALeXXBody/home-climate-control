def test_dbg3():
    from custom_components.home_climate_control.pressure_watch import evaluate_pressure
    # the leak test's exact data
    days = {f"2026-12-{d:02d}": 1.60 - 0.05 * (d - 1) for d in range(1, 11)}
    temps = {"2026-12-01": 20.0, "2026-12-08": 20.0,
             "2026-12-09": 20.0, "2026-12-10": 20.0, "2026-12-11": 20.0}
    out = evaluate_pressure(dict(days), latest=1.20, temps=dict(temps))
    print("DBG3 leak:", out["slow_loss"], out["floors_comparable"], out.get("compared_pair"))
    # the weather test's exact data
    days2 = {"2026-12-01": 1.60, "2026-12-02": 1.60, "2026-12-03": 1.60,
             "2026-12-04": 1.60, "2026-12-05": 1.60, "2026-12-06": 1.60,
             "2026-12-07": 1.60, "2026-12-08": 1.60,
             "2026-12-09": 1.20, "2026-12-10": 1.20, "2026-12-11": 1.20}
    temps2 = {"2026-12-01": 20.0, "2026-12-08": 20.0,
              "2026-12-09": 14.0, "2026-12-10": 14.0, "2026-12-11": 14.0}
    out2 = evaluate_pressure(dict(days2), latest=1.20, temps=dict(temps2))
    print("DBG3 weather:", out2["slow_loss"], out2["floors_comparable"], out2.get("compared_pair"))
