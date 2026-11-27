"""Private Supabase Postgres ledger. No public PostgREST tables or broker orders."""
from __future__ import annotations

import math
import os
from datetime import datetime

import psycopg
from psycopg.rows import dict_row

from .core import Candle, IST, STRATEGIES, valid_symbol


class StorageConnectionError(RuntimeError):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__("Supabase connection failed")


def safe_connection_reason(error: Exception) -> str:
    """Classify failures without returning a DSN, username, or password."""
    state = getattr(error, "sqlstate", None)
    if state == "28P01":
        return "authentication_failed"
    if state == "42501":
        return "permission_denied"
    detail = str(error).lower()
    if any(part in detail for part in ("name or service not known", "could not translate host", "temporary failure in name resolution")):
        return "dns_unavailable"
    if any(part in detail for part in ("certificate verify failed", "ssl error", "tls")):
        return "tls_failed"
    if any(part in detail for part in ("timed out", "timeout", "network is unreachable", "no route to host")):
        return "network_unavailable"
    return "connection_unavailable"


class PostgresPaperBook:
    def __init__(self, *, host: str, port: int, user: str, password: str, dbname: str, initial_cash: float = 100000):
        try:
            # Supabase's project certificate is not in the public certifi bundle.
            # Use their documented encrypted default until its CA file is supplied.
            ca_path = os.getenv("SUPABASE_DB_SSLROOTCERT")
            self.db = psycopg.connect(host=host, port=port, user=user, password=password, dbname=dbname,
                                      sslmode="verify-full" if ca_path else "require", sslrootcert=ca_path,
                                      connect_timeout=10,
                                      application_name="swing-paper", row_factory=dict_row, autocommit=True)
        except Exception as error:
            raise StorageConnectionError(safe_connection_reason(error)) from None
        try:
            with self.db.transaction():
                with self.db.cursor() as cur:
                    cur.execute("CREATE SCHEMA IF NOT EXISTS swing_private")
                    cur.execute("""CREATE TABLE IF NOT EXISTS swing_private.paper_account(
                    id INTEGER PRIMARY KEY CHECK(id=1), cash DOUBLE PRECISION NOT NULL, initial_cash DOUBLE PRECISION NOT NULL)""")
                    cur.execute("""CREATE TABLE IF NOT EXISTS swing_private.paper_positions(
                    symbol TEXT PRIMARY KEY, quantity INTEGER NOT NULL, entry DOUBLE PRECISION NOT NULL,
                    stop DOUBLE PRECISION NOT NULL, target DOUBLE PRECISION NOT NULL, opened_at TIMESTAMPTZ NOT NULL,
                    strategy TEXT NOT NULL, buy_rate DOUBLE PRECISION NOT NULL DEFAULT 0.0015)""")
                    cur.execute("ALTER TABLE swing_private.paper_positions ADD COLUMN IF NOT EXISTS buy_rate DOUBLE PRECISION NOT NULL DEFAULT 0.0015")
                    cur.execute("""CREATE TABLE IF NOT EXISTS swing_private.paper_trades(
                    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY, symbol TEXT NOT NULL, quantity INTEGER NOT NULL,
                    entry DOUBLE PRECISION NOT NULL, exit DOUBLE PRECISION NOT NULL, gross DOUBLE PRECISION NOT NULL,
                    charges DOUBLE PRECISION NOT NULL, net DOUBLE PRECISION NOT NULL, reason TEXT NOT NULL,
                    opened_at TIMESTAMPTZ NOT NULL, closed_at TIMESTAMPTZ NOT NULL, strategy TEXT NOT NULL)""")
                    cur.execute("INSERT INTO swing_private.paper_account VALUES(1,%s,%s) ON CONFLICT(id) DO NOTHING",
                                (initial_cash, initial_cash))
                    cur.execute("""CREATE TABLE IF NOT EXISTS swing_private.market_candles(
                        symbol TEXT NOT NULL, ts TIMESTAMPTZ NOT NULL, open DOUBLE PRECISION NOT NULL,
                        high DOUBLE PRECISION NOT NULL, low DOUBLE PRECISION NOT NULL, close DOUBLE PRECISION NOT NULL,
                        volume BIGINT NOT NULL, source TEXT NOT NULL, PRIMARY KEY(symbol,ts))""")
                    cur.execute("""CREATE TABLE IF NOT EXISTS swing_private.market_instruments(
                        symbol TEXT PRIMARY KEY, token TEXT NOT NULL, last_sync_at TIMESTAMPTZ NOT NULL)""")
                    cur.execute("""CREATE TABLE IF NOT EXISTS swing_private.integration_secrets(
                        name TEXT PRIMARY KEY, ciphertext TEXT NOT NULL, saved_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
                    cur.execute("""CREATE TABLE IF NOT EXISTS swing_private.research_universe(
                        symbol TEXT PRIMARY KEY, token TEXT NOT NULL, sector TEXT,
                        source TEXT NOT NULL, source_date DATE NOT NULL, last_attempt TIMESTAMPTZ)""")
                    cur.execute("ALTER TABLE swing_private.research_universe ADD COLUMN IF NOT EXISTS last_attempt TIMESTAMPTZ")
                    cur.execute("""CREATE TABLE IF NOT EXISTS swing_private.quote_snapshots(
                        symbol TEXT PRIMARY KEY, price DOUBLE PRECISION NOT NULL,
                        quote_time TIMESTAMPTZ NOT NULL, checked_at TIMESTAMPTZ NOT NULL)""")
                    cur.execute("""CREATE TABLE IF NOT EXISTS swing_private.automation_state(
                        id INTEGER PRIMARY KEY CHECK(id=1), last_started TIMESTAMPTZ,
                        last_finished TIMESTAMPTZ, last_error TEXT, last_universe_attempt TIMESTAMPTZ,
                        last_research_run TIMESTAMPTZ, report JSONB)""")
                    cur.execute("INSERT INTO swing_private.automation_state(id) VALUES(1) ON CONFLICT DO NOTHING")
        except Exception as error:
            self.db.close()
            raise StorageConnectionError(safe_connection_reason(error)) from None

    def save_secret(self, name: str, ciphertext: str) -> None:
        if name != "kotak_consumer_key":
            raise ValueError("unsupported secret")
        with self.db.cursor() as cur:
            cur.execute("""INSERT INTO swing_private.integration_secrets(name,ciphertext) VALUES(%s,%s)
                ON CONFLICT(name) DO UPDATE SET ciphertext=excluded.ciphertext,saved_at=now()""", (name, ciphertext))
            cur.execute("""UPDATE swing_private.automation_state SET last_error=NULL
                WHERE id=1 AND last_error='kotak_key_not_saved'""")

    def load_secret(self, name: str) -> str | None:
        if name != "kotak_consumer_key":
            raise ValueError("unsupported secret")
        with self.db.cursor() as cur:
            cur.execute("SELECT ciphertext FROM swing_private.integration_secrets WHERE name=%s", (name,))
            row = cur.fetchone()
        return row["ciphertext"] if row else None

    def delete_secret(self, name: str) -> None:
        if name != "kotak_consumer_key":
            raise ValueError("unsupported secret")
        with self.db.cursor() as cur:
            cur.execute("DELETE FROM swing_private.integration_secrets WHERE name=%s", (name,))

    def save_market_candles(self, symbol: str, token: str, bars: list[Candle], synced_at: datetime) -> None:
        if not valid_symbol(symbol) or not token.isdigit() or not bars or synced_at.tzinfo is None:
            raise ValueError("invalid market data")
        with self.db.transaction():
            with self.db.cursor() as cur:
                cur.executemany("""INSERT INTO swing_private.market_candles
                    (symbol,ts,open,high,low,close,volume,source) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT(symbol,ts) DO UPDATE SET open=excluded.open,high=excluded.high,low=excluded.low,
                    close=excluded.close,volume=excluded.volume,source=excluded.source""",
                    [(symbol, b.ts, b.open, b.high, b.low, b.close, b.volume, "KOTAK_HISTORICAL_UNADJUSTED") for b in bars])
                cur.execute("""INSERT INTO swing_private.market_instruments(symbol,token,last_sync_at) VALUES(%s,%s,%s)
                    ON CONFLICT(symbol) DO UPDATE SET token=excluded.token,last_sync_at=excluded.last_sync_at""",
                    (symbol, token, synced_at))

    def list_market_symbols(self) -> list[dict]:
        with self.db.cursor() as cur:
            cur.execute("""SELECT i.symbol,i.token,i.last_sync_at,COUNT(c.ts) AS candle_count,MAX(c.ts) AS latest_candle
                FROM swing_private.market_instruments i LEFT JOIN swing_private.market_candles c ON c.symbol=i.symbol
                GROUP BY i.symbol,i.token,i.last_sync_at ORDER BY i.symbol""")
            rows = cur.fetchall()
        for row in rows:
            for key in ("last_sync_at", "latest_candle"):
                if isinstance(row[key], datetime):
                    row[key] = row[key].isoformat()
        return rows

    def load_market_candles(self, symbol: str) -> list[Candle]:
        if not valid_symbol(symbol):
            raise ValueError("invalid symbol")
        with self.db.cursor() as cur:
            cur.execute("""SELECT ts,open,high,low,close,volume FROM swing_private.market_candles
                WHERE symbol=%s ORDER BY ts""", (symbol,))
            rows = cur.fetchall()
        return [Candle(r["ts"].astimezone(IST), r["open"], r["high"], r["low"], r["close"], r["volume"]) for r in rows]

    def latest_quote_snapshots(self) -> dict[str, dict]:
        with self.db.cursor() as cur:
            cur.execute("SELECT symbol,price,quote_time,checked_at FROM swing_private.quote_snapshots")
            return {row["symbol"]: row for row in cur.fetchall()}

    def stock_strategy_results(self, symbol: str) -> dict:
        if not valid_symbol(symbol):
            raise ValueError("invalid symbol")
        with self.db.cursor() as cur:
            cur.execute("""SELECT report->'stock_results'->%s AS results,
                report->>'computed_at' AS computed_at
                FROM swing_private.automation_state WHERE id=1""", (symbol,))
            row = cur.fetchone()
        return {"results": row["results"] or {}, "computed_at": row["computed_at"]} if row else {"results": {}, "computed_at": None}

    def all_stock_strategy_results(self) -> dict:
        with self.db.cursor() as cur:
            cur.execute("SELECT report->'stock_results' AS results FROM swing_private.automation_state WHERE id=1")
            row = cur.fetchone()
        return (row["results"] or {}) if row else {}

    def save_quote_snapshots(self, quotes: list[dict], checked_at: datetime) -> None:
        with self.db.cursor() as cur:
            cur.executemany("""INSERT INTO swing_private.quote_snapshots(symbol,price,quote_time,checked_at)
                VALUES(%s,%s,%s,%s) ON CONFLICT(symbol) DO UPDATE SET price=excluded.price,
                quote_time=excluded.quote_time,checked_at=excluded.checked_at
                WHERE quote_snapshots.quote_time <= excluded.quote_time""",
                [(q["symbol"], q["price"], datetime.fromisoformat(q["quote_time"]), checked_at) for q in quotes])

    def state(self) -> dict:
        with self.db.cursor() as cur:
            cur.execute("SELECT cash,initial_cash FROM swing_private.paper_account WHERE id=1")
            account = cur.fetchone()
            cur.execute("SELECT * FROM swing_private.paper_positions ORDER BY symbol")
            positions = cur.fetchall()
            cur.execute("SELECT * FROM swing_private.paper_trades ORDER BY id DESC LIMIT 100")
            trades = cur.fetchall()
        for row in positions + trades:
            for key in ("opened_at", "closed_at"):
                if key in row and isinstance(row[key], datetime):
                    row[key] = row[key].isoformat()
        return {"cash": round(account["cash"], 2), "initial_cash": account["initial_cash"],
                "positions": positions, "trades": trades}

    def enter(self, symbol: str, price: float, stop: float, target: float, strategy: str, quote_time: datetime,
              now: datetime, max_age: int = 120, max_allocation: float = 25000, risk_fraction: float = .005,
              buy_rate: float = .0015, max_positions: int = 8) -> int:
        if strategy not in STRATEGIES or price <= 100 or not (0 < stop < price < target):
            raise ValueError("invalid or ineligible entry")
        if quote_time.tzinfo is None or now.tzinfo is None or abs((now - quote_time).total_seconds()) > max_age:
            raise ValueError("stale quote")
        with self.db.transaction():
            with self.db.cursor() as cur:
                cur.execute("SELECT cash FROM swing_private.paper_account WHERE id=1 FOR UPDATE")
                cash = cur.fetchone()["cash"]
                cur.execute("SELECT * FROM swing_private.paper_positions")
                positions = cur.fetchall()
                if any(p["symbol"] == symbol for p in positions):
                    raise ValueError("duplicate position")
                if len(positions) >= max_positions:
                    raise ValueError("position limit")
                equity = cash + sum(p["quantity"] * p["entry"] for p in positions)
                quantity = min(math.floor(cash / (price * (1 + buy_rate))), math.floor(max_allocation / price),
                               math.floor(equity * risk_fraction / (price - stop + price * buy_rate)))
                if quantity < 1:
                    raise ValueError("insufficient cash or risk budget")
                cur.execute("UPDATE swing_private.paper_account SET cash=cash-%s WHERE id=1", (quantity * price * (1 + buy_rate),))
                cur.execute("INSERT INTO swing_private.paper_positions VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
                            (symbol, quantity, price, stop, target, now, strategy, buy_rate))
        return quantity

    def exit(self, symbol: str, price: float, reason: str, now: datetime, sell_rate: float = .0015, fixed_sell: float = 15) -> dict:
        if price <= 0:
            raise ValueError("invalid price")
        with self.db.transaction():
            with self.db.cursor() as cur:
                cur.execute("SELECT * FROM swing_private.paper_positions WHERE symbol=%s FOR UPDATE", (symbol,))
                position = cur.fetchone()
                if position is None:
                    raise ValueError("no open position")
                gross = position["quantity"] * (price - position["entry"])
                charges = position["quantity"] * (position["entry"] * position["buy_rate"] + price * sell_rate) + fixed_sell
                net = gross - charges
                cur.execute("UPDATE swing_private.paper_account SET cash=cash+%s WHERE id=1",
                            (position["quantity"] * price * (1 - sell_rate) - fixed_sell,))
                cur.execute("""INSERT INTO swing_private.paper_trades
                    (symbol,quantity,entry,exit,gross,charges,net,reason,opened_at,closed_at,strategy)
                    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
                            (symbol, position["quantity"], position["entry"], price, gross, charges, net, reason,
                             position["opened_at"], now, position["strategy"]))
                trade = cur.fetchone()
                cur.execute("DELETE FROM swing_private.paper_positions WHERE symbol=%s", (symbol,))
        for key in ("opened_at", "closed_at"):
            trade[key] = trade[key].isoformat()
        return trade

    def raise_stop(self, symbol: str, proposed: float) -> float:
        with self.db.transaction():
            with self.db.cursor() as cur:
                cur.execute("SELECT stop,target FROM swing_private.paper_positions WHERE symbol=%s FOR UPDATE", (symbol,))
                position = cur.fetchone()
                if position is None:
                    raise ValueError("no open position")
                if not position["stop"] <= proposed < position["target"]:
                    raise ValueError("stop cannot move lower or beyond target")
                cur.execute("UPDATE swing_private.paper_positions SET stop=%s WHERE symbol=%s", (proposed, symbol))
        return proposed

    def on_quote(self, symbol: str, price: float, now: datetime, sell_rate: float = .0015, fixed_sell: float = 15,
                 slippage: float = .001) -> dict | None:
        with self.db.cursor() as cur:
            cur.execute("SELECT stop,target FROM swing_private.paper_positions WHERE symbol=%s", (symbol,))
            position = cur.fetchone()
        if position is None:
            return None
        if price <= position["stop"]:
            return self.exit(symbol, price * (1 - slippage), "stop or gap", now, sell_rate, fixed_sell)
        if price >= position["target"]:
            return self.exit(symbol, price * (1 - slippage), "target", now, sell_rate, fixed_sell)
        return None
