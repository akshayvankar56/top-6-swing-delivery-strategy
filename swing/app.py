from __future__ import annotations

import csv
import asyncio
import base64
import binascii
import hmac
import io
import os
from datetime import datetime, timedelta
from pathlib import Path
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field, SecretStr

from .core import IST, STRATEGIES, PaperBook, backtest, import_csv, signals, valid_symbol
from .demo import SYMBOLS, candles
from .live import QuoteStore
from .research import chronological_validation, confirmed_swings
from .settings import load_config
from .market import KotakMarketData
from .credentials import decrypt_saved_key, encrypt_key, storage_passphrase
from .storage import UnavailablePaperBook, open_book, storage_mode
from .automation import automation_status, run_cycle
from .postgres_book import PostgresPaperBook

app = FastAPI(title="Swing Intelligence — Paper Only", version="0.1.0")
DATA = Path(os.getenv("SWING_DATA", "data"))
CONFIG = load_config()
BOOK = open_book(os.getenv("SWING_DB", str(DATA / "swing.sqlite3")), initial_cash=CONFIG["virtual_capital_inr"])


@app.on_event("startup")
async def start_research_worker():
    if os.getenv("SWING_PUBLIC_MODE") != "1" or storage_mode() != "supabase_postgres":
        return
    async def loop():
        while True:
            try:
                await asyncio.to_thread(run_cycle)
            except Exception:
                pass  # Status is retained in the private database when possible.
            await asyncio.sleep(30 * 60)
    app.state.research_task = asyncio.create_task(loop())


@app.on_event("shutdown")
async def stop_research_worker():
    task = getattr(app.state, "research_task", None)
    if task:
        task.cancel()


def saved_kotak_key(book=None) -> str | None:
    book = book or BOOK
    if not hasattr(book, "load_secret") or not os.getenv("SWING_PUBLIC_PASSWORD"):
        return None
    try:
        encoded = book.load_secret("kotak_consumer_key")
        return decrypt_saved_key(encoded) if encoded else None
    except Exception:
        return None


def configured_kotak_key(book=None) -> str | None:
    return saved_kotak_key(book) or os.getenv("KOTAK_CONSUMER_KEY")


@app.middleware("http")
async def protect_public_site(request: Request, call_next):
    if os.getenv("SWING_PUBLIC_MODE") == "1":
        expected = os.getenv("SWING_PUBLIC_PASSWORD")
        if not expected:
            return JSONResponse({"detail": "Public access is not configured"}, status_code=503)
        if request.url.path != "/healthz":
            header = request.headers.get("Authorization", "")
            try:
                scheme, encoded = header.split(" ", 1)
                username, password = base64.b64decode(encoded, validate=True).decode("utf-8").split(":", 1)
                valid = (scheme.lower() == "basic" and
                         hmac.compare_digest(username, os.getenv("SWING_PUBLIC_USER", "owner")) and
                         hmac.compare_digest(password, expected))
            except (ValueError, UnicodeDecodeError, binascii.Error):
                valid = False
            if not valid:
                return JSONResponse({"detail": "Authentication required"}, status_code=401,
                                    headers={"WWW-Authenticate": 'Basic realm="Swing Intelligence"', "Cache-Control": "no-store"})
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/healthz")
def public_health():
    return {"ok": True}


@app.get("/api/automation")
def research_automation():
    return automation_status(BOOK)


class KotakTestRequest(BaseModel):
    consumer_key: SecretStr = Field(min_length=1, max_length=4096)


class KotakSyncRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=32)
    consumer_key: SecretStr | None = None


@app.delete("/api/kotak/key")
def disconnect_kotak_key():
    if not hasattr(BOOK, "delete_secret"):
        raise HTTPException(503, "Supabase paper database is unavailable")
    BOOK.delete_secret("kotak_consumer_key")
    return {"saved_key_removed": True, "environment_key_configured": bool(os.getenv("KOTAK_CONSUMER_KEY")),
            "paper_only": True}


