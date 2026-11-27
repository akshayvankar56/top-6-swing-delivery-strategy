from __future__ import annotations

import csv
import math
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
STRATEGIES = ("momentum_burst", "vcp", "price_action", "sector_momentum", "qulla_breakout", "liquidity_sweep")


def valid_symbol(symbol: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_&-]{1,32}", symbol))


@dataclass(frozen=True)
class Candle:
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int

    def __post_init__(self):
        if self.ts.tzinfo is None or not (0 < self.low <= min(self.open, self.close) <= max(self.open, self.close) <= self.high) or self.volume < 0:
            raise ValueError("invalid timestamp or OHLCV")


def ema(values: list[float], period: int) -> list[float | None]:
    if period < 1:
        raise ValueError("period must be positive")
    out: list[float | None] = [None] * len(values)
    if len(values) < period:
        return out
    value = sum(values[:period]) / period
    out[period - 1] = value
    multiplier = 2 / (period + 1)
    for i in range(period, len(values)):
        value += multiplier * (values[i] - value)
        out[i] = value
    return out


def atr(bars: list[Candle], period: int = 14) -> list[float | None]:
    ranges = []
    for i, b in enumerate(bars):
        previous = bars[i - 1].close if i else b.close
        ranges.append(max(b.high - b.low, abs(b.high - previous), abs(b.low - previous)))
    return ema(ranges, period)


def rsi(closes: list[float], period: int = 14) -> list[float | None]:
    out: list[float | None] = [None] * len(closes)
    if len(closes) <= period:
        return out
    gains = [max(closes[i] - closes[i - 1], 0) for i in range(1, len(closes))]
    losses = [max(closes[i - 1] - closes[i], 0) for i in range(1, len(closes))]
    gain, loss = sum(gains[:period]) / period, sum(losses[:period]) / period
    for i in range(period, len(closes)):
        if i > period:
            gain = (gain * (period - 1) + gains[i - 1]) / period
            loss = (loss * (period - 1) + losses[i - 1]) / period
        out[i] = 100 if loss == 0 else 100 - 100 / (1 + gain / loss)
    return out


def signals(bars: list[Candle], sector_closes: list[float] | None = None) -> list[dict]:
    """Rules are explicit research adaptations; only completed bars are evaluated."""
    closes = [b.close for b in bars]
    volumes = [b.volume for b in bars]
    ema20, ema50, ema200 = ema(closes, 20), ema(closes, 50), ema(closes, 200)
    volatility = atr(bars)
    strength = rsi(closes)
    result = []
    for i, b in enumerate(bars):
        matched: list[str] = []
        if i >= 60 and b.close > 100:
            prev20 = bars[i - 20:i]
            avgvol = sum(volumes[i - 20:i]) / 20
            prior_high = max(x.high for x in prev20)
            breakout = b.close > prior_high
            vol_expand = b.volume > 1.5 * avgvol
            momentum = b.close / closes[i - 20] - 1
            if breakout and vol_expand and momentum > 0.08:
                matched.append("momentum_burst")
            recent_ranges = [x.high - x.low for x in bars[i - 15:i]]
            contraction = sum(recent_ranges[-5:]) / 5 < 0.8 * sum(recent_ranges[:5]) / 5
            trend = ema50[i] is not None and ema200[i] is not None and b.close > ema50[i] > ema200[i]
            if trend and contraction and breakout and vol_expand:
                matched.append("vcp")
            support = min(x.low for x in bars[i - 10:i])
            rejection = b.low <= support * 1.01 and b.close > b.open and (b.close - b.low) > 0.65 * (b.high - b.low)
            if rejection and b.close > closes[i - 1]:
                matched.append("price_action")
            if sector_closes and i < len(sector_closes) and sector_closes[i - 20] > 0:
                sector_ret = sector_closes[i] / sector_closes[i - 20] - 1
                if sector_ret > 0.04 and momentum > sector_ret and vol_expand:
                    matched.append("sector_momentum")
            if momentum > 0.15 and breakout and vol_expand and max(x.high for x in bars[i - 10:i]) / min(x.low for x in bars[i - 10:i]) < 1.12:
                matched.append("qulla_breakout")
            prior_low = min(x.low for x in bars[i - 10:i])
            if b.low < prior_low and b.close > prior_low and b.close > b.open and b.volume > avgvol:
                matched.append("liquidity_sweep")
        a = volatility[i]
        stop = min(x.low for x in bars[max(0, i - 10):i + 1]) if i else b.low
        if a is not None:
            stop = max(stop, b.close - 2 * a)
        risk = b.close - stop
        score = min(100, 25 + 16 * len(matched) + (10 if ema200[i] and b.close > ema200[i] else 0) + (8 if i > 20 and b.volume > sum(volumes[i - 20:i]) / 20 else 0))
        result.append({"timestamp": b.ts.isoformat(), "close": b.close, "ema200": ema200[i], "rsi": strength[i],
                       "atr": a, "strategies": matched, "score": score, "entry": b.close, "stop": round(stop, 2),
                       "target": round(b.close + 2 * risk, 2) if risk > 0 else None,
                       "status": "research signal" if matched else "watchlist"})
    return result


