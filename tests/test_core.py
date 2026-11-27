from datetime import datetime, timedelta
import pytest
from fastapi.testclient import TestClient
from swing.core import IST, Candle, PaperBook, atr, backtest, chunks, ema, signals
from swing.demo import candles
from swing.app import app
from swing.live import QuoteStore, load_token_map


def test_indicators_and_history_limits():
    assert ema([1, 2, 3, 4], 3) == [None, None, 2, 3]
    assert len(atr(candles("DEMO-ALPHA", 30))) == 30
    start = datetime(2025, 1, 1, tzinfo=IST)
    spans = list(chunks(start, start + timedelta(days=400), "D"))
    assert len(spans) == 3
    assert spans[0] == ("2025-01-01", "2025-06-29")


def test_paper_book_guards_and_persistence(tmp_path):
    path = tmp_path / "paper.db"
    book = PaperBook(path)
    now = datetime.now(IST)
    with pytest.raises(ValueError, match="ineligible"):
        book.enter("ABC", 100, 95, 110, "vcp", now, now)
    with pytest.raises(ValueError, match="stale"):
        book.enter("ABC", 150, 145, 160, "vcp", now - timedelta(minutes=5), now)
    quantity = book.enter("ABC", 150, 145, 160, "vcp", now, now)
    assert 0 < quantity <= 166
    with pytest.raises(ValueError, match="duplicate"):
        book.enter("ABC", 150, 145, 160, "vcp", now, now)
    assert PaperBook(path).state()["positions"][0]["quantity"] == quantity
    trade = book.on_quote("ABC", 143, now)
    assert trade["reason"] == "stop or gap" and trade["net"] < 0
    assert not book.state()["positions"]


def test_signal_and_backtest_are_research_only():
    bars = candles("DEMO-BETA")
    assert len(signals(bars)) == len(bars)
    result = backtest(bars, "momentum_burst")
    assert result["count"] == len(result["trades"])
    assert "Not eligible" in result["warning"]
    for trade in result["trades"]:
        assert trade["entry_time"] > trade["signal_time"]
        assert trade["entry"] > 100


def test_api_never_claims_live_or_actionable():
    client = TestClient(app)
    health = client.get("/api/health").json()
    assert health["paper_only"] and not health["live_trading_enabled"]
    scan = client.get("/api/scan").json()
    assert scan["actionable"] == []
    assert all(row["source"] == "SYNTHETIC DEMO" for row in scan["research"])
    assert client.get("/api/strategies").json()[0]["automated_paper_enabled"] is False
    assert "PAPER ONLY" in client.get("/").text


def test_live_store_rejects_out_of_order_and_marks_fresh(tmp_path):
    store = QuoteStore(tmp_path / "quotes.db")
    now = datetime.now(IST)
    assert store.ingest("ABC", 150, now)
    assert not store.ingest("ABC", 149, now - timedelta(seconds=1))
    assert store.snapshot()[0]["price"] == 150
    assert store.snapshot()[0]["fresh"]
    mapping = tmp_path / "tokens.csv"
    mapping.write_text("token,symbol\n123,ABC\n456,XYZ\n")
    assert load_token_map(mapping) == {"123": "ABC", "456": "XYZ"}
