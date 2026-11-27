"""Best-effort, read-only research cycle for a sleeping free web service."""
from __future__ import annotations

import csv
import io
import os
import urllib.request
from datetime import datetime, timedelta, time

from psycopg.types.json import Jsonb

from .core import IST, STRATEGIES, backtest, signals, valid_symbol
from .credentials import decrypt_saved_key
from .market import KotakMarketData
from .postgres_book import PostgresPaperBook
from .settings import load_config

NIFTY500_URLS = (
    "https://niftyindices.com/IndexConstituent/ind_nifty500list.csv",
    "https://archives.nseindia.com/content/indices/ind_nifty500list.csv",
)
_LOCK_ID = 793781234


class UniverseError(RuntimeError):
    """A public, credential-free reason that index expansion stopped."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def open_remote_book() -> PostgresPaperBook:
    return PostgresPaperBook(host=os.environ["SUPABASE_DB_HOST"], port=int(os.environ["SUPABASE_DB_PORT"]),
                             user=os.environ["SUPABASE_DB_USER"], password=os.environ["SUPABASE_DB_PASSWORD"],
                             dbname=os.environ["SUPABASE_DB_NAME"], initial_cash=load_config()["virtual_capital_inr"])


def load_key(book: PostgresPaperBook) -> str | None:
    encoded = book.load_secret("kotak_consumer_key")
    if encoded:
        try:
            return decrypt_saved_key(encoded)
        except Exception:
            pass
    return os.getenv("KOTAK_CONSUMER_KEY")


def fetch_nifty500(provider: KotakMarketData, now: datetime) -> list[tuple[str, str, str]]:
    content = None
    for url in NIFTY500_URLS:
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 SwingResearch/1.0"})
            with urllib.request.urlopen(request, timeout=25) as response:
                content = response.read(250_000).decode("utf-8-sig")
            break
        except Exception:
            continue
    if content is None:
        raise UniverseError("nifty500_download_failed")
    index_rows = list(csv.DictReader(io.StringIO(content)))
    symbols = {row.get("Symbol", "").strip().upper(): row.get("Industry", "").strip()
               for row in index_rows if row.get("Series", "EQ").strip().upper() == "EQ"
               and valid_symbol(row.get("Symbol", "").strip())}
    if not 450 <= len(symbols) <= 550:
        raise UniverseError("nifty500_invalid_file")
    try:
        instruments = provider.instrument_master()
    except Exception:
        raise UniverseError("kotak_master_failed") from None
    eligible = {}
    for row in instruments:
        symbol = row.get("pSymbolName", "").upper()
        if (symbol in symbols and row.get("pGroup") == "EQ" and row.get("pExchSeg") == "nse_cm"
                and row.get("pSegment") == "CASH" and str(row.get("pTrdSymbol", "")).endswith("-EQ")
                and str(row.get("pSymbol", "")).isdigit()):
            eligible[symbol] = str(row["pSymbol"])
    if len(eligible) < 400:
        raise UniverseError("nifty500_master_mismatch")
    return [(symbol, eligible[symbol], sector) for symbol, sector in symbols.items() if symbol in eligible]


def build_report(book: PostgresPaperBook, now: datetime) -> dict:
    config = load_config()
    costs = config["costs"]
    aggregates = {name: {"trades": 0, "wins": 0, "net_inr": 0.0, "test_trades": 0,
                         "test_wins": 0, "test_net_inr": 0.0} for name in STRATEGIES}
    scan_rows = []
    stock_results = {}
    symbols = [row["symbol"] for row in book.list_market_symbols() if row["candle_count"] >= 220]
    for symbol in symbols:
        bars = book.load_market_candles(symbol)
        if not bars:
            continue
        signal_rows = signals(bars)
        latest = signal_rows[-1]
        scan_rows.append({"symbol": symbol, "score": latest["score"], "signals": latest["strategies"],
                          "close": bars[-1].close, "bar_time": bars[-1].ts.isoformat()})
        held_out_start = bars[int(len(bars) * .8)].ts if len(bars) >= 260 else None
        stock_results[symbol] = {}
        for name in STRATEGIES:
            kwargs = dict(buy_rate=costs["buy_rate"], sell_rate=costs["sell_rate"],
                          fixed_sell=costs["sell_fixed_inr"], slippage=costs["slippage_rate_each_side"],
                          initial_cash=config["virtual_capital_inr"],
                          max_allocation=config["maximum_allocation_per_stock_inr"],
                          risk_fraction=config["risk_per_trade_fraction"])
            all_result = backtest(bars, name, signal_rows=signal_rows, **kwargs)
            row = aggregates[name]
            row["trades"] += all_result["count"]
            row["wins"] += all_result["wins"]
            row["net_inr"] += all_result["net_inr"]
            test_result = None
            if held_out_start:
                test_result = backtest(bars, name, trade_from=held_out_start, signal_rows=signal_rows, **kwargs)
                row["test_trades"] += test_result["count"]
                row["test_wins"] += test_result["wins"]
                row["test_net_inr"] += test_result["net_inr"]
            stock_results[symbol][name] = {
                "trade_count": all_result["count"], "wins": all_result["wins"],
                "win_rate": round(all_result["wins"] / all_result["count"], 3) if all_result["count"] else None,
                "held_out_trade_count": test_result["count"] if test_result else 0,
                "held_out_wins": test_result["wins"] if test_result else 0,
                "held_out_win_rate": round(test_result["wins"] / test_result["count"], 3)
                if test_result and test_result["count"] else None,
            }
    strategy_rows = []
    for name, item in aggregates.items():
        count, test_count = item["trades"], item["test_trades"]
        strategy_rows.append({"strategy": name, "trade_count": count,
                              "win_rate": round(item["wins"] / count, 3) if count else None,
                              "sum_single_stock_net_inr": round(item["net_inr"], 2),
                              "held_out_trade_count": test_count,
                              "held_out_win_rate": round(item["test_wins"] / test_count, 3) if test_count else None,
                              "held_out_net_inr": round(item["test_net_inr"], 2),
                              "status": "candidate_for_manual_review" if test_count >= 30 and item["test_net_inr"] > 0 else "insufficient_evidence",
                              "automatic_paper_enabled": False})
    strategy_rows.sort(key=lambda r: (r["status"] == "candidate_for_manual_review", r["held_out_net_inr"]), reverse=True)
    return {"computed_at": now.isoformat(), "symbol_count": len(symbols),
            "universe_source": "NIFTY 500 constituents when verified, plus manually synced symbols",
            "top_1000_verified": False, "scan": sorted(scan_rows, key=lambda r: r["score"], reverse=True),
            "strategies": strategy_rows, "stock_results": stock_results,
            "warning": "Historical single-stock simulations with illustrative costs. Held-out results are research screens, not a portfolio backtest or authorization for automatic paper entries."}


def run_cycle() -> None:
    """One bounded cycle; safe to retry after sleep or a deployment restart."""
    book = open_remote_book()
    try:
        with book.db.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s) AS acquired", (_LOCK_ID,))
            if not cur.fetchone()["acquired"]:
                return
        try:
            try:
                _run_locked(book)
            except Exception:
                # Leave a visible, safe status if an unexpected provider or
                # database error interrupts the cycle after it has started.
                try:
                    with book.db.cursor() as cur:
                        cur.execute("""UPDATE swing_private.automation_state
                            SET last_finished=%s,last_error='worker_cycle_failed' WHERE id=1""",
                                    (datetime.now(IST),))
                except Exception:
                    pass  # A lost database connection cannot record its own failure.
        finally:
            with book.db.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_ID,))
    finally:
        book.db.close()


def _run_locked(book: PostgresPaperBook) -> None:
    now = datetime.now(IST)
    with book.db.cursor() as cur:
        cur.execute("UPDATE swing_private.automation_state SET last_started=%s,last_error=NULL WHERE id=1", (now,))
    key = load_key(book)
    if not key:
        with book.db.cursor() as cur:
            cur.execute("""UPDATE swing_private.automation_state
                SET last_error='kotak_key_not_saved',last_finished=%s WHERE id=1""", (datetime.now(IST),))
        return
    try:
        provider = KotakMarketData(key)
    except Exception:
        with book.db.cursor() as cur:
            cur.execute("""UPDATE swing_private.automation_state
                SET last_error='kotak_provider_unavailable',last_finished=%s WHERE id=1""", (datetime.now(IST),))
        return
    issues = []
    with book.db.cursor() as cur:
        cur.execute("""SELECT last_universe_attempt,last_research_run,
            COALESCE(NOT (report ? 'stock_results'), true) AS report_needs_upgrade
            FROM swing_private.automation_state WHERE id=1""")
        state = cur.fetchone()
    if not state["last_universe_attempt"] or now - state["last_universe_attempt"].astimezone(IST) >= timedelta(hours=12):
        with book.db.cursor() as cur:
            cur.execute("UPDATE swing_private.automation_state SET last_universe_attempt=%s WHERE id=1", (now,))
        try:
            constituents = fetch_nifty500(provider, now)
            with book.db.transaction():
                with book.db.cursor() as cur:
                    cur.executemany("""INSERT INTO swing_private.research_universe(symbol,token,sector,source,source_date)
                        VALUES(%s,%s,%s,'NIFTY500',%s)
                        ON CONFLICT(symbol) DO UPDATE SET token=excluded.token,sector=excluded.sector,
                        source=excluded.source,source_date=excluded.source_date""",
                        [(symbol, token, sector, now.date()) for symbol, token, sector in constituents])
        except UniverseError as error:
            issues.append(error.code)
        except Exception:
            issues.append("nifty500_expansion_failed")
    with book.db.cursor() as cur:
        cur.execute("""SELECT u.symbol,u.token,i.last_sync_at FROM swing_private.research_universe u
            LEFT JOIN swing_private.market_instruments i ON i.symbol=u.symbol
            WHERE i.last_sync_at IS NULL ORDER BY u.last_attempt NULLS FIRST,u.symbol LIMIT 20""")
        pending = cur.fetchall()
    refreshed = 0
    if not pending and now.weekday() < 5 and now.time() >= time(16, 0):
        with book.db.cursor() as cur:
            cur.execute("""SELECT symbol,token,last_sync_at FROM swing_private.market_instruments
                WHERE last_sync_at::date < %s ORDER BY last_sync_at LIMIT 20""", (now.date(),))
            pending = cur.fetchall()
    for item in pending:
        with book.db.cursor() as cur:
            cur.execute("UPDATE swing_private.research_universe SET last_attempt=%s WHERE symbol=%s",
                        (now, item["symbol"]))
        try:
            start = now - timedelta(days=540 if item["last_sync_at"] is None else 30)
            bars = provider.historical(item["token"], start, now, "D")
            if len(bars) >= (220 if item["last_sync_at"] is None else 1):
                book.save_market_candles(item["symbol"], item["token"], bars, now)
                refreshed += 1
        except Exception:
            issues.append("history_refresh_failed")
    if now.weekday() < 5 and time(9, 15) <= now.time() <= time(15, 45):
        instruments = [row for row in book.list_market_symbols() if row["candle_count"] >= 220]
        for offset in range(0, len(instruments), 50):
            batch = instruments[offset:offset + 50]
            try:
                quotes = provider.quote_snapshot({row["token"]: row["symbol"] for row in batch})
                with book.db.cursor() as cur:
                    cur.executemany("""INSERT INTO swing_private.quote_snapshots(symbol,price,quote_time,checked_at)
                        VALUES(%s,%s,%s,%s) ON CONFLICT(symbol) DO UPDATE SET price=excluded.price,
                        quote_time=excluded.quote_time,checked_at=excluded.checked_at
                        WHERE quote_snapshots.quote_time <= excluded.quote_time""",
                        [(q["symbol"], q["price"], datetime.fromisoformat(q["quote_time"]), now) for q in quotes])
            except Exception:
                issues.append("quote_snapshot_failed")
    if (refreshed or state["report_needs_upgrade"] or not state["last_research_run"]
            or now - state["last_research_run"].astimezone(IST) >= timedelta(hours=24)):
        try:
            report = build_report(book, now)
            with book.db.cursor() as cur:
                cur.execute("UPDATE swing_private.automation_state SET report=%s,last_research_run=%s WHERE id=1",
                            (Jsonb(report), now))
        except Exception:
            issues.append("research_comparison_failed")
    with book.db.cursor() as cur:
        cur.execute("UPDATE swing_private.automation_state SET last_finished=%s,last_error=%s WHERE id=1",
                    (datetime.now(IST), ",".join(sorted(set(issues))) or None))


def automation_status(book) -> dict:
    if not isinstance(book, PostgresPaperBook):
        return {"available": False, "reason": "supabase_unavailable"}
    with book.db.cursor() as cur:
        cur.execute("""SELECT last_started,last_finished,last_error,last_universe_attempt,last_research_run,
            report - 'stock_results' AS report FROM swing_private.automation_state WHERE id=1""")
        row = cur.fetchone()
        cur.execute("SELECT COUNT(*) AS count FROM swing_private.research_universe")
        target_count = cur.fetchone()["count"]
    return {"available": True, "last_started": row["last_started"], "last_finished": row["last_finished"],
            "last_error": row["last_error"], "last_universe_attempt": row["last_universe_attempt"],
            "last_research_run": row["last_research_run"], "target_count": target_count,
            "report": row["report"], "scheduler_guaranteed": False}
