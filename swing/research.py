"""Chronological evaluation and confirmed historical price zones."""
from __future__ import annotations

from .core import Candle, STRATEGIES, backtest


def confirmed_swings(bars: list[Candle], radius: int = 3) -> dict:
    if radius < 1:
        raise ValueError("radius must be positive")
    highs, lows = [], []
    # A pivot at i is not known until i + radius closes.
    for i in range(radius, len(bars) - radius):
        window = bars[i - radius:i + radius + 1]
        if bars[i].high == max(b.high for b in window):
            highs.append({"pivot_time": bars[i].ts.isoformat(), "confirmed_time": bars[i + radius].ts.isoformat(), "price": bars[i].high})
        if bars[i].low == min(b.low for b in window):
            lows.append({"pivot_time": bars[i].ts.isoformat(), "confirmed_time": bars[i + radius].ts.isoformat(), "price": bars[i].low})
    close = bars[-1].close if bars else None
    supports = sorted((x for x in lows if close is not None and x["price"] < close), key=lambda x: -x["price"])
    resistances = sorted((x for x in highs if close is not None and x["price"] > close), key=lambda x: x["price"])
    return {"support": supports[:2], "resistance": resistances[:2], "swing_highs": highs, "swing_lows": lows,
            "warning": "Swing zones are estimates based on confirmed bars; they do not reveal hidden orders."}


def chronological_validation(bars: list[Candle], strategy: str, min_test_trades: int = 30) -> dict:
    if strategy not in STRATEGIES:
        raise ValueError("unknown strategy")
    if len(bars) < 260:
        return {"strategy": strategy, "status": "insufficient_history", "required_bars": 260, "actual_bars": len(bars)}
    train_end = int(len(bars) * .6)
    validation_end = int(len(bars) * .8)
    windows = {
        "training": (bars[0].ts, bars[train_end - 1].ts),
        "validation": (bars[train_end].ts, bars[validation_end - 1].ts),
        "untouched_test": (bars[validation_end].ts, bars[-1].ts),
    }
    outcomes = {name: backtest(bars, strategy, trade_from=start, trade_until=end) for name, (start, end) in windows.items()}
    test = outcomes["untouched_test"]
    # A single symbol and unverified costs/universe cannot activate a strategy, even when profitable.
    status = "sample_insufficient" if test["count"] < min_test_trades else "manual_review_required"
    return {"strategy": strategy, "status": status, "windows": outcomes,
            "test_trade_count": test["count"], "minimum_test_trades": min_test_trades,
            "automatic_activation": False,
            "warning": "Chronological split only; no parameter search or multi-symbol, point-in-time portfolio validation. Illustrative costs. Never auto-activate from this result."}
