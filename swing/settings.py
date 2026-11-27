"""Small validated configuration surface. Paper-only is immutable."""
from __future__ import annotations

import os
from pathlib import Path
import yaml


def load_config(path: str | Path | None = None) -> dict:
    target = Path(path or os.getenv("SWING_CONFIG", Path(__file__).resolve().parent.parent / "config.yaml"))
    with target.open(encoding="utf-8") as file:
        config = yaml.safe_load(file)
    if not isinstance(config, dict) or config.get("paper_only") is not True:
        raise ValueError("paper_only must remain true")
    if config.get("mode") != "demo" or config.get("strategy_activation") != "research_only":
        raise ValueError("this build supports research-only demo mode")
    for key in ("virtual_capital_inr", "maximum_allocation_per_stock_inr", "risk_per_trade_fraction"):
        if not isinstance(config.get(key), (int, float)) or config[key] <= 0:
            raise ValueError(f"invalid {key}")
    if config.get("minimum_entry_price_exclusive") != 100:
        raise ValueError("mandatory price threshold is strictly above 100 INR")
    for key in ("buy_rate", "sell_rate", "sell_fixed_inr", "slippage_rate_each_side"):
        if not isinstance(config.get("costs", {}).get(key), (int, float)) or config["costs"][key] < 0:
            raise ValueError(f"invalid cost {key}")
    return config