@app.post("/api/kotak/test")
def test_kotak(request: KotakTestRequest, background_tasks: BackgroundTasks):
    """Probe and, on success, encrypt the read-only key in private Supabase."""
    try:
        connected = KotakMarketData(request.consumer_key.get_secret_value()).probe_consumer_key()
    except Exception:
        connected = False
    message = ("Kotak market-data API connected: NSE cash instrument master responded. "
               "Live WebSocket and TOTP/MPIN session are not tested." if connected else
               "Kotak market-data check failed. Verify the consumer key and network access.")
    from fastapi.responses import JSONResponse
    storage_available = hasattr(BOOK, "save_market_candles")
    key_saved = False
    key_save_issue = None
    if connected and storage_available and hasattr(BOOK, "save_secret"):
        try:
            ciphertext = encrypt_key(request.consumer_key.get_secret_value(), storage_passphrase())
            BOOK.save_secret("kotak_consumer_key", ciphertext)
            key_saved = True
            if isinstance(BOOK, PostgresPaperBook):
                background_tasks.add_task(run_cycle)
            message += " Key saved encrypted in the private paper database for later read-only updates."
        except ValueError:
            key_save_issue = "encryption_settings_missing"
            message += " The key worked, but private storage is not ready."
        except Exception:
            key_save_issue = "database_write_failed"
            message += " The key worked, but Supabase could not save it."
    if connected and not storage_available:
        message += " History cannot load until Supabase paper storage is connected."
    return JSONResponse({"connected": connected, "key_saved": key_saved, "key_save_issue": key_save_issue,
                         "message": message, "paper_only": True,
                         "storage_available": storage_available,
                         "storage_reason": BOOK.reason if isinstance(BOOK, UnavailablePaperBook) else None,
                         "historical_symbol_count": len(remote_symbols()) if storage_available else 0,
                         "quote_stream_connected": False}, headers={"Cache-Control": "no-store"})


@app.post("/api/kotak/sync-history")
def sync_kotak_history(request: KotakSyncRequest):
    """One NSE cash equity per request; real bars must be durable before display."""
    symbol = request.symbol.upper()
    if not valid_symbol(symbol) or symbol.startswith("DEMO-"):
        raise HTTPException(400, "invalid NSE equity symbol")
    if not hasattr(BOOK, "save_market_candles"):
        raise HTTPException(503, "Supabase paper database must be connected before market data can be saved")
    key = request.consumer_key.get_secret_value() if request.consumer_key else configured_kotak_key()
    if not key:
        raise HTTPException(400, "Paste the consumer key or configure KOTAK_CONSUMER_KEY securely")
    try:
        provider = KotakMarketData(key)
        token = provider.resolve_equity_token(symbol)
    except Exception:
        raise HTTPException(502, "Kotak NSE cash equity lookup failed; check the symbol and provider") from None
    end = datetime.now(IST)
    try:
        bars = provider.historical(token, end - timedelta(days=540), end, "D")
    except Exception:
        raise HTTPException(502, "Kotak daily candle download failed; check provider availability") from None
    if len(bars) < 220:
        raise HTTPException(422, "Kotak returned fewer than 220 daily bars; no market data was saved")
    try:
        BOOK.save_market_candles(symbol, token, bars, end)
    except Exception:
        raise HTTPException(503, "Supabase market-candle save failed; history was not activated") from None
    return {"loaded": True, "symbol": symbol, "candle_count": len(bars), "mode": "historical_research",
            "message": "Real Kotak daily history saved. These bars are unadjusted and do not prove a live feed or strategy profitability."}


class KotakQuoteRequest(BaseModel):
    consumer_key: SecretStr | None = None


