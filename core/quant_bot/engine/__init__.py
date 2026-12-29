from __future__ import annotations

import importlib
from typing import Any

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "PortfolioRunner": ("quant_bot.engine.runner", "PortfolioRunner"),
    "SmartExecutionReport": ("quant_bot.engine.smart_order", "SmartExecutionReport"),
    "SmartOrderExecutor": ("quant_bot.engine.smart_order", "SmartOrderExecutor"),
    "WatchdogDaemon": ("quant_bot.engine.watchdog", "WatchdogDaemon"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    mod = importlib.import_module(mod_name)
    return getattr(mod, attr_name)


__all__ = sorted(_LAZY_EXPORTS.keys())
