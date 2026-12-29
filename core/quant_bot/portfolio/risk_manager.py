from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal

from quant_bot.core.config import ExecutionConfig, RiskConfig
from quant_bot.core.models import Side, SymbolSpec


def floor_to_step(value: float, step: float) -> float:
    if step <= 0.0 or value <= 0.0:
        return 0.0
    d_val = Decimal(str(value))
    d_step = Decimal(str(step))
    steps = (d_val / d_step).to_integral_value(rounding=ROUND_DOWN)
    return float(steps * d_step)


def round_price_to_tick(price: float, tick: float) -> float:
    if tick <= 0.0:
        return price
    d_val = Decimal(str(price))
    d_tick = Decimal(str(tick))
    ticks = (d_val / d_tick).to_integral_value(rounding=ROUND_HALF_UP)
    return float(ticks * d_tick)


@dataclass(frozen=True)
class PositionSizingResult:
    accepted: bool
    reason: str
    qty: float = 0.0
    notional: float = 0.0
    margin: float = 0.0
    leverage: float = 1.0
    liquidation_price: float = 0.0
    estimated_risk_usd: float = 0.0


class RiskManager:
    """Enforces position sizing, exchange filters, leverage caps, and loss circuit breakers."""

    def __init__(self, risk_cfg: RiskConfig, exec_cfg: ExecutionConfig) -> None:
        self.risk_cfg = risk_cfg
        self.exec_cfg = exec_cfg

    def check_account_halt(
        self,
        equity: float,
        peak_equity: float,
        day_start_equity: float,
    ) -> tuple[bool, str | None]:
        if equity <= self.risk_cfg.min_equity_floor:
            return True, "MIN_EQUITY_FLOOR"

        if peak_equity > 0.0:
            dd = (peak_equity - equity) / peak_equity
            if dd >= self.risk_cfg.max_drawdown_pct:
                return True, "MAX_DRAWDOWN_KILL_SWITCH"

        if day_start_equity > 0.0:
            daily_loss = (day_start_equity - equity) / day_start_equity
            if daily_loss >= self.risk_cfg.max_daily_loss_pct:
                return True, "MAX_DAILY_LOSS_PAUSE"

        return False, None

    def estimate_liquidation_price(
        self,
        side: Side,
        entry_price: float,
        leverage: float,
    ) -> float:
        mmr = self.exec_cfg.maintenance_margin_rate
        lev = max(leverage, 1.0)
        if side == "LONG":
            return max(entry_price * (1.0 - (1.0 / lev) + mmr), 0.0)
        return entry_price * (1.0 + (1.0 / lev) - mmr)

    def size_position(
        self,
        *,
        equity: float,
        available_cash: float,
        current_total_notional: float,
        open_positions_count: int,
        side: Side,
        entry_price: float,
        stop_price: float,
        spec: SymbolSpec,
    ) -> PositionSizingResult:
        if open_positions_count >= self.risk_cfg.max_concurrent_positions:
            return PositionSizingResult(False, "MAX_CONCURRENT_POSITIONS")

        if equity <= self.risk_cfg.min_equity_floor or available_cash <= 0.0:
            return PositionSizingResult(False, "INSUFFICIENT_EQUITY")

        if entry_price <= 0.0:
            return PositionSizingResult(False, "INVALID_PRICE")

        if side == "LONG" and stop_price >= entry_price:
            return PositionSizingResult(False, "INVALID_LONG_STOP")
        if side == "SHORT" and stop_price <= entry_price:
            return PositionSizingResult(False, "INVALID_SHORT_STOP")

        stop_distance = abs(entry_price - stop_price)
        stop_pct = stop_distance / entry_price
        if stop_pct < 0.002:
            return PositionSizingResult(False, "STOP_TOO_TIGHT")
        if stop_pct > 0.25:
            return PositionSizingResult(False, "STOP_TOO_WIDE")

        risk_usd = equity * self.risk_cfg.risk_per_trade_pct
        risk_based_notional = (risk_usd / stop_distance) * entry_price

        leverage_cap = min(
            float(self.exec_cfg.default_leverage_setting),
            self.risk_cfg.max_leverage_per_position,
        )
        max_notional_single = equity * leverage_cap
        max_notional_total = max(
            0.0,
            equity * self.risk_cfg.max_total_leverage - current_total_notional,
        )

        # Ensure margin + entry taker fee fits within available cash * max_margin_utilization
        usable_cash = available_cash * self.risk_cfg.max_margin_utilization
        cost_ratio = (1.0 / leverage_cap) + self.exec_cfg.taker_fee_rate
        max_notional_cash = usable_cash / cost_ratio

        target_notional = min(
            risk_based_notional,
            max_notional_single,
            max_notional_total,
            max_notional_cash,
        )
        if target_notional <= 0.0:
            return PositionSizingResult(False, "NO_MARGIN_OR_LEVERAGE_HEADROOM")

        raw_qty = target_notional / entry_price
        qty = floor_to_step(raw_qty, spec.step_size)

        if qty < spec.min_qty or qty <= 0.0:
            return PositionSizingResult(False, "BELOW_MIN_QTY")

        notional = qty * entry_price
        if notional < spec.min_notional:
            return PositionSizingResult(False, "BELOW_MIN_NOTIONAL")

        margin = notional / leverage_cap
        entry_fee = notional * self.exec_cfg.taker_fee_rate
        if margin + entry_fee > available_cash:
            return PositionSizingResult(False, "INSUFFICIENT_FREE_CASH")

        liq_price = self.estimate_liquidation_price(side, entry_price, leverage_cap)
        if side == "LONG" and stop_price <= liq_price:
            return PositionSizingResult(False, "STOP_BEYOND_LIQUIDATION")
        if side == "SHORT" and stop_price >= liq_price:
            return PositionSizingResult(False, "STOP_BEYOND_LIQUIDATION")

        return PositionSizingResult(
            accepted=True,
            reason="OK",
            qty=qty,
            notional=notional,
            margin=margin,
            leverage=leverage_cap,
            liquidation_price=liq_price,
            estimated_risk_usd=qty * stop_distance,
        )
