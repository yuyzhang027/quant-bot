from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

Side = Literal["LONG", "SHORT"]


@dataclass(frozen=True)
class SymbolSpec:
    symbol: str
    tick_size: float
    step_size: float
    min_qty: float
    min_notional: float
    price_precision: int = 4
    qty_precision: int = 3


@dataclass
class Position:
    symbol: str
    side: Side
    entry_time: int  # UTC timestamp in milliseconds
    entry_price: float
    qty: float
    margin: float
    leverage: float
    initial_stop: float
    stop_price: float
    liquidation_price: float
    entry_fee: float
    highest_price: float
    lowest_price: float
    funding_paid: float = 0.0
    breakeven_armed: bool = False
    stop_order_id: str | None = None

    @property
    def initial_risk_per_unit(self) -> float:
        return abs(self.entry_price - self.initial_stop)

    @property
    def notional(self) -> float:
        return self.qty * self.entry_price

    def unrealized_pnl(self, mark_price: float) -> float:
        if self.side == "LONG":
            return (mark_price - self.entry_price) * self.qty
        return (self.entry_price - mark_price) * self.qty


@dataclass
class TradeRecord:
    symbol: str
    side: Side
    entry_time: int
    exit_time: int
    entry_price: float
    exit_price: float
    qty: float
    margin: float
    leverage: float
    gross_pnl: float
    entry_fee: float
    exit_fee: float
    funding_paid: float
    net_pnl: float
    return_on_margin: float
    r_multiple: float
    exit_reason: str
    equity_after: float


@dataclass
class SignalDecision:
    symbol: str
    side: Side
    timestamp: int
    reference_price: float
    atr: float
    adx: float
    stop_price: float
    reason: str


@dataclass
class EquityPoint:
    timestamp: int
    equity: float
    cash: float
    used_margin: float
    unrealized_pnl: float
    open_positions: int


@dataclass
class BacktestResult:
    initial_equity: float
    final_equity: float
    trades: list[TradeRecord] = field(default_factory=list)
    equity_curve: list[EquityPoint] = field(default_factory=list)
    metrics: dict[str, float | int | str] = field(default_factory=dict)
    skipped_signals: dict[str, int] = field(default_factory=dict)
