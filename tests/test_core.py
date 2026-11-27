from datetime import datetime, timedelta
import base64
import pytest
from fastapi.testclient import TestClient
from swing.core import IST, Candle, PaperBook, atr, backtest, chunks, ema, signals
from swing.demo import candles
from swing.app import app
from swing.live import QuoteStore, load_token_map
from swing.research import chronological_validation, confirmed_swings
from swing.settings import load_config
from swing.paper import PaperEngine
from swing.market import KotakMarketData, save_candles
from swing.credentials import encrypt_key, decrypt_key, storage_passphrase, decrypt_saved_key
from swing.storage import storage_mode, open_book, UnavailablePaperBook
import importlib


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
    backup = book.backup(tmp_path / "journal-copy.db")
    assert PaperBook(backup).state()["trades"][0]["symbol"] == "ABC"
    with pytest.raises(FileExistsError):
        book.backup(backup)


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
    heatmap = client.get("/api/heatmap").json()
    assert heatmap["stocks"] and all(row["source"] == "SYNTHETIC DEMO" for row in heatmap["stocks"])
    leaderboard = client.get("/api/leaderboard").json()
    assert leaderboard["source"] == "SYNTHETIC DEMO"
    assert all(row["automatic_paper_enabled"] is False for row in leaderboard["rows"])
    report = client.get("/api/report.csv")
    assert report.status_code == 200 and "symbol,source" in report.text
    assert "SYNTHETIC DEMO" in report.text
    assert report.headers["X-Report-Status"] == "research-only-not-live-verified"
    assert "PAPER ONLY" in client.get("/").text


def test_local_demo_does_not_use_supabase_automation_queries(tmp_path, monkeypatch):
    module = importlib.import_module("swing.app")
    monkeypatch.setattr(module, "BOOK", PaperBook(tmp_path / "local.db"))
    client = TestClient(app)
    assert client.get("/api/automation").json()["available"] is False
    assert client.get("/api/leaderboard").json()["source"] == "SYNTHETIC DEMO"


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


def test_validation_keeps_test_period_isolated_and_inactive():
    bars = candles("DEMO-GAMMA")
    result = chronological_validation(bars, "momentum_burst")
    assert result["automatic_activation"] is False
    assert result["status"] == "sample_insufficient"
    assert sum(result["windows"][name]["count"] for name in ("training", "validation", "untouched_test")) >= 0
    for trade in result["windows"]["untouched_test"]["trades"]:
        assert trade["entry_time"] >= bars[256].ts.isoformat()


def test_swings_are_confirmed_after_pivot():
    zones = confirmed_swings(candles("DEMO-DELTA"))
    assert all(x["confirmed_time"] > x["pivot_time"] for x in zones["swing_highs"] + zones["swing_lows"])
    assert "hidden orders" in zones["warning"]


def test_config_rejects_real_trading(tmp_path):
    assert load_config()["paper_only"] is True
    config = tmp_path / "config.yaml"
    config.write_text("mode: demo\npaper_only: false\nstrategy_activation: research_only\n")
    with pytest.raises(ValueError, match="paper_only"):
        load_config(config)


def test_paper_entry_requires_market_and_explicit_validation(tmp_path):
    book = PaperBook(tmp_path / "engine.db")
    engine = PaperEngine(book, approved={"vcp"})
    now = datetime(2026, 11, 27, 11, 0, tzinfo=IST)
    signal = {"strategies": ["vcp"], "status": "research signal", "entry": 150, "stop": 145, "target": 165}
    assert engine.consider("ABC", signal, 150, now, now)["entered"] is False
    assert engine.consider("ABC", signal, 150, now, now, market_open=True)["reason"] == "signal not validated"
    signal["status"] = "validated"
    fill = engine.consider("ABC", signal, 150, now, now, market_open=True)
    assert fill["entered"] and fill["mode"] == "VIRTUAL ONLY"
    with pytest.raises(ValueError, match="lower"):
        book.raise_stop("ABC", 144)
    assert book.raise_stop("ABC", 150.15) == 150.15


