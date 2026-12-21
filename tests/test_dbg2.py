def test_dbg2():
    from custom_components.home_climate_control.pressure_watch import evaluate_pressure
    days = {"2026-12-01": 1.50, "2026-12-02": 1.50, "2026-12-03": 1.50,
            "2026-12-04": 1.50, "2026-12-05": 1.90, "2026-12-06": 1.90,
            "2026-12-07": 1.90}
    temps = {"2026-12-01": 18.0, "2026-12-04": 18.0,
             "2026-12-05": 26.0, "2026-12-06": 26.0, "2026-12-07": 26.0}
    out = evaluate_pressure(dict(days), latest=1.90, temps=dict(temps))
    print("DBG2:", {k: v for k, v in out.items() if k != "days"})
