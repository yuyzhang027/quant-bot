from __future__ import annotations

import importlib
from typing import Any

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "BinanceAPIError": ("quant_bot.adapters.binance", "BinanceAPIError"),
    "BinanceFuturesClient": ("quant_bot.adapters.binance", "BinanceFuturesClient"),
    "BinanceGateway": ("quant_bot.adapters.binance", "BinanceGateway"),
    "BinanceMarketData": ("quant_bot.adapters.market_data", "BinanceMarketData"),
    "ExchangeGateway": ("quant_bot.adapters.base", "ExchangeGateway"),
    "HyperliquidGateway": ("quant_bot.adapters.hyperliquid", "HyperliquidGateway"),
    "OrderStatusSnapshot": ("quant_bot.adapters.base", "OrderStatusSnapshot"),
    "PaperBroker": ("quant_bot.adapters.paper", "PaperBroker"),
    "PaperGateway": ("quant_bot.adapters.paper", "PaperGateway"),
    "PostOnlyRejectedError": ("quant_bot.adapters.base", "PostOnlyRejectedError"),
    "RunMode": ("quant_bot.adapters.factory", "RunMode"),
    "TIMEFRAME_MS": ("quant_bot.adapters.market_data", "TIMEFRAME_MS"),
    "VenueType": ("quant_bot.adapters.factory", "VenueType"),
    "build_gateway": ("quant_bot.adapters.factory", "build_gateway"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    mod = importlib.import_module(mod_name)
    return getattr(mod, attr_name)


__all__ = sorted(_LAZY_EXPORTS.keys())