@app.post("/api/kotak/compare-quotes")
def compare_kotak_quotes(request: KotakQuoteRequest):
    """Compare read-only Kotak snapshots to completed-bar research scores."""
    if not hasattr(BOOK, "list_market_symbols"):
        raise HTTPException(503, "Supabase paper database must be connected before quote comparison")
    key = request.consumer_key.get_secret_value() if request.consumer_key else configured_kotak_key()
    if not key:
        raise HTTPException(400, "Paste the consumer key or configure KOTAK_CONSUMER_KEY securely")
    instruments = [row for row in BOOK.list_market_symbols() if row["candle_count"] >= 220][:50]
    if not instruments:
        raise HTTPException(409, "Load Kotak history for at least one symbol first")
    token_to_symbol = {row["token"]: row["symbol"] for row in instruments}
    try:
        snapshots = KotakMarketData(key).quote_snapshot(token_to_symbol)
    except Exception:
        raise HTTPException(502, "Kotak quote snapshot failed; check key and provider availability") from None
    if hasattr(BOOK, "save_quote_snapshots"):
        BOOK.save_quote_snapshots(snapshots, datetime.now(IST))
    by_symbol = {row["symbol"]: row for row in snapshots}
    rows = []
    for item in instruments:
        symbol = item["symbol"]
        bars = BOOK.load_market_candles(symbol)
        if not bars:
            continue
        latest_signal = signals(bars)[-1]
        quote = by_symbol.get(symbol)
        if quote and quote["fresh"]:
            QuoteStore(os.getenv("SWING_DB", str(DATA / "swing.sqlite3"))).ingest(symbol, quote["price"],
                                                                              datetime.fromisoformat(quote["quote_time"]))
        rows.append({"symbol": symbol, "historical_score": latest_signal["score"],
                     "historical_signals": latest_signal["strategies"], "historical_close": bars[-1].close,
                     "historical_bar_time": bars[-1].ts.isoformat(),
                     "quote_price": quote["price"] if quote else None,
                     "quote_time": quote["quote_time"] if quote else None,
                     "quote_fresh": quote["fresh"] if quote else False,
                     "quote_age_seconds": quote["age_seconds"] if quote else None,
                     "price_vs_close_pct": round((quote["price"] / bars[-1].close - 1) * 100, 2) if quote else None})
    return {"rows": rows, "queried_at": datetime.now(IST).isoformat(), "quote_stream_connected": False,
            "warning": "Quote snapshots are read on demand. Historical scores use completed candles; intraday prices do not recompute or validate them. Stale quotes are labeled. No order or holdings API is called."}


@app.get("/api/quote-comparison")
def saved_quote_comparison():
    if not hasattr(BOOK, "latest_quote_snapshots"):
        return {"rows": [], "warning": "Supabase quote storage is unavailable."}
    snapshots = BOOK.latest_quote_snapshots()
    rows = []
    now = datetime.now(IST)
    for item in BOOK.list_market_symbols()[:100]:
        if item["candle_count"] < 220:
            continue
        bars = BOOK.load_market_candles(item["symbol"])
        if not bars:
            continue
        quote = snapshots.get(item["symbol"])
        stamp = quote["quote_time"].astimezone(IST) if quote else None
        age = (now - stamp).total_seconds() if stamp else None
        latest_signal = signals(bars)[-1]
        rows.append({"symbol": item["symbol"], "historical_score": latest_signal["score"],
                     "historical_signals": latest_signal["strategies"],
                     "historical_close": bars[-1].close, "historical_bar_time": bars[-1].ts.isoformat(),
                     "quote_price": quote["price"] if quote else None,
                     "quote_time": stamp.isoformat() if stamp else None,
                     "quote_fresh": age is not None and 0 <= age <= 120,
                     "quote_age_seconds": round(age) if age is not None else None,
                     "price_vs_close_pct": round((quote["price"] / bars[-1].close - 1) * 100, 2) if quote else None})
    return {"rows": rows, "quote_stream_connected": False,
            "warning": "Saved Kotak snapshots may be stale after market hours or host sleep. Historical scores use completed daily candles."}


def remote_symbols() -> list[str]:
    if not hasattr(BOOK, "list_market_symbols"):
        return []
    return [row["symbol"] for row in BOOK.list_market_symbols() if row["candle_count"] >= 220]


def imported_symbols() -> list[str]:
    return [p.stem for p in (DATA / "candles").glob("*.csv") if valid_symbol(p.stem)] if (DATA / "candles").exists() else []


def data_symbols() -> list[str]:
    actual = list(dict.fromkeys(remote_symbols() + imported_symbols()))
    return actual if actual else list(SYMBOLS)


def market_mode() -> str:
    if remote_symbols():
        return "kotak_historical_research"
    if imported_symbols():
        return "imported_historical_research"
    return "demo"


