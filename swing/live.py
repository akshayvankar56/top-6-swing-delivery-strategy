"""Independent read-only live feed process; paper exits use observed quotes only."""
from __future__ import annotations

import argparse
import asyncio
import csv
import getpass
import os
import sqlite3
from datetime import datetime
from pathlib import Path

from .core import IST, PaperBook
from .market import KotakMarketData
from .settings import load_config
from .storage import UnavailablePaperBook, open_book, storage_mode


class QuoteStore:
    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS live_quotes(symbol TEXT PRIMARY KEY, price REAL NOT NULL, received_at TEXT NOT NULL)")
        self.db.commit()

    def ingest(self, symbol: str, price: float, stamp: datetime) -> bool:
        if price <= 0 or stamp.tzinfo is None:
            return False
        existing = self.db.execute("SELECT received_at FROM live_quotes WHERE symbol=?", (symbol,)).fetchone()
        if existing and datetime.fromisoformat(existing[0]) >= stamp:
            return False
        with self.db:
            self.db.execute("INSERT INTO live_quotes VALUES(?,?,?) ON CONFLICT(symbol) DO UPDATE SET price=excluded.price, received_at=excluded.received_at", (symbol, price, stamp.isoformat()))
        return True

    def snapshot(self, max_age: int = 120) -> list[dict]:
        now = datetime.now(IST)
        rows = []
        for row in self.db.execute("SELECT * FROM live_quotes ORDER BY symbol"):
            obj = dict(row)
            obj["fresh"] = 0 <= (now - datetime.fromisoformat(obj["received_at"])).total_seconds() <= max_age
            obj["exchange_time"] = obj.pop("received_at")
            rows.append(obj)
        return rows


def load_token_map(path: Path) -> dict[str, str]:
    """Explicit vetted mapping, not an assumed top 1000 list."""
    with path.open(newline="", encoding="utf-8-sig") as file:
        rows = list(csv.DictReader(file))
    mapping = {}
    for row in rows:
        token, symbol = row["token"].strip(), row["symbol"].strip()
        if not token.isdigit() or not symbol or token in mapping:
            raise ValueError("token map needs unique numeric nse_cm tokens and nonempty symbols")
        mapping[token] = symbol
    if len(mapping) > 3000:
        raise ValueError("more than 3000 SFeed tokens")
    return mapping


def main():
    parser = argparse.ArgumentParser(description="Kotak live market data, paper-only")
    parser.add_argument("--tokens", type=Path, required=True, help="CSV with token,symbol columns")
    args = parser.parse_args()
    mapping = load_token_map(args.tokens)
    if not mapping:
        raise SystemExit("Token map is empty")
    provider = KotakMarketData()
    mobile = os.getenv("KOTAK_MOBILE_NUMBER")
    ucc = os.getenv("KOTAK_UCC")
    if not mobile or not ucc:
        raise SystemExit("Set KOTAK_MOBILE_NUMBER and KOTAK_UCC in the process environment")
    provider.authenticate(mobile, ucc, getpass.getpass("Current Kotak TOTP: "), getpass.getpass("Kotak MPIN: "))
    quotes = QuoteStore(os.getenv("SWING_DB", "data/swing.sqlite3"))
    config = load_config()
    if storage_mode() == "incomplete_supabase_config":
        raise SystemExit("Supabase settings are incomplete; live paper worker is paused")
    book = open_book(os.getenv("SWING_DB", "data/swing.sqlite3"), initial_cash=config["virtual_capital_inr"])
    if isinstance(book, UnavailablePaperBook):
        raise SystemExit("Supabase database is unavailable; live paper worker is paused")

    def on_price(symbol: str, price: float, stamp: datetime):
        if quotes.ingest(symbol, price, stamp):
            book.on_quote(symbol, price, stamp, config["costs"]["sell_rate"], config["costs"]["sell_fixed_inr"],
                          config["costs"]["slippage_rate_each_side"])

    asyncio.run(provider.stream(mapping, on_price))


if __name__ == "__main__":
    main()
