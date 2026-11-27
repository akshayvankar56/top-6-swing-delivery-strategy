"""Deterministic fictional candles for UI and tests. No real market data."""
from __future__ import annotations

import math
from datetime import datetime, timedelta
from .core import Candle, IST

SYMBOLS = ("DEMO-ALPHA", "DEMO-BETA", "DEMO-GAMMA", "DEMO-DELTA", "DEMO-EPSILON", "DEMO-ZETA")


def candles(symbol: str, count: int = 320) -> list[Candle]:
    if symbol not in SYMBOLS:
        raise ValueError("unknown demo symbol")
    offset = SYMBOLS.index(symbol)
    end = datetime(2026, 11, 27, 15, 30, tzinfo=IST)
    result = []
    price = 125 + offset * 36
    day = end - timedelta(days=count * 1.5)
    while len(result) < count:
        if day.weekday() < 5:
            n = len(result)
            drift = .001 + .008 * math.sin(n * .27 + offset) + (.02 if n % (28 + offset) == 0 else 0)
            opening = price
            closing = max(10, opening * (1 + drift))
            high = max(opening, closing) * 1.008
            low = min(opening, closing) * .992
            volume = 100000 + int(35000 * (1 + math.sin(n * .31 + offset))) + (180000 if n % (28 + offset) == 0 else 0)
            result.append(Candle(day.replace(hour=15, minute=30), opening, high, low, closing, volume))
            price = closing
        day += timedelta(days=1)
    return result