def chunks(start: datetime, end: datetime, interval: str) -> Iterable[tuple[str, str]]:
    days = {"1min": 30, "3min": 30, "5min": 30, "10min": 60, "15min": 60, "30min": 90, "60min": 90, "D": 180, "W": 180}[interval]
    day = start.date()
    final = end.date()
    while day <= final:
        last = min(day + timedelta(days=days - 1), final)
        yield day.isoformat(), last.isoformat()
        day = last + timedelta(days=1)


def import_csv(path: str | Path) -> list[Candle]:
    with open(path, newline="", encoding="utf-8-sig") as handle:
        rows = csv.DictReader(handle)
        bars = [Candle(datetime.fromisoformat(r["timestamp"]).replace(tzinfo=IST) if datetime.fromisoformat(r["timestamp"]).tzinfo is None else datetime.fromisoformat(r["timestamp"]).astimezone(IST),
                       float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]), int(r["volume"])) for r in rows]
    if any(a.ts >= b.ts for a, b in zip(bars, bars[1:])):
        raise ValueError("candles must be strictly increasing; duplicates are not accepted")
    return bars


def backtest(bars: list[Candle], strategy: str, buy_rate: float = .0015, sell_rate: float = .0015,
             fixed_sell: float = 15, slippage: float = .001, max_hold: int = 15,
             initial_cash: float = 100000, max_allocation: float = 25000,
             risk_fraction: float = .005, trade_from: datetime | None = None,
             trade_until: datetime | None = None, signal_rows: list[dict] | None = None) -> dict:
    if strategy not in STRATEGIES:
        raise ValueError("unknown strategy")
    all_signals = signal_rows if signal_rows is not None else signals(bars)
    if len(all_signals) != len(bars):
        raise ValueError("signal rows must align with candles")
    trades = []
    cash = initial_cash
    peak = initial_cash
    max_drawdown = 0.0
    i = 0
    while i < len(bars) - 1:
        signal = all_signals[i]
        if trade_from and bars[i + 1].ts < trade_from:
            i += 1; continue
        if trade_until and bars[i + 1].ts > trade_until:
            break
        if strategy not in signal["strategies"]:
            i += 1; continue
        entry_bar = bars[i + 1]
        entry = entry_bar.open * (1 + slippage)
        if entry <= 100:
            i += 1; continue
        stop = signal["stop"]
        if stop >= entry:
            i += 1; continue
        target = entry + 2 * (entry - stop)
        quantity = min(math.floor(cash / (entry * (1 + buy_rate))),
                       math.floor(max_allocation / entry),
                       math.floor(cash * risk_fraction / (entry - stop + entry * buy_rate)))
        if quantity < 1:
            i += 1; continue
        last_eligible = len(bars) - 1
        if trade_until:
            while last_eligible > i and bars[last_eligible].ts > trade_until:
                last_eligible -= 1
        exit_i = min(i + max_hold, last_eligible)
        exit_price = bars[exit_i].close * (1 - slippage)
        reason = "time"
        for j in range(i + 1, exit_i + 1):
            bar = bars[j]
            if bar.open <= stop:
                exit_i, exit_price, reason = j, bar.open * (1 - slippage), "gap stop"; break
            if bar.open >= target:
                exit_i, exit_price, reason = j, bar.open * (1 - slippage), "gap target"; break
            if bar.low <= stop:
                exit_i, exit_price, reason = j, stop * (1 - slippage), "stop"; break
            if bar.high >= target:
                exit_i, exit_price, reason = j, target * (1 - slippage), "target"; break
        gross = quantity * (exit_price - entry)
        charges = quantity * (entry * buy_rate + exit_price * sell_rate) + fixed_sell
        net = gross - charges
        cash += net
        peak = max(peak, cash)
        max_drawdown = max(max_drawdown, (peak - cash) / peak)
        trades.append({"signal_time": bars[i].ts.isoformat(), "entry_time": entry_bar.ts.isoformat(),
                       "exit_time": bars[exit_i].ts.isoformat(), "entry": round(entry, 2), "exit": round(exit_price, 2),
                       "quantity": quantity, "gross_inr": round(gross, 2), "charges_inr": round(charges, 2),
                       "net_inr": round(net, 2), "reason": reason})
        i = exit_i + 1
    wins = sum(t["net_inr"] > 0 for t in trades)
    total = sum(t["net_inr"] for t in trades)
    profits = sum(t["net_inr"] for t in trades if t["net_inr"] > 0)
    losses = -sum(t["net_inr"] for t in trades if t["net_inr"] < 0)
    return {"strategy": strategy, "trades": trades, "count": len(trades), "wins": wins,
            "win_rate": wins / len(trades) if trades else None, "net_inr": round(total, 2),
            "ending_cash": round(cash, 2), "profit_factor": round(profits / losses, 3) if losses else None,
            "max_drawdown": round(max_drawdown, 5),
            "warning": "Research only. Illustrative charges; single-symbol, long-only simulation. No out-of-sample validation. Not eligible for automatic paper trading."}