def load(symbol: str):
    if not valid_symbol(symbol):
        raise HTTPException(400, "invalid symbol")
    if symbol in remote_symbols():
        return BOOK.load_market_candles(symbol), "KOTAK HISTORICAL · UNADJUSTED"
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
    quote_count = len(quotes)
    if hasattr(BOOK, "latest_quote_snapshots"):
        stored = BOOK.latest_quote_snapshots()
        quote_count = len(stored)
        now = datetime.now(IST)
        fresh = sum(0 <= (now - row["quote_time"].astimezone(IST)).total_seconds() <= 120
                    for row in stored.values())
    mode = market_mode()
    warning = ("Demo symbols use fictional candles; no live feed is connected." if mode == "demo" else
               "Historical research data is loaded. No live WebSocket feed or validated paper-entry strategy is connected.")
    return {"mode": mode, "paper_only": True, "broker_connected": None,
            "live_feed_connected": False, "fresh_quotes": fresh, "quote_count": quote_count, "live_trading_enabled": False,
            "strategy_activation": "research_only", "storage_mode": storage_mode(),
            "storage_available": not isinstance(BOOK, UnavailablePaperBook),
            "storage_reason": BOOK.reason if isinstance(BOOK, UnavailablePaperBook) else None,
            "storage_tls_mode": ("verify-full" if os.getenv("SUPABASE_DB_SSLROOTCERT") else "require")
            if storage_mode() == "supabase_postgres" else None,
            "kotak_key_configured": bool(configured_kotak_key()),
            "kotak_key_saved": bool(saved_kotak_key()),
            "monitored_symbol_count": len(data_symbols()) if mode != "demo" else 0,
            "data_warning": warning}