def test_imported_history_appears_in_research_views(tmp_path, monkeypatch):
    module = importlib.import_module("swing.app")
    monkeypatch.setattr(module, "DATA", tmp_path)
    save_candles(tmp_path / "candles" / "ACME.csv", candles("DEMO-ALPHA"))
    (tmp_path / "universe.csv").write_text("symbol,token,market_cap_inr,sector,industry,isin\nACME,123,1000000,Technology,Software,TEST\n")
    client = TestClient(app)
    scan = client.get("/api/scan").json()
    assert any(row["symbol"] == "ACME" and row["source"] == "IMPORTED HISTORICAL" for row in scan["research"])
    heatmap = client.get("/api/heatmap").json()
    assert heatmap["sectors"][0]["sector"] == "Technology"
    assert client.get("/api/chart/../etc/passwd").status_code != 200


def test_entry_price_rule_uses_next_actual_open(monkeypatch):
    module = importlib.import_module("swing.core")
    start = datetime(2025, 1, 1, tzinfo=IST)
    bars = [Candle(start + timedelta(days=i), 110, 112, 108, 110, 100000) for i in range(70)]
    bars[61] = Candle(start + timedelta(days=61), 99, 110, 98, 105, 100000)
    fake = [{"strategies": [], "stop": 90} for _ in bars]
    fake[60]["strategies"] = ["momentum_burst"]
    monkeypatch.setattr(module, "signals", lambda _: fake)
    assert backtest(bars, "momentum_burst")["count"] == 0
    bars[61] = Candle(start + timedelta(days=61), 101, 110, 99, 105, 100000)
    assert backtest(bars, "momentum_burst")["count"] == 1


def test_kotak_button_endpoint_probes_without_exposing_key(monkeypatch):
    module = importlib.import_module("swing.app")
    seen = []
    class FakeProvider:
        def __init__(self, key):
            seen.append(key)
        def probe_consumer_key(self):
            return True
    monkeypatch.setattr(module, "KotakMarketData", FakeProvider)
    client = TestClient(app)
    response = client.post("/api/kotak/test", json={"consumer_key": "sample-private-key"})
    assert response.status_code == 200 and response.json()["connected"] is True
    assert seen == ["sample-private-key"]
    assert "sample-private-key" not in response.text
    assert response.headers["Cache-Control"] == "no-store"
    class BrokenProvider(FakeProvider):
        def probe_consumer_key(self):
            raise RuntimeError("sample-private-key")
    monkeypatch.setattr(module, "KotakMarketData", BrokenProvider)
    response = client.post("/api/kotak/test", json={"consumer_key": "sample-private-key"})
    assert response.json()["connected"] is False
    assert "sample-private-key" not in response.text


def test_kotak_history_replaces_demo_only_after_durable_save(monkeypatch):
    module = importlib.import_module("swing.app")
    saved = {}
    bars = candles("DEMO-ALPHA")
    class FakeBook:
        def list_market_symbols(self):
            return [{"symbol": "RELIANCE", "candle_count": len(bars)}] if saved else []
        def save_market_candles(self, symbol, token, rows, synced_at):
            saved.update(symbol=symbol, token=token, bars=rows)
        def load_market_candles(self, symbol):
            assert symbol == saved["symbol"]
            return saved["bars"]
        def state(self):
            return {"cash": 100000, "positions": [], "trades": []}
    class FakeProvider:
        def __init__(self, key):
            assert key == "sample-private-key"
        def resolve_equity_token(self, symbol):
            assert symbol == "RELIANCE"
            return "123"
        def historical(self, token, start, end, interval):
            assert token == "123" and interval == "D"
            return bars
    monkeypatch.setattr(module, "BOOK", FakeBook())
    monkeypatch.setattr(module, "KotakMarketData", FakeProvider)
    client = TestClient(app)
    assert client.get("/api/health").json()["mode"] == "demo"
    response = client.post("/api/kotak/sync-history", json={"symbol": "RELIANCE", "consumer_key": "sample-private-key"})
    assert response.status_code == 200 and response.json()["candle_count"] == len(bars)
    assert "sample-private-key" not in response.text
    assert client.get("/api/health").json()["mode"] == "kotak_historical_research"
    assert client.get("/api/universe").json()["demo_symbols"] == []
    scan = client.get("/api/scan").json()["research"]
    assert len(scan) == 1 and scan[0]["symbol"] == "RELIANCE"
    assert scan[0]["source"].startswith("KOTAK HISTORICAL")
    assert client.get("/api/scan").json()["actionable"] == []


