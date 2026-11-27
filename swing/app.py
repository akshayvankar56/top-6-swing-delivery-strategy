from __future__ import annotations

import csv
import os
from datetime import datetime
from pathlib import Path
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .core import STRATEGIES, PaperBook, backtest, import_csv, signals, valid_symbol
from .demo import SYMBOLS, candles
from .live import QuoteStore
from .research import chronological_validation, confirmed_swings
from .settings import load_config

app = FastAPI(title="Swing Intelligence — Paper Only", version="0.1.0")
DATA = Path(os.getenv("SWING_DATA", "data"))
CONFIG = load_config()
BOOK = PaperBook(os.getenv("SWING_DB", str(DATA / "swing.sqlite3")), initial_cash=CONFIG["virtual_capital_inr"])


def load(symbol: str):
    if not valid_symbol(symbol):
        raise HTTPException(400, "invalid symbol")
    if symbol in SYMBOLS:
        return candles(symbol), "SYNTHETIC DEMO"
    path = DATA / "candles" / f"{symbol}.csv"
    if not path.exists():
        raise HTTPException(404, "no imported candles")
    return import_csv(path), "IMPORTED HISTORICAL"


def universe_rows() -> list[dict]:
    path = DATA / "universe.csv"
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8-sig") as file:
        return list(csv.DictReader(file))


@app.get("/api/health")
def health():
    quotes = QuoteStore(os.getenv("SWING_DB", str(DATA / "swing.sqlite3"))).snapshot()
    fresh = sum(q["fresh"] for q in quotes)
    return {"mode": "demo", "paper_only": True, "broker_connected": None,
            "live_feed_connected": None, "fresh_quotes": fresh, "quote_count": len(quotes), "live_trading_enabled": False,
            "strategy_activation": "research_only", "data_warning": "Demo symbols use fictional candles; no live feed is connected."}


@app.get("/api/universe")
def universe():
    actual = [p.stem for p in (DATA / "candles").glob("*.csv")] if (DATA / "candles").exists() else []
    rows = universe_rows()
    return {"demo_symbols": SYMBOLS, "imported_symbols": actual, "ranked_universe": rows,
            "top_1000_verified": False, "warning": "Market-cap ranking requires a licensed point-in-time source."}


@app.get("/api/live-quotes")
def live_quotes():
    return {"quotes": QuoteStore(os.getenv("SWING_DB", str(DATA / "swing.sqlite3"))).snapshot(),
            "warning": "Exchange timestamps come from SFeed last update/trade time. SFeed samples are not complete exchange ticks."}


@app.get("/api/scan")
def scan(limit: int = 100):
    if not 1 <= limit <= 1000:
        raise HTTPException(400, "limit must be between 1 and 1000")
    rows = []
    imported = [p.stem for p in (DATA / "candles").glob("*.csv") if valid_symbol(p.stem)] if (DATA / "candles").exists() else []
    metadata = {r["symbol"]: r for r in universe_rows()}
    for symbol in list(SYMBOLS) + imported:
        bars, source = load(symbol)
        if not bars:
            continue
        s = signals(bars)[-1]
        rows.append({"symbol": symbol, "source": source, "sector": metadata.get(symbol, {}).get("sector"), **s})
    return {"as_of": "mixed sources; see row labels", "actionable": [], "research": sorted(rows, key=lambda r: r["score"], reverse=True)[:limit],
            "warning": "No strategy is validated for automatic paper trading."}


@app.get("/api/chart/{symbol}")
def chart(symbol: str):
    bars, source = load(symbol)
    return {"symbol": symbol, "source": source, "candles": [dict(timestamp=b.ts.isoformat(), open=b.open, high=b.high, low=b.low, close=b.close, volume=b.volume) for b in bars],
            "signals": signals(bars)}


@app.get("/api/zones/{symbol}")
def zones(symbol: str):
    bars, source = load(symbol)
    return {"symbol": symbol, "source": source, **confirmed_swings(bars)}


@app.get("/api/backtest/{symbol}/{strategy}")
def research(symbol: str, strategy: str):
    if strategy not in STRATEGIES:
        raise HTTPException(400, "unknown strategy")
    bars, source = load(symbol)
    costs = CONFIG["costs"]
    return {"source": source, **backtest(bars, strategy, buy_rate=costs["buy_rate"], sell_rate=costs["sell_rate"],
                                        fixed_sell=costs["sell_fixed_inr"], slippage=costs["slippage_rate_each_side"],
                                        max_hold=CONFIG["hold_trading_days"], initial_cash=CONFIG["virtual_capital_inr"],
                                        max_allocation=CONFIG["maximum_allocation_per_stock_inr"],
                                        risk_fraction=CONFIG["risk_per_trade_fraction"])}


@app.get("/api/validate/{symbol}/{strategy}")
def validate(symbol: str, strategy: str):
    if strategy not in STRATEGIES:
        raise HTTPException(400, "unknown strategy")
    bars, source = load(symbol)
    return {"source": source, **chronological_validation(bars, strategy)}


@app.get("/api/portfolio")
def portfolio():
    return {"mode": "VIRTUAL ONLY", **BOOK.state()}


@app.get("/api/strategies")
def strategies():
    return [{"name": s, "status": "research", "automated_paper_enabled": False,
             "validated_out_of_sample": False} for s in STRATEGIES]


@app.get("/", response_class=HTMLResponse)
def dashboard():
    return (Path(__file__).parent / "dashboard.html").read_text(encoding="utf-8")
