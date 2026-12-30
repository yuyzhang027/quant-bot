"""Reduce-only emergency exits. The position readback is the source of truth."""

from __future__ import annotations

from collections.abc import Callable
from logging import Logger
from typing import Any

from quant_bot.adapters.base import ExchangeGateway
from quant_bot.core.models import SymbolSpec

TERMINAL = {"FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"}


def reconcile_exits(
    gateway: ExchangeGateway,
    specs: dict[str, SymbolSpec],
    positions: dict[str, dict[str, Any]],
    pending: dict[str, str],
    save: Callable[[], None],
    logger: Logger,
) -> dict[str, dict[str, Any]]:
    # Cancel outstanding limit entries, keeping protective stops until flat.
    try:
        for order in gateway.get_open_orders():
            if (
                order["symbol"] in specs
                and order["type"] == "LIMIT"
                and not order.get("reduce_only")
            ):
                gateway.cancel_order(order["symbol"], order["order_id"])
    except Exception:
        logger.exception("Could not confirm cancellation of open entries during halt")

    for symbol, position in positions.items():
        if symbol not in specs:
            logger.error("No contract spec for residual position %s", symbol)
            continue
        try:
            if symbol in pending:
                status = gateway.get_order_status(symbol, pending[symbol]).status
                if status not in TERMINAL:
                    continue
                del pending[symbol]
                # A fill may have landed after the initial position read.
                if status == "FILLED":
                    continue
            side = "SELL" if position["side"] == "LONG" else "BUY"
            result = gateway.place_market_order(
                symbol, side, float(position["qty"]), specs[symbol], reduce_only=True
            )
            if result.status not in TERMINAL:
                pending[symbol] = result.order_id
        except Exception:
            logger.exception("Exit not confirmed for %s. Recheck on next cycle", symbol)
            continue
        save()

    remaining = gateway.get_open_positions()
    for symbol in (positions.keys() | pending.keys()) - remaining.keys():
        pending.pop(symbol, None)
        if symbol in specs:
            try:
                gateway.cancel_all_orders(symbol)
            except Exception:
                logger.exception("Could not clear leftover orders for %s", symbol)
    save()
    return remaining