def test_kotak_token_resolver_accepts_only_exact_cash_equity():
    provider = object.__new__(KotakMarketData)
    class FakeClient:
        def search_scrip(self, exchange_segment, symbol):
            assert exchange_segment == "nse_cm" and symbol == "RELIANCE"
            return [
                {"pSymbolName": "RELIANCE", "pGroup": "EQ", "pExchSeg": "nse_cm", "pSegment": "CASH", "pTrdSymbol": "RELIANCE-EQ", "pSymbol": "2885"},
                {"pSymbolName": "RELIANCE", "pGroup": "BE", "pExchSeg": "nse_cm", "pSegment": "CASH", "pTrdSymbol": "RELIANCE-BE", "pSymbol": "9999"},
            ]
    provider.client = FakeClient()
    assert provider.resolve_equity_token("RELIANCE") == "2885"


def test_saved_kotak_key_is_encrypted_and_can_be_removed(monkeypatch):
    module = importlib.import_module("swing.app")
    saved = {}
    class FakeBook:
        def save_secret(self, name, ciphertext):
            saved[name] = ciphertext
        def load_secret(self, name):
            return saved.get(name)
        def delete_secret(self, name):
            saved.pop(name, None)
        def save_market_candles(self, *args):
            pass
        def list_market_symbols(self):
            return []
    class FakeProvider:
        def __init__(self, key):
            assert key == "sample-private-key"
        def probe_consumer_key(self):
            return True
    monkeypatch.setenv("SWING_PUBLIC_PASSWORD", "short")
    monkeypatch.setenv("SUPABASE_DB_PASSWORD", "long-random-database-secret")
    monkeypatch.delenv("KOTAK_CONSUMER_KEY", raising=False)
    monkeypatch.setattr(module, "BOOK", FakeBook())
    monkeypatch.setattr(module, "KotakMarketData", FakeProvider)
    client = TestClient(app)
    response = client.post("/api/kotak/test", json={"consumer_key": "sample-private-key"})
    assert response.json()["key_saved"] is True
    assert "sample-private-key" not in saved["kotak_consumer_key"]
    assert module.configured_kotak_key() == "sample-private-key"
    assert client.delete("/api/kotak/key").json()["saved_key_removed"] is True
    assert module.configured_kotak_key() is None
    assert decrypt_key(encrypt_key("abc", "strong-test-portal-password"), "strong-test-portal-password") == "abc"
    with pytest.raises(Exception):
        decrypt_key(encrypt_key("abc", "strong-test-portal-password"), "wrong-test-password")


def test_existing_short_portal_password_can_encrypt_with_database_secret(monkeypatch):
    monkeypatch.setenv("SWING_PUBLIC_PASSWORD", "short")
    monkeypatch.setenv("SUPABASE_DB_PASSWORD", "long-random-database-secret")
    encoded = encrypt_key("read-only-key", storage_passphrase())
    assert decrypt_saved_key(encoded) == "read-only-key"
    monkeypatch.setenv("SWING_PUBLIC_PASSWORD", "another")
    with pytest.raises(Exception):
        decrypt_saved_key(encoded)
    monkeypatch.setenv("SWING_PUBLIC_PASSWORD", "strong-legacy-password")
    legacy = encrypt_key("old-read-only-key", "strong-legacy-password")
    assert decrypt_saved_key(legacy) == "old-read-only-key"


def test_kotak_snapshot_comparison_keeps_historical_score_separate(monkeypatch):
    module = importlib.import_module("swing.app")
    bars = candles("DEMO-ALPHA")
    class FakeBook:
        def list_market_symbols(self):
            return [{"symbol": "RELIANCE", "token": "2885", "candle_count": len(bars)}]
        def load_market_candles(self, symbol):
            assert symbol == "RELIANCE"
            return bars
    class FakeProvider:
        def __init__(self, key):
            assert key == "sample-private-key"
        def quote_snapshot(self, token_to_symbol):
            assert token_to_symbol == {"2885": "RELIANCE"}
            return [{"symbol": "RELIANCE", "price": bars[-1].close * 1.02,
                     "quote_time": bars[-1].ts.isoformat(), "fresh": False, "age_seconds": 86400}]
    monkeypatch.setattr(module, "BOOK", FakeBook())
    monkeypatch.setattr(module, "KotakMarketData", FakeProvider)
    response = TestClient(app).post("/api/kotak/compare-quotes", json={"consumer_key": "sample-private-key"})
    assert response.status_code == 200
    row = response.json()["rows"][0]
    assert row["historical_score"] == signals(bars)[-1]["score"]
    assert row["price_vs_close_pct"] == 2.0 and row["quote_fresh"] is False
    assert response.json()["quote_stream_connected"] is False
    assert "sample-private-key" not in response.text