class PaperBook:
    """Dedicated virtual ledger; no broker account reads or order methods."""
    def __init__(self, path: str | Path, initial_cash: float = 100000):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        os.chmod(self.path, 0o600)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS account(id INTEGER PRIMARY KEY CHECK(id=1), cash REAL NOT NULL, initial_cash REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS positions(symbol TEXT PRIMARY KEY, quantity INTEGER NOT NULL, entry REAL NOT NULL, stop REAL NOT NULL, target REAL NOT NULL, opened_at TEXT NOT NULL, strategy TEXT NOT NULL, buy_rate REAL NOT NULL DEFAULT 0.0015);
            CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, quantity INTEGER NOT NULL, entry REAL NOT NULL, exit REAL NOT NULL, gross REAL NOT NULL, charges REAL NOT NULL, net REAL NOT NULL, reason TEXT NOT NULL, opened_at TEXT NOT NULL, closed_at TEXT NOT NULL, strategy TEXT NOT NULL);
        """)
        if "buy_rate" not in {row[1] for row in self.db.execute("PRAGMA table_info(positions)")}:
            self.db.execute("ALTER TABLE positions ADD COLUMN buy_rate REAL NOT NULL DEFAULT 0.0015")
        self.db.execute("INSERT OR IGNORE INTO account VALUES(1,?,?)", (initial_cash, initial_cash))
        self.db.commit()

    def state(self) -> dict:
        account = self.db.execute("SELECT * FROM account").fetchone()
        return {"cash": round(account["cash"], 2), "initial_cash": account["initial_cash"],
                "positions": [dict(x) for x in self.db.execute("SELECT * FROM positions")],
                "trades": [dict(x) for x in self.db.execute("SELECT * FROM trades ORDER BY id DESC LIMIT 100")]}

    def backup(self, destination: str | Path) -> Path:
        target = Path(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.resolve() == Path(self.path).resolve():
            raise ValueError("backup destination must differ from active database")
        try:
            descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        except FileExistsError as error:
            raise FileExistsError("backup already exists; choose a new filename") from error
        os.close(descriptor)
        try:
            copy = sqlite3.connect(target)
            try:
                self.db.backup(copy)
            finally:
                copy.close()
        except Exception:
            target.unlink(missing_ok=True)
            raise
        return target

    def enter(self, symbol: str, price: float, stop: float, target: float, strategy: str, quote_time: datetime,
              now: datetime, max_age: int = 120, max_allocation: float = 25000, risk_fraction: float = .005,
              buy_rate: float = .0015, max_positions: int = 8) -> int:
        if strategy not in STRATEGIES or price <= 100 or not (0 < stop < price < target):
            raise ValueError("invalid or ineligible entry")
        if quote_time.tzinfo is None or now.tzinfo is None or abs((now - quote_time).total_seconds()) > max_age:
            raise ValueError("stale quote")
        with self.db:
            if self.db.execute("SELECT 1 FROM positions WHERE symbol=?", (symbol,)).fetchone():
                raise ValueError("duplicate position")
            if self.db.execute("SELECT COUNT(*) FROM positions").fetchone()[0] >= max_positions:
                raise ValueError("position limit")
            cash = self.db.execute("SELECT cash FROM account").fetchone()[0]
            equity = cash + sum(p["quantity"] * p["entry"] for p in self.db.execute("SELECT * FROM positions"))
            quantity = min(math.floor(cash / (price * (1 + buy_rate))), math.floor(max_allocation / price),
                           math.floor(equity * risk_fraction / (price - stop + price * buy_rate)))
            if quantity < 1:
                raise ValueError("insufficient cash or risk budget")
            charge = quantity * price * buy_rate
            self.db.execute("UPDATE account SET cash=cash-? WHERE id=1", (quantity * price + charge,))
            self.db.execute("INSERT INTO positions VALUES(?,?,?,?,?,?,?,?)", (symbol, quantity, price, stop, target, now.isoformat(), strategy, buy_rate))
        return quantity

    def exit(self, symbol: str, price: float, reason: str, now: datetime, sell_rate: float = .0015, fixed_sell: float = 15) -> dict:
        if price <= 0:
            raise ValueError("invalid price")
        with self.db:
            p = self.db.execute("SELECT * FROM positions WHERE symbol=?", (symbol,)).fetchone()
            if p is None:
                raise ValueError("no open position")
            gross = p["quantity"] * (price - p["entry"])
            charges = p["quantity"] * (p["entry"] * p["buy_rate"] + price * sell_rate) + fixed_sell
            net = gross - charges
            self.db.execute("UPDATE account SET cash=cash+? WHERE id=1", (p["quantity"] * price - p["quantity"] * price * sell_rate - fixed_sell,))
            self.db.execute("INSERT INTO trades(symbol,quantity,entry,exit,gross,charges,net,reason,opened_at,closed_at,strategy) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            (symbol, p["quantity"], p["entry"], price, gross, charges, net, reason, p["opened_at"], now.isoformat(), p["strategy"]))
            self.db.execute("DELETE FROM positions WHERE symbol=?", (symbol,))
        return dict(self.db.execute("SELECT * FROM trades ORDER BY id DESC LIMIT 1").fetchone())

    def raise_stop(self, symbol: str, proposed: float) -> float:
        """A long position's stop may tighten, never loosen."""
        with self.db:
            p = self.db.execute("SELECT * FROM positions WHERE symbol=?", (symbol,)).fetchone()
            if p is None:
                raise ValueError("no open position")
            if not (p["stop"] <= proposed < p["target"]):
                raise ValueError("stop cannot move lower or beyond target")
            self.db.execute("UPDATE positions SET stop=? WHERE symbol=?", (proposed, symbol))
        return proposed

    def on_quote(self, symbol: str, price: float, now: datetime, sell_rate: float = .0015, fixed_sell: float = 15,
                 slippage: float = .001) -> dict | None:
        p = self.db.execute("SELECT * FROM positions WHERE symbol=?", (symbol,)).fetchone()
        if p is None:
            return None
        if price <= p["stop"]:
            return self.exit(symbol, price * (1 - slippage), "stop or gap", now, sell_rate, fixed_sell)
        if price >= p["target"]:
            return self.exit(symbol, price * (1 - slippage), "target", now, sell_rate, fixed_sell)
        return None
