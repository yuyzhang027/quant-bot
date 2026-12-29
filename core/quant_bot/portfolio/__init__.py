from __future__ import annotations

import importlib
from typing import Any

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "CapitalTierConfig": ("quant_bot.portfolio.capital_tiers", "CapitalTierConfig"),
    "CapitalTierManager": ("quant_bot.portfolio.capital_tiers", "CapitalTierManager"),
    "CapitalTierProfile": ("quant_bot.portfolio.capital_tiers", "CapitalTierProfile"),
    "NetPositionTarget": ("quant_bot.portfolio.allocator", "NetPositionTarget"),
    "OrderDelta": ("quant_bot.portfolio.allocator", "OrderDelta"),
    "PositionNetter": ("quant_bot.portfolio.allocator", "PositionNetter"),
    "PositionSizingResult": ("quant_bot.portfolio.risk_manager", "PositionSizingResult"),
    "RiskManager": ("quant_bot.portfolio.risk_manager", "RiskManager"),
    "RiskParityAllocator": ("quant_bot.portfolio.allocator", "RiskParityAllocator"),
    "RiskParityConfig": ("quant_bot.portfolio.allocator", "RiskParityConfig"),
    "SleeveTargetPosition": ("quant_bot.portfolio.allocator", "SleeveTargetPosition"),
    "TierName": ("quant_bot.portfolio.capital_tiers", "TierName"),
    "floor_to_step": ("quant_bot.portfolio.risk_manager", "floor_to_step"),
    "round_price_to_tick": ("quant_bot.portfolio.risk_manager", "round_price_to_tick"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    mod = importlib.import_module(mod_name)
    return getattr(mod, attr_name)


__all__ = sorted(_LAZY_EXPORTS.keys())
