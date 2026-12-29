from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Literal

from quant_bot.adapters.base import ExchangeGateway, PostOnlyRejectedError
from quant_bot.core.models import SymbolSpec
from quant_bot.portfolio.risk_manager import floor_to_step, round_price_to_tick

OrderUrgency = Literal["normal", "urgent"]


@dataclass(frozen=True)
class SmartExecutionReport:
    symbol: str
    order_side: str
    requested_qty: float
    filled_qty: float
    maker_qty: float
    taker_qty: float
    avg_fill_price: float
    arrival_mid_price: float
    slippage_bps: float
    attempts: int


class SmartOrderExecutor:
    """
    Maker-First Limit Chase Executor.

    Places passive Post-Only (GTX / ALO) orders at top-of-book to capture Maker
    fees, chasing up to `max_chase_attempts` before safely falling back to Taker
    market execution for any unfilled remainder.
    """

    def __init__(self, max_chase_attempts: int = 3, chase_wait_seconds: float = 1.5) -> None:
        self.max_chase_attempts = max(0, max_chase_attempts)
        self.chase_wait_seconds = max(0.0, chase_wait_seconds)

    def execute(
        self,
        gateway: ExchangeGateway,
        *,
        symbol: str,
        order_side: str,
        qty: float,
        spec: SymbolSpec,
        reduce_only: bool = False,
        urgency: OrderUrgency = "normal",
    ) -> SmartExecutionReport:
        side_up = order_side.upper()
        req_qty = floor_to_step(qty, spec.step_size)
        bid0, ask0 = gateway.fetch_top_of_book(symbol)
        arrival_mid = (bid0 + ask0) / 2.0 if (bid0 > 0 and ask0 > 0) else max(bid0, ask0)

        if req_qty < spec.min_qty:
            return SmartExecutionReport(
                symbol=symbol,
                order_side=side_up,
                requested_qty=qty,
                filled_qty=0.0,
                maker_qty=0.0,
                taker_qty=0.0,
                avg_fill_price=0.0,
                arrival_mid_price=arrival_mid,
                slippage_bps=0.0,
                attempts=0,
            )

        remaining = req_qty
        maker_qty = 0.0
        taker_qty = 0.0
        cost_accum = 0.0
        attempts = 0

        if urgency == "normal" and self.max_chase_attempts > 0:
            for attempt in range(self.max_chase_attempts):
                remaining = floor_to_step(remaining, spec.step_size)
                if remaining < spec.min_qty:
                    break
                if not reduce_only and (remaining * arrival_mid) < spec.min_notional:
                    break

                attempts = attempt + 1
                bid, ask = (bid0, ask0) if attempt == 0 else gateway.fetch_top_of_book(symbol)
                if side_up == "BUY":
                    passive_px = min(bid, round_price_to_tick(ask - spec.tick_size, spec.tick_size))
                else:
                    passive_px = max(ask, round_price_to_tick(bid + spec.tick_size, spec.tick_size))

                try:
                    oid = gateway.place_post_only_limit(
                        symbol=symbol,
                        order_side=side_up,
                        qty=remaining,
                        price=passive_px,
                        spec=spec,
                        reduce_only=reduce_only,
                    )
                except PostOnlyRejectedError:
                    if self.chase_wait_seconds > 0:
                        time.sleep(min(0.25, self.chase_wait_seconds))
                    continue

                if self.chase_wait_seconds > 0:
                    time.sleep(self.chase_wait_seconds)

                snap = gateway.get_order_status(symbol, oid)
                if snap.status != "FILLED":
                    gateway.cancel_order(symbol, oid)
                    snap = gateway.get_order_status(symbol, oid)

                if snap.filled_qty > 0.0:
                    fill_px = snap.avg_price if snap.avg_price > 0.0 else passive_px
                    maker_qty += snap.filled_qty
                    cost_accum += snap.filled_qty * fill_px
                    remaining = max(0.0, remaining - snap.filled_qty)

                if remaining < spec.min_qty:
                    break

        remaining = floor_to_step(remaining, spec.step_size)
        can_send_remainder = remaining >= spec.min_qty and (
            reduce_only or (remaining * arrival_mid) >= spec.min_notional
        )
        if can_send_remainder:
            attempts += 1
            mkt_snap = gateway.place_market_order(
                symbol=symbol,
                order_side=side_up,
                qty=remaining,
                spec=spec,
                reduce_only=reduce_only,
            )
            if mkt_snap.filled_qty > 0.0:
                fill_px = mkt_snap.avg_price if mkt_snap.avg_price > 0.0 else arrival_mid
                taker_qty += mkt_snap.filled_qty
                cost_accum += mkt_snap.filled_qty * fill_px

        total_filled = maker_qty + taker_qty
        avg_fill = (cost_accum / total_filled) if total_filled > 0.0 else 0.0
        if total_filled > 0.0 and arrival_mid > 0.0:
            raw_slip = (
                (avg_fill - arrival_mid) / arrival_mid
                if side_up == "BUY"
                else (arrival_mid - avg_fill) / arrival_mid
            )
            slippage_bps = round(raw_slip * 10_000.0, 3)
        else:
            slippage_bps = 0.0

        return SmartExecutionReport(
            symbol=symbol,
            order_side=side_up,
            requested_qty=req_qty,
            filled_qty=round(total_filled, 8),
            maker_qty=round(maker_qty, 8),
            taker_qty=round(taker_qty, 8),
            avg_fill_price=round(avg_fill, 8),
            arrival_mid_price=round(arrival_mid, 8),
            slippage_bps=slippage_bps,
            attempts=attempts,
        )
