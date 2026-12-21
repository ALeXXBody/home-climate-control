"""The shared helpers for the zone modules (the split of zone.py)."""


def _f_attr(x, dflt):
    try:
        return float(x) if x is not None else dflt
    except (TypeError, ValueError):
        return dflt