@app.get("/api/universe")
def universe():
    actual = list(dict.fromkeys(remote_symbols() + imported_symbols()))
    rows = universe_rows()
    return {"demo_symbols": SYMBOLS if not actual else [], "imported_symbols": actual, "ranked_universe": rows,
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
    metadata = {r["symbol"]: r for r in universe_rows()}
    for symbol in data_symbols():
        bars, source = load(symbol)
        if not bars:
            continue
        s = signals(bars)[-1]
        rows.append({"symbol": symbol, "source": source, "sector": metadata.get(symbol, {}).get("sector"), **s})
    return {"as_of": "completed historical candles; see row sources", "actionable": [], "research": sorted(rows, key=lambda r: r["score"], reverse=True)[:limit],
            "warning": "No strategy is validated for automatic paper trading."}


@app.get("/api/report.csv")
def report_csv():
    """A clearly labeled, on-demand research export; not a scheduled live report."""
    output = io.StringIO()
    fields = ["symbol", "source", "timestamp", "close", "score", "strategies", "status", "entry", "stop", "target"]
    writer = csv.DictWriter(output, fieldnames=fields)
    writer.writeheader()
    for row in scan(limit=1000)["research"]:
        writer.writerow({key: ", ".join(row[key]) if key == "strategies" else row.get(key) for key in fields})
    return Response(output.getvalue(), media_type="text/csv", headers={
        "Content-Disposition": 'attachment; filename="swing-research-report.csv"',
        "X-Report-Status": "research-only-not-live-verified"})


@app.get("/api/heatmap")
def heatmap(limit: int = 1000):
    if not 1 <= limit <= 1000:
        raise HTTPException(400, "limit must be between 1 and 1000")
    metadata = {r["symbol"]: r for r in universe_rows()}
    rows = []
    for symbol in data_symbols()[:limit]:
        bars, source = load(symbol)
        if len(bars) < 22:
            continue
        closes = [b.close for b in bars]
        rows.append({"symbol": symbol, "sector": metadata.get(symbol, {}).get("sector") or "Unclassified",
                     "source": source, "daily_pct": round(100 * (closes[-1] / closes[-2] - 1), 2),
                     "weekly_pct": round(100 * (closes[-1] / closes[-6] - 1), 2),
                     "monthly_pct": round(100 * (closes[-1] / closes[-22] - 1), 2)})
    sectors = {}
    for row in rows:
        if row["source"] == "SYNTHETIC DEMO":
            continue
        sectors.setdefault(row["sector"], []).append(row["daily_pct"])
    sector_rows = [{"sector": name, "stock_count": len(values), "equal_weight_daily_pct": round(sum(values) / len(values), 2)}
                   for name, values in sectors.items()]
    return {"stocks": rows, "sectors": sorted(sector_rows, key=lambda r: r["equal_weight_daily_pct"], reverse=True),
            "warning": "Returns use imported closes without corporate-action adjustment; demo returns are fictional. Sector values are equal weighted estimates."}


@app.get("/api/leaderboard")
def leaderboard():
    if isinstance(BOOK, PostgresPaperBook):
        cached = automation_status(BOOK).get("report")
        if cached:
            return {"source": "SCHEDULED HISTORICAL RESEARCH", "rows": cached["strategies"],
                    "warning": cached["warning"] + " Computed at " + cached["computed_at"] + "."}
    symbols = data_symbols()
    costs = CONFIG["costs"]
    rows = []
    for strategy in STRATEGIES:
        reports = []
        for symbol in symbols:
            bars, _ = load(symbol)
            reports.append(backtest(bars, strategy, buy_rate=costs["buy_rate"], sell_rate=costs["sell_rate"],
                                    fixed_sell=costs["sell_fixed_inr"], slippage=costs["slippage_rate_each_side"],
                                    initial_cash=CONFIG["virtual_capital_inr"], max_allocation=CONFIG["maximum_allocation_per_stock_inr"],
                                    risk_fraction=CONFIG["risk_per_trade_fraction"]))
        count = sum(r["count"] for r in reports)
        wins = sum(r["wins"] for r in reports)
        rows.append({"strategy": strategy, "status": "research", "stock_count": len(symbols), "trade_count": count,
                     "win_rate": round(wins / count, 3) if count else None,
                     "sum_single_stock_net_inr": round(sum(r["net_inr"] for r in reports), 2),
                     "automatic_paper_enabled": False})
    return {"source": "HISTORICAL RESEARCH" if market_mode() != "demo" else "SYNTHETIC DEMO", "rows": rows,
            "warning": "Single-stock backtests are independent. Their P&L sum is not a capital-constrained portfolio result, nor out-of-sample evidence."}


@app.get("/api/stock-strategies/{symbol}")
def stock_strategies(symbol: str):
    symbol = symbol.upper()
    if not valid_symbol(symbol):
        raise HTTPException(400, "invalid symbol")
    if not isinstance(BOOK, PostgresPaperBook):
        return {"symbol": symbol, "computed_at": None, "rows": []}
    saved = BOOK.stock_strategy_results(symbol)
    return {"symbol": symbol, "computed_at": saved["computed_at"],
            "rows": [{"strategy": name, **saved["results"][name]}
                     for name in STRATEGIES if name in saved["results"]]}


@app.get("/api/stock-strategies.csv")
def stock_strategies_csv():
    if not isinstance(BOOK, PostgresPaperBook):
        raise HTTPException(503, "Saved strategy results are unavailable")
    results = BOOK.all_stock_strategy_results()
    if not results:
        raise HTTPException(409, "The first automatic strategy comparison has not finished")
    output = io.StringIO()
    fields = ["symbol", "strategy", "past_trades", "past_wins", "past_win_rate_pct",
              "newer_trades", "newer_wins", "newer_win_rate_pct"]
    writer = csv.DictWriter(output, fieldnames=fields)
    writer.writeheader()
    for symbol in sorted(results):
        for name in STRATEGIES:
            if name not in results[symbol]:
                continue
            row = results[symbol][name]
            writer.writerow({"symbol": symbol, "strategy": name, "past_trades": row["trade_count"],
                             "past_wins": row["wins"],
                             "past_win_rate_pct": round(row["win_rate"] * 100, 1) if row["win_rate"] is not None else "",
                             "newer_trades": row["held_out_trade_count"], "newer_wins": row["held_out_wins"],
                             "newer_win_rate_pct": round(row["held_out_win_rate"] * 100, 1)
                             if row["held_out_win_rate"] is not None else ""})
    return Response(output.getvalue(), media_type="text/csv", headers={
        "Content-Disposition": 'attachment; filename="swing-stock-strategy-results.csv"',
        "X-Report-Status": "historical-research-only"})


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
