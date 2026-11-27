"""Read-only Kotak market data adapter. This module has no trading API calls."""
from __future__ import annotations

import asyncio
import csv
import io
import math
import os
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from .core import Candle, IST, chunks


class KotakMarketData:
    def __init__(self, consumer_key: str | None = None):
        key = consumer_key or os.getenv("KOTAK_CONSUMER_KEY")
        if not key:
            raise ValueError("KOTAK_CONSUMER_KEY is required for authenticated market data")
        from neo_api_client import NeoAPI
        self.client = NeoAPI(consumer_key=key, environment="prod")

    def probe_consumer_key(self) -> bool:
        """A real, read-only request; does not authenticate a trading session."""
        result = self.client.scrip_master(exchange_segment="nse_cm")
        return isinstance(result, str) and result.startswith("https://")

    def resolve_equity_token(self, symbol: str) -> str:
        """Resolve one exact NSE cash EQ share from the official scrip master."""
        result = self.client.search_scrip(exchange_segment="nse_cm", symbol=symbol)
        if not isinstance(result, list):
            raise RuntimeError("Kotak scrip search did not return instruments")
        matches = [row for row in result if row.get("pSymbolName", "").upper() == symbol.upper()
                   and row.get("pGroup") == "EQ" and row.get("pExchSeg") == "nse_cm"
                   and row.get("pSegment") == "CASH" and str(row.get("pTrdSymbol", "")).endswith("-EQ")]
        if len(matches) != 1 or not str(matches[0].get("pSymbol", "")).isdigit():
            raise RuntimeError("No unique NSE cash EQ instrument found")
        return str(matches[0]["pSymbol"])

    def quote_snapshot(self, token_to_symbol: dict[str, str]) -> list[dict]:
        """Read current Kotak snapshots (up to 50); reject mismatched and invalid rows."""
        if not token_to_symbol or len(token_to_symbol) > 50 or any(not t.isdigit() for t in token_to_symbol):
            raise ValueError("1 to 50 numeric NSE cash tokens required")
        reply = self.client.quotes(
            instrument_tokens=[{"instrument_token": token, "exchange_segment": "nse_cm"} for token in token_to_symbol],
            quote_type="all")
        if not isinstance(reply, list):
            raise RuntimeError("Kotak did not return quote rows")
        rows = []
        for item in reply:
            if not isinstance(item, dict):
                continue
            token = str(item.get("exchange_token", ""))
            if token not in token_to_symbol or item.get("exchange") != "nse_cm":
                continue
            try:
                price = float(item["ltp"])
                stamp = datetime.fromtimestamp(int(item["lstup_time"]), IST)
            except (ValueError, TypeError, KeyError, OverflowError):
                continue
            if price <= 0 or not math.isfinite(price):
                continue
            age_seconds = (datetime.now(IST) - stamp).total_seconds()
            rows.append({"symbol": token_to_symbol[token], "price": price, "quote_time": stamp.isoformat(),
                         "fresh": 0 <= age_seconds <= 120, "age_seconds": round(age_seconds)})
        return rows

    def authenticate(self, mobile_number: str, ucc: str, totp: str, mpin: str) -> None:
        """Call with interactive inputs; never persist or log the codes."""
        login = self.client.totp_login(mobile_number=mobile_number, ucc=ucc, totp=totp)
        if not login or str(login.get("status", "")).lower() in {"error", "failed"}:
            raise RuntimeError("Kotak TOTP authentication failed")
        validation = self.client.totp_validate(mpin=mpin)
        if not validation or str(validation.get("status", "")).lower() in {"error", "failed"}:
            raise RuntimeError("Kotak MPIN validation failed")

    def instrument_master(self) -> list[dict]:
        url = self.client.scrip_master(exchange_segment="nse_cm")
        if not isinstance(url, str) or not url.startswith("https://"):
            raise RuntimeError("Kotak did not return an NSE cash master URL")
        with urllib.request.urlopen(url, timeout=30) as response:
            return list(csv.DictReader(io.StringIO(response.read().decode("utf-8-sig"))))

    def historical(self, token: str, start: datetime, end: datetime, interval: str = "D") -> list[Candle]:
        if not str(token).isdigit():
            raise ValueError("numeric NSE cash token required")
        candles: dict[datetime, Candle] = {}
        for first, last in chunks(start, end, interval):
            for attempt in range(4):
                reply = self.client.historical_data(neosymbol=f"nse_cm|{token}", interval=interval,
                                                    from_date=first, to_date=last)
                if str(reply.get("status", "")).lower() == "success":
                    break
                if attempt == 3:
                    raise RuntimeError(f"historical request failed for {first} to {last}: {reply.get('fault', {}).get('code', 'unknown')}")
                retry = reply.get("rateLimit", {}).get("Retry-After")
                time.sleep(min(60, int(retry)) if retry and str(retry).isdigit() else 2 ** attempt)
            for row in reply.get("data", {}).get("candles", []):
                stamp = datetime.fromisoformat(row[0]).astimezone(IST)
                candles[stamp] = Candle(stamp, *map(float, row[1:5]), int(row[5]))
            time.sleep(.05)
        return [candles[t] for t in sorted(candles)]

    async def stream(self, token_to_symbol: dict[str, str], on_price: Callable[[str, float, datetime], None]) -> None:
        """SFeed auto reconnects and resubscribes; reject stale/out-of-order updates."""
        from neo_api_client.websocket.feed import WsToken, SFeedScrip
        if len(token_to_symbol) > 3000:
            raise ValueError("SFeed documented limit is 3000 tokens")
        seen: dict[str, datetime] = {}
        while True:
            try:
                async with self.client.create_websocket() as ws:
                    tokens = list(token_to_symbol)
                    for start in range(0, len(tokens), 250):
                        await ws.subscribe_scrips([WsToken("nse_cm", t) for t in tokens[start:start + 250]])
                        await asyncio.sleep(.1)
                    async for message in ws:
                        if not isinstance(message, SFeedScrip):
                            continue
                        token = str(message.instrument_token)
                        if token not in token_to_symbol or message.last_traded_price is None:
                            continue
                        epoch = message.last_update_time or message.last_trade_time
                        if not epoch or epoch <= 0:
                            continue
                        stamp = datetime.fromtimestamp(epoch, IST)
                        if abs((datetime.now(IST) - stamp).total_seconds()) > 120:
                            continue
                        if stamp <= seen.get(token, datetime.min.replace(tzinfo=IST)):
                            continue
                        seen[token] = stamp
                        on_price(token_to_symbol[token], float(message.last_traded_price), stamp)
            except asyncio.CancelledError:
                raise
            except Exception:
                # The caller's health monitor must mark data stale while disconnected.
                await asyncio.sleep(5)


def save_candles(path: Path, bars: list[Candle]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        for b in bars:
            writer.writerow([b.ts.isoformat(), b.open, b.high, b.low, b.close, b.volume])
