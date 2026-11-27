"""Select the virtual ledger backend explicitly from environment bindings."""
from __future__ import annotations

import os

from .core import PaperBook


class UnavailablePaperBook:
    """Keep the portal available while refusing paper state mutations."""
    def __init__(self, reason: str = "connection_unavailable"):
        self.reason = reason

    def state(self) -> dict:
        return {"cash": None, "initial_cash": None, "positions": [], "trades": [],
                "storage_error": "Supabase database is unavailable; paper trading is paused"}

    def on_quote(self, *args, **kwargs):
        raise RuntimeError("Supabase database is unavailable; paper trading is paused")


def storage_mode() -> str:
    required = ["SUPABASE_DB_HOST", "SUPABASE_DB_PORT", "SUPABASE_DB_USER", "SUPABASE_DB_NAME", "SUPABASE_DB_PASSWORD"]
    present = [bool(os.getenv(name)) for name in required]
    if all(present):
        return "supabase_postgres"
    if any(present):
        return "incomplete_supabase_config"
    return "local_sqlite"


def open_book(path: str, initial_cash: float = 100000):
    mode = storage_mode()
    if mode == "supabase_postgres":
        from .postgres_book import PostgresPaperBook, StorageConnectionError
        try:
            return PostgresPaperBook(host=os.environ["SUPABASE_DB_HOST"], port=int(os.environ["SUPABASE_DB_PORT"]),
                                     user=os.environ["SUPABASE_DB_USER"], password=os.environ["SUPABASE_DB_PASSWORD"],
                                     dbname=os.environ["SUPABASE_DB_NAME"], initial_cash=initial_cash)
        except StorageConnectionError as error:
            return UnavailablePaperBook(error.reason)
        except Exception:
            return UnavailablePaperBook()
    return PaperBook(path, initial_cash=initial_cash)
