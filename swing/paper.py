"""Paper entry gate. Live credentials and broker order calls are absent here."""
from __future__ import annotations

import math
from datetime import datetime, time
from .core import IST, STRATEGIES, PaperBook


class PaperEngine:
    def __init__(self, book: PaperBook, approved: set[str] | None = None, config: dict | None = None):
        self.book = book
        self.approved = approved or set()
        self.config = config or {}

    def consider(self, symbol: str, signal: dict, quote: float, exchange_time: datetime, now: datetime,
                 market_open: bool = False) -> dict:
        """Returns a reason or a virtual fill. Default market status is closed."""
        if not market_open or now.astimezone(IST).time() < time(9, 15) or now.astimezone(IST).time() >= time(15, 30):
            return {"entered": False, "reason": "market closed or status unverified"}
        matched = set(signal.get("strategies", [])) & self.approved & set(STRATEGIES)
        if not matched:
            return {"entered": False, "reason": "no approved strategy"}
        if signal.get("status") != "validated":
            return {"entered": False, "reason": "signal not validated"}
        if not (quote > 100 and signal.get("entry", float("inf")) <= quote):
            return {"entered": False, "reason": "entry threshold not met"}
        stop, target = signal.get("stop"), signal.get("target")
        if not stop or not target or not (0 < stop < quote < target):
            return {"entered": False, "reason": "invalid risk levels"}
        costs = self.config.get("costs", {})
        slippage = costs.get("slippage_rate_each_side", .001)
        effective_entry = quote * (1 + slippage)
        if effective_entry >= target:
            return {"entered": False, "reason": "target too near"}
        state = self.book.state()
        buy_rate = costs.get("buy_rate", .0015)
        sell_rate = costs.get("sell_rate", .0015)
        fixed_sell = costs.get("sell_fixed_inr", 15)
        equity = state["cash"] + sum(p["quantity"] * p["entry"] for p in state["positions"])
        quantity = min(math.floor(state["cash"] / (effective_entry * (1 + buy_rate))),
                       math.floor(self.config.get("maximum_allocation_per_stock_inr", 25000) / effective_entry),
                       math.floor(equity * self.config.get("risk_per_trade_fraction", .005) /
                                  (effective_entry - stop + effective_entry * buy_rate)))
        if quantity < 1:
            return {"entered": False, "reason": "insufficient cash or risk budget"}
        target_fill = target * (1 - slippage)
        stop_fill = stop * (1 - slippage)
        net_reward = quantity * (target_fill - effective_entry - effective_entry * buy_rate - target_fill * sell_rate) - fixed_sell
        net_risk = quantity * (effective_entry - stop_fill + effective_entry * buy_rate + stop_fill * sell_rate) + fixed_sell
        if net_reward / net_risk < 2 or net_reward / (quantity * effective_entry) < .01:
            return {"entered": False, "reason": "net reward or risk ratio below preferred minimum"}
        try:
            quantity = self.book.enter(symbol, effective_entry, stop, target, sorted(matched)[0], exchange_time, now,
                                       max_age=self.config.get("maximum_quote_age_seconds", 120),
                                       max_allocation=self.config.get("maximum_allocation_per_stock_inr", 25000),
                                       risk_fraction=self.config.get("risk_per_trade_fraction", .005),
                                       buy_rate=buy_rate,
                                       max_positions=self.config.get("maximum_open_positions", 8))
        except ValueError as error:
            return {"entered": False, "reason": str(error)}
        return {"entered": True, "mode": "VIRTUAL ONLY", "symbol": symbol, "quantity": quantity, "price": effective_entry}
