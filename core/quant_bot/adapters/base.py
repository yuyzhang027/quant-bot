from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from quant_bot.core.models import Side, SymbolSpec

if TYPE_CHECKING:
    import pandas as pd


class PostOnlyRejectedError(RuntimeError):
    """Raised when a Post-Only (GTX / ALO) order would immediately cross the book."""


@dataclass(frozen=True)
class OrderStatusSnapshot:
    order_id: str
    status: str  # "NEW", "PARTIALLY_FILLED", "FILLED", "CANCELED", "REJECTED"
    filled_qty: float
    avg_price: float


class ExchangeGateway(Protocol):
    venue_name: str

    def fetch_specs(self, symbols: list[str]) -> dict[str, SymbolSpec]: ...
    def fetch_mark_prices(self, symbols: list[str]) -> dict[str, float]: ...
    def fetch_top_of_book(self, symbol: str) -> tuple[float, float]: ...
    def fetch_closed_klines(self, symbol: str, timeframe: str, limit: int = 260) -> pd.DataFrame: ...
    def fetch_recent_funding(self, symbol: str, limit: int = 30) -> pd.DataFrame: ...
    def get_balances(self) -> tuple[float, float]: ...
    def get_open_positions(self) -> dict[str, dict[str, Any]]: ...
    def get_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]: ...
    def ensure_leverage(self, symbol: str, leverage: int, margin_type: str = "ISOLATED") -> None: ...
    def place_post_only_limit(
        self,
        symbol: str,
        order_side: str,
        qty: float,
        price: float,
        spec: SymbolSpec,
        reduce_only: bool = False,
    ) -> str: ...
    def get_order_status(self, symbol: str, order_id: str) -> OrderStatusSnapshot: ...
    def cancel_order(self, symbol: str, order_id: str) -> None: ...
    def cancel_all_orders(self, symbol: str) -> None: ...
    def place_market_order(
        self,
        symbol: str,
        order_side: str,
        qty: float,
        spec: SymbolSpec,
        reduce_only: bool = False,
    ) -> OrderStatusSnapshot: ...
    def place_protective_stop(
        self,
        symbol: str,
        position_side: Side,
        qty: float,
        stop_price: float,
        spec: SymbolSpec,
    ) -> str: ...
    def close(self) -> None: ...