def test_scheduled_report_ranks_evidence_without_activating_paper_entries():
    from swing.automation import build_report
    bars = candles("DEMO-ALPHA")
    class FakeBook:
        def list_market_symbols(self):
            return [{"symbol": "RELIANCE", "candle_count": len(bars)}]
        def load_market_candles(self, symbol):
            return bars
    report = build_report(FakeBook(), datetime.now(IST))
    assert report["symbol_count"] == 1 and len(report["strategies"]) == 6
    assert set(report["stock_results"]["RELIANCE"]) == set(row["strategy"] for row in report["strategies"])
    assert all(row["trade_count"] >= row["wins"] for row in report["stock_results"]["RELIANCE"].values())
    assert all(row["automatic_paper_enabled"] is False for row in report["strategies"])
    assert report["top_1000_verified"] is False


def test_saved_stock_strategy_results_and_csv(monkeypatch):
    module = importlib.import_module("swing.app")
    rows = {"RELIANCE": {"price_action": {"trade_count": 10, "wins": 6, "win_rate": .6,
                "held_out_trade_count": 2, "held_out_wins": 1, "held_out_win_rate": .5}}}
    class FakeBook:
        def stock_strategy_results(self, symbol):
            return {"results": rows.get(symbol, {}), "computed_at": "2026-11-27T12:00:00+05:30"}
        def all_stock_strategy_results(self):
            return rows
    monkeypatch.setattr(module, "PostgresPaperBook", FakeBook)
    monkeypatch.setattr(module, "BOOK", FakeBook())
    client = TestClient(app)
    response = client.get("/api/stock-strategies/reliance")
    assert response.status_code == 200
    assert response.json()["rows"][0]["win_rate"] == .6
    csv_response = client.get("/api/stock-strategies.csv")
    assert csv_response.status_code == 200
    assert "RELIANCE,price_action,10,6,60.0,2,1,50.0" in csv_response.text


def test_nifty500_universe_requires_validated_cash_equity_match(monkeypatch):
    import swing.automation as automation
    symbols = [f"STOCK{i:03d}" for i in range(500)]
    content = "Company Name,Industry,Symbol,Series,ISIN Code\n" + "".join(
        f"Company {i},Sector,{symbol},EQ,TEST{i}\n" for i, symbol in enumerate(symbols))
    class FakeResponse:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, size): return content.encode()
    class FakeProvider:
        def instrument_master(self):
            return [{"pSymbolName": symbol, "pGroup": "EQ", "pExchSeg": "nse_cm",
                     "pSegment": "CASH", "pTrdSymbol": f"{symbol}-EQ", "pSymbol": str(i + 1000)}
                    for i, symbol in enumerate(symbols)]
    monkeypatch.setattr(automation.urllib.request, "urlopen", lambda request, timeout: FakeResponse())
    result = automation.fetch_nifty500(FakeProvider(), datetime.now(IST))
    assert len(result) == 500 and result[0][0] == "STOCK000"
    with pytest.raises(automation.UniverseError, match="nifty500_master_mismatch"):
        class SparseProvider(FakeProvider):
            def instrument_master(self):
                return super().instrument_master()[:10]
        automation.fetch_nifty500(SparseProvider(), datetime.now(IST))
    class BrokenProvider(FakeProvider):
        def instrument_master(self):
            raise RuntimeError("a private upstream response")
    with pytest.raises(automation.UniverseError, match="kotak_master_failed"):
        automation.fetch_nifty500(BrokenProvider(), datetime.now(IST))


