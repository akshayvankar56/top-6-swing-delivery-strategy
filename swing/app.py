from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .core import STRATEGIES, PaperBook, backtest, import_csv, signals
from .demo import SYMBOLS, candles
from .live import QuoteStore

app = FastAPI(title="Swing Intelligence — Paper Only", version="0.1.0")
DATA = Path(os.getenv("SWING_DATA", "data"))
BOOK = PaperBook(os.getenv("SWING_DB", str(DATA / "swing.sqlite3")))


def load(symbol: str):
    if symbol in SYMBOLS:
        return candles(symbol), "SYNTHETIC DEMO"
    if not symbol.replace("-", "").isalnum():
        raise HTTPException(400, "invalid symbol")
    path = DATA / "candles" / f"{symbol}.csv"
    if not path.exists():
        raise HTTPException(404, "no imported candles")
    return import_csv(path), "IMPORTED HISTORICAL"


@app.get("/api/health")
def health():
    quotes = QuoteStore(os.getenv("SWING_DB", str(DATA / "swing.sqlite3"))).snapshot()
    fresh = sum(q["fresh"] for q in quotes)
    return {"mode": "demo", "paper_only": True, "broker_connected": fresh > 0,
            "live_feed_connected": fresh > 0, "fresh_quotes": fresh, "quote_count": len(quotes), "live_trading_enabled": False,
            "strategy_activation": "research_only", "data_warning": "Demo symbols use fictional candles; no live feed is connected."}


@app.get("/api/universe")
def universe():
    actual = [p.stem for p in (DATA / "candles").glob("*.csv")] if (DATA / "candles").exists() else []
    return {"demo_symbols": SYMBOLS, "imported_symbols": actual,
            "top_1000_verified": False, "warning": "Market-cap ranking requires a licensed point-in-time source."}


@app.get("/api/live-quotes")
def live_quotes():
    return {"quotes": QuoteStore(os.getenv("SWING_DB", str(DATA / "swing.sqlite3"))).snapshot(),
            "warning": "Receive timestamps are local ingest times; SFeed samples are not complete exchange ticks."}


@app.get("/api/scan")
def scan():
    rows = []
    for symbol in SYMBOLS:
        bars, source = load(symbol)
        s = signals(bars)[-1]
        rows.append({"symbol": symbol, "source": source, **s})
    return {"as_of": "fictional demo series", "actionable": [], "research": sorted(rows, key=lambda r: r["score"], reverse=True),
            "warning": "No strategy is validated for automatic paper trading."}


@app.get("/api/chart/{symbol}")
def chart(symbol: str):
    bars, source = load(symbol)
    return {"symbol": symbol, "source": source, "candles": [dict(timestamp=b.ts.isoformat(), open=b.open, high=b.high, low=b.low, close=b.close, volume=b.volume) for b in bars],
            "signals": signals(bars)}


@app.get("/api/backtest/{symbol}/{strategy}")
def research(symbol: str, strategy: str):
    if strategy not in STRATEGIES:
        raise HTTPException(400, "unknown strategy")
    bars, source = load(symbol)
    return {"source": source, **backtest(bars, strategy)}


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
