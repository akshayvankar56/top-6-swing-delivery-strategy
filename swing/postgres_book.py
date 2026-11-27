"""Private Supabase Postgres ledger. No public PostgREST tables or broker orders."""
from __future__ import annotations

import math
from datetime import datetime

import certifi
import psycopg
from psycopg.rows import dict_row

from .core import IST, STRATEGIES


class PostgresPaperBook:
    def __init__(self, *, host: str, port: int, user: str, password: str, dbname: str, initial_cash: float = 100000):
        try:
            self.db = psycopg.connect(host=host, port=port, user=user, password=password, dbname=dbname,
                                      sslmode="verify-full", sslrootcert=certifi.where(), connect_timeout=10,
                                      application_name="swing-paper", row_factory=dict_row, autocommit=True)
        except Exception:
            raise RuntimeError("Supabase database connection failed; verify host, network access, and secure settings") from None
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
        except Exception:
            self.db.close()
            raise RuntimeError("Supabase paper-journal initialization failed; verify database permissions") from None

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
