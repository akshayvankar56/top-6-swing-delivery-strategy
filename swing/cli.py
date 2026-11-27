from __future__ import annotations

import argparse
import getpass
import os
from datetime import datetime, timedelta
from pathlib import Path
from .core import IST, import_csv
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
    sub.add_parser("master")
    args = parser.parse_args()
    root = Path(os.getenv("SWING_DATA", "data"))
    if args.command == "import-csv":
        bars = import_csv(args.path)
        save_candles(root / "candles" / f"{args.symbol}.csv", bars)
        print(f"Imported {len(bars)} candles for {args.symbol} (unverified external source)")
    elif args.command == "history":
        provider = KotakMarketData()
        end = datetime.now(IST)
        bars = provider.historical(args.token, end - timedelta(days=args.days), end)
        save_candles(root / "candles" / f"{args.symbol}.csv", bars)
        print(f"Saved {len(bars)} Kotak daily candles for {args.symbol}")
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