def test_unexpected_worker_failure_finishes_with_safe_status(monkeypatch):
    import swing.automation as automation

    class FakeCursor:
        def __init__(self, statements):
            self.statements = statements
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def execute(self, sql, params=()): self.statements.append((sql, params))
        def fetchone(self): return {"acquired": True}

    class FakeDatabase:
        def __init__(self): self.statements = []; self.closed = False
        def cursor(self): return FakeCursor(self.statements)
        def close(self): self.closed = True

    class FakeBook:
        def __init__(self): self.db = FakeDatabase()

    book = FakeBook()
    monkeypatch.setattr(automation, "open_remote_book", lambda: book)
    def fail_cycle(_): raise RuntimeError("provider detail must stay private")
    monkeypatch.setattr(automation, "_run_locked", fail_cycle)
    automation.run_cycle()

    assert book.db.closed
    assert any("worker_cycle_failed" in sql for sql, _ in book.db.statements)
    assert not any("provider detail" in sql for sql, _ in book.db.statements)
    assert any("pg_advisory_unlock" in sql for sql, _ in book.db.statements)


def test_supabase_binding_never_silently_claims_remote_storage(tmp_path, monkeypatch):
    for name in ("SUPABASE_DB_HOST", "SUPABASE_DB_PORT", "SUPABASE_DB_USER", "SUPABASE_DB_NAME", "SUPABASE_DB_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    assert storage_mode() == "local_sqlite"
    monkeypatch.setenv("SUPABASE_DB_HOST", "db.example.invalid")
    assert storage_mode() == "incomplete_supabase_config"
    monkeypatch.setenv("SUPABASE_DB_PORT", "5432")
    monkeypatch.setenv("SUPABASE_DB_USER", "postgres")
    monkeypatch.setenv("SUPABASE_DB_NAME", "postgres")
    monkeypatch.setenv("SUPABASE_DB_PASSWORD", "test-only")
    assert storage_mode() == "supabase_postgres"
    import swing.postgres_book as postgres_module
    def fail(**kwargs):
        raise RuntimeError("test-only")
    monkeypatch.setattr(postgres_module, "PostgresPaperBook", fail)
    book = open_book(str(tmp_path / "should-not-create.db"))
    assert isinstance(book, UnavailablePaperBook)
    assert book.state()["cash"] is None
    assert not (tmp_path / "should-not-create.db").exists()


def test_supabase_pooler_uses_encrypted_default_and_optional_ca(monkeypatch):
    import swing.postgres_book as postgres_module
    captured = []
    def capture(**kwargs):
        captured.append(kwargs)
        raise RuntimeError("test connection stop")
    monkeypatch.setattr(postgres_module.psycopg, "connect", capture)
    args = dict(host="pooler.example", port=5432, user="postgres.test", password="test-only", dbname="postgres")
    monkeypatch.delenv("SUPABASE_DB_SSLROOTCERT", raising=False)
    with pytest.raises(postgres_module.StorageConnectionError):
        postgres_module.PostgresPaperBook(**args)
    assert captured[-1]["sslmode"] == "require"
    monkeypatch.setenv("SUPABASE_DB_SSLROOTCERT", "/tmp/supabase-ca.crt")
    with pytest.raises(postgres_module.StorageConnectionError):
        postgres_module.PostgresPaperBook(**args)
    assert captured[-1]["sslmode"] == "verify-full"
    assert captured[-1]["sslrootcert"] == "/tmp/supabase-ca.crt"


def test_public_site_requires_password_before_exposing_dashboard(monkeypatch):
    client = TestClient(app)
    monkeypatch.setenv("SWING_PUBLIC_MODE", "1")
    monkeypatch.delenv("SWING_PUBLIC_PASSWORD", raising=False)
    assert client.get("/").status_code == 503
    monkeypatch.setenv("SWING_PUBLIC_PASSWORD", "test-only-password")
    assert client.get("/").status_code == 401
    assert client.get("/api/portfolio").status_code == 401
    assert client.get("/healthz").status_code == 200
    token = base64.b64encode(b"owner:test-only-password").decode()
    response = client.get("/", headers={"Authorization": f"Basic {token}"})
    assert response.status_code == 200 and "kotak-form" in response.text
    assert "test-only-password" not in response.text
