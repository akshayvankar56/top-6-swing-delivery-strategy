from __future__ import annotations

import argparse
import getpass
import os
from datetime import datetime, timedelta
from pathlib import Path
from .core import IST, PaperBook, import_csv, valid_symbol
from .market import KotakMarketData, save_candles


def main():
    parser = argparse.ArgumentParser(description="Read-only data import for paper trading research")
    sub = parser.add_subparsers(dest="command", required=True)
    imported = sub.add_parser("import-csv")
    imported.add_argument("symbol")
    imported.add_argument("path", type=Path)
    history = sub.add_parser("history")
    history.add_argument("symbol")
    history.add_argument("token", help="numeric Kotak nse_cm instrument token")
    history.add_argument("--days", type=int, default=365)
    ranked = sub.add_parser("import-universe")
    ranked.add_argument("path", type=Path, help="CSV with symbol,token,market_cap_inr,sector,industry,isin")
    backup = sub.add_parser("backup-journal")
    backup.add_argument("destination", type=Path, help="new SQLite backup filename outside the repository for safekeeping")
    sub.add_parser("master")
    args = parser.parse_args()
    root = Path(os.getenv("SWING_DATA", "data"))
    if args.command == "import-csv":
        if not valid_symbol(args.symbol):
            raise SystemExit("Invalid symbol")
        bars = import_csv(args.path)
        save_candles(root / "candles" / f"{args.symbol}.csv", bars)
        print(f"Imported {len(bars)} candles for {args.symbol} (unverified external source)")
    elif args.command == "history":
        if not valid_symbol(args.symbol):
            raise SystemExit("Invalid symbol")
        provider = KotakMarketData()
        end = datetime.now(IST)
        bars = provider.historical(args.token, end - timedelta(days=args.days), end)
        save_candles(root / "candles" / f"{args.symbol}.csv", bars)
        print(f"Saved {len(bars)} Kotak daily candles for {args.symbol}")
    elif args.command == "import-universe":
        import csv
        with args.path.open(newline="", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        fields = ["symbol", "token", "market_cap_inr", "sector", "industry", "isin"]
        if not rows or any(not all(k in row for k in fields) for row in rows):
            raise SystemExit("Universe CSV must contain symbol,token,market_cap_inr,sector,industry,isin")
        if any(not valid_symbol(row["symbol"]) or not row["token"].isdigit() or float(row["market_cap_inr"]) <= 0 for row in rows):
            raise SystemExit("Invalid universe symbol, token or market cap")
        if len({r["symbol"] for r in rows}) != len(rows):
            raise SystemExit("Duplicate universe symbols")
        rows.sort(key=lambda r: float(r["market_cap_inr"]), reverse=True)
        root.mkdir(parents=True, exist_ok=True)
        with (root / "universe.csv").open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore"); writer.writeheader(); writer.writerows(rows[:1000])
        print(f"Saved {min(1000,len(rows))} ranked rows from user-supplied data; source and point-in-time membership remain unverified")
    elif args.command == "backup-journal":
        book = PaperBook(os.getenv("SWING_DB", str(root / "swing.sqlite3")))
        path = book.backup(args.destination)
        print(f"Created private virtual-journal backup at {path}")
    elif args.command == "master":
        provider = KotakMarketData()
        rows = provider.instrument_master()
        root.mkdir(parents=True, exist_ok=True)
        import csv
        if rows:
            with (root / "kotak_nse_cm_master.csv").open("w", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=rows[0]); writer.writeheader(); writer.writerows(rows)
        print(f"Saved {len(rows)} NSE cash instrument rows; market-cap ranking must be sourced separately")


if __name__ == "__main__":
    main()
