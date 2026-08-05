"""Flattens whatever indicator values a firing strategy already computed
(app/strategy/indicators.py) into a plain {name: value} dict, for storage as
Position.entry_context. Deliberately does not compute anything new — it only
reads what IndicatorEngine already produced for that strategy's own
required_indicators, so the learning subsystem never duplicates the
indicator pipeline.
"""

from __future__ import annotations

import math
from dataclasses import fields, is_dataclass


def serialize_indicators(snapshot) -> dict:
    """snapshot is a MarketSnapshot (app/strategy/base.py); its .indicators
    dict maps IndicatorSpec -> whatever that indicator's compute function
    returned (a Series, a tuple of Series, or a list of small dataclasses
    like SupertrendValue/PivotLevels — see app/strategy/indicators.py)."""
    result: dict = {}
    for spec, value in snapshot.indicators.items():
        _flatten(spec.name, value, result)
    return result


def _flatten(name: str, value, out: dict) -> None:
    if value is None:
        return
    if isinstance(value, tuple):
        for i, item in enumerate(value):
            _flatten(f"{name}_{i}", item, out)
        return
    if isinstance(value, list):
        latest = value[-1] if value else None
        if latest is None:
            return
        if is_dataclass(latest):
            for field in fields(latest):
                out[f"{name}_{field.name}"] = _scalar(getattr(latest, field.name))
            return
        out[name] = _scalar(latest)
        return
    out[name] = _scalar(value)


def _scalar(value):
    if isinstance(value, bool) or isinstance(value, str):
        return value
    try:
        as_float = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(as_float) else as_float
