from __future__ import annotations

import csv
import json
import os
import time
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from quant_bot.adapters.base import OrderStatusSnapshot, PostOnlyRejectedError
from quant_bot.adapters.market_data import BinanceMarketData
from quant_bot.core.config import BotConfig
from quant_bot.core.models import Position, Side, SymbolSpec, TradeRecord
from quant_bot.portfolio.risk_manager import RiskManager, floor_to_step, round_price_to_tick

if TYPE_CHECKING:
    import pandas as pd


class PaperBroker:
    """
    Persistent local paper trading broker using live public prices,
    realistic fees, adverse slippage, isolated margin accounting,
    and daily/drawdown circuit breakers.
    """

    def __init__(self, config: BotConfig, state_path: Path, trades_csv_path: Path) -> None:
        self.config = config
        self.state_path = state_path
        self.trades_csv_path = trades_csv_path
        self.risk = RiskManager(config.risk, config.execution)

        self.cash: float = float(config.risk.initial_equity)
        self.peak_equity: float = float(config.risk.initial_equity)
        self.day_start_equity: float = float(config.risk.initial_equity)
        self.current_utc_day: int = int(time.time() // 86400)
        self.kill_switch_active: bool = False
        self.kill_switch_reason: str | None = None
        self.positions: dict[str, Position] = {}
        self.last_processed_candle_ms: dict[str, int] = {}
        self.cooldown_until_ms: dict[str, int] = {}
        self.total_trades: int = 0
        self.load()

    def load(self) -> None:
        if not self.state_path.exists():
            return
        with self.state_path.open("r", encoding="utf-8") as f:
            raw = json.load(f)
        self.cash = float(raw.get("cash", self.config.risk.initial_equity))
        self.peak_equity = float(raw.get("peak_equity", self.cash))
        self.day_start_equity = float(raw.get("day_start_equity", self.cash))
        self.current_utc_day = int(raw.get("current_utc_day", int(time.time() // 86400)))
        self.kill_switch_active = bool(raw.get("kill_switch_active", False))
        self.kill_switch_reason = raw.get("kill_switch_reason")
        self.last_processed_candle_ms = {
            k: int(v) for k, v in raw.get("last_processed_candle_ms", {}).items()
        }
        self.cooldown_until_ms = {k: int(v) for k, v in raw.get("cooldown_until_ms", {}).items()}
        self.total_trades = int(raw.get("total_trades", 0))
        self.positions = {sym: Position(**p) for sym, p in raw.get("positions", {}).items()}

    def save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "updated_at_utc": int(time.time() * 1000),
            "cash": self.cash,
            "peak_equity": self.peak_equity,
            "day_start_equity": self.day_start_equity,
            "current_utc_day": self.current_utc_day,
            "kill_switch_active": self.kill_switch_active,
            "kill_switch_reason": self.kill_switch_reason,
            "last_processed_candle_ms": self.last_processed_candle_ms,
            "cooldown_until_ms": self.cooldown_until_ms,
            "total_trades": self.total_trades,
            "positions": {sym: asdict(pos) for sym, pos in self.positions.items()},
        }
        tmp_path = self.state_path.with_suffix(".tmp")
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp_path, self.state_path)

    def equity(self, mark_prices: dict[str, float]) -> float:
        used_margin = sum(p.margin for p in self.positions.values())
        unrealized = sum(
            p.unrealized_pnl(mark_prices.get(sym, p.entry_price))
            for sym, p in self.positions.items()
        )
        return self.cash + used_margin + unrealized

    def roll_day_if_needed(self, mark_prices: dict[str, float], now_s: float | None = None) -> None:
        utc_day = int((now_s if now_s is not None else time.time()) // 86400)
        if utc_day != self.current_utc_day:
            self.day_start_equity = self.equity(mark_prices)
            self.current_utc_day = utc_day
        self.peak_equity = max(self.peak_equity, self.equity(mark_prices))

    def open_position(
        self,
        *,
        symbol: str,
        side: Side,
        mark_price: float,
        stop_price: float,
        spec: SymbolSpec,
        mark_prices: dict[str, float],
        timestamp_ms: int | None = None,
    ) -> tuple[bool, str, Position | None]:
        if symbol in self.positions:
            return False, "ALREADY_IN_POSITION", None

        eq = self.equity(mark_prices)
        halted, halt_reason = self.risk.check_account_halt(
            equity=eq,
            peak_equity=self.peak_equity,
            day_start_equity=self.day_start_equity,
        )
        if halted:
            if halt_reason in ("MAX_DRAWDOWN_KILL_SWITCH", "MIN_EQUITY_FLOOR"):
                self.kill_switch_active = True
                self.kill_switch_reason = halt_reason
            return False, f"HALT:{halt_reason}", None

        slip = self.config.execution.slippage_rate
        fill_price = mark_price * (1.0 + slip) if side == "LONG" else mark_price * (1.0 - slip)
        total_notional = sum(p.notional for p in self.positions.values())
        sizing = self.risk.size_position(
            equity=eq,
            available_cash=self.cash,
            current_total_notional=total_notional,
            open_positions_count=len(self.positions),
            side=side,
            entry_price=fill_price,
            stop_price=stop_price,
            spec=spec,
        )
        if not sizing.accepted:
            return False, sizing.reason, None

        entry_fee = sizing.notional * self.config.execution.taker_fee_rate
        self.cash -= sizing.margin + entry_fee
        ts = timestamp_ms if timestamp_ms is not None else int(time.time() * 1000)
        pos = Position(
            symbol=symbol,
            side=side,
            entry_time=ts,
            entry_price=fill_price,
            qty=sizing.qty,
            margin=sizing.margin,
            leverage=sizing.leverage,
            initial_stop=stop_price,
            stop_price=stop_price,
            liquidation_price=sizing.liquidation_price,
            entry_fee=entry_fee,
            highest_price=fill_price,
            lowest_price=fill_price,
        )
        self.positions[symbol] = pos
        self.save()
        return True, "OPENED", pos

    def close_position(
        self,
        *,
        symbol: str,
        mark_price: float,
        reason: str,
        liquidated: bool = False,
        timestamp_ms: int | None = None,
    ) -> TradeRecord | None:
        if symbol not in self.positions:
            return None
        pos = self.positions.pop(symbol)
        slip = self.config.execution.slippage_rate
        fee_rate = self.config.execution.taker_fee_rate

        if liquidated:
            exit_price = pos.liquidation_price
            gross_pnl = -pos.margin
            exit_fee = 0.0
            returned = 0.0
        else:
            exit_price = mark_price * (1.0 - slip) if pos.side == "LONG" else mark_price * (1.0 + slip)
            gross_pnl = (
                (exit_price - pos.entry_price) * pos.qty
                if pos.side == "LONG"
                else (pos.entry_price - exit_price) * pos.qty
            )
            exit_fee = pos.qty * exit_price * fee_rate
            returned = max(0.0, pos.margin + gross_pnl - exit_fee)

        self.cash += returned
        net_pnl = returned - pos.margin - pos.entry_fee - pos.funding_paid
        init_risk_usd = pos.initial_risk_per_unit * pos.qty
        r_mult = (net_pnl / init_risk_usd) if init_risk_usd > 0.0 else 0.0
        rom = (net_pnl / pos.margin) if pos.margin > 0.0 else 0.0
        ts = timestamp_ms if timestamp_ms is not None else int(time.time() * 1000)
        eq_after = self.cash + sum(p.margin for p in self.positions.values())

        trade = TradeRecord(
            symbol=symbol,
            side=pos.side,
            entry_time=pos.entry_time,
            exit_time=ts,
            entry_price=pos.entry_price,
            exit_price=exit_price,
            qty=pos.qty,
            margin=pos.margin,
            leverage=pos.leverage,
            gross_pnl=gross_pnl,
            entry_fee=pos.entry_fee,
            exit_fee=exit_fee,
            funding_paid=pos.funding_paid,
            net_pnl=net_pnl,
            return_on_margin=rom,
            r_multiple=r_mult,
            exit_reason=reason,
            equity_after=eq_after,
        )
        self.total_trades += 1
        self._append_trade_csv(trade)
        self.save()
        return trade

    def _append_trade_csv(self, trade: TradeRecord) -> None:
        self.trades_csv_path.parent.mkdir(parents=True, exist_ok=True)
        row = asdict(trade)
        write_header = not self.trades_csv_path.exists()
        with self.trades_csv_path.open("a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(row.keys()))
            if write_header:
                writer.writeheader()
            writer.writerow(row)

    def summary(self, mark_prices: dict[str, float] | None = None) -> dict[str, Any]:
        prices = mark_prices or {}
        eq = self.equity(prices)
        dd_pct = ((self.peak_equity - eq) / self.peak_equity * 100.0) if self.peak_equity > 0 else 0.0
        return {
            "cash_usdt": round(self.cash, 4),
            "equity_usdt": round(eq, 4),
            "peak_equity_usdt": round(self.peak_equity, 4),
            "drawdown_pct": round(dd_pct, 2),
            "day_start_equity_usdt": round(self.day_start_equity, 4),
            "kill_switch_active": self.kill_switch_active,
            "kill_switch_reason": self.kill_switch_reason,
            "total_trades": self.total_trades,
            "open_positions": {
                sym: {
                    "side": p.side,
                    "qty": p.qty,
                    "entry_price": round(p.entry_price, 6),
                    "mark_price": round(prices.get(sym, p.entry_price), 6),
                    "stop_price": round(p.stop_price, 6),
                    "liquidation_price": round(p.liquidation_price, 6),
                    "unrealized_pnl": round(p.unrealized_pnl(prices.get(sym, p.entry_price)), 4),
                }
                for sym, p in self.positions.items()
            },
        }


class PaperGateway:
    """Paper trading gateway backed by live public market data and `PaperBroker`."""

    venue_name = "paper"

    def __init__(self, market: BinanceMarketData, broker: PaperBroker) -> None:
        self.market = market
        self.broker = broker
        self._last_prices: dict[str, float] = {}
        self._stops: dict[str, float] = {}
        self._seq: int = 0

    def fetch_specs(self, symbols: list[str]) -> dict[str, SymbolSpec]:
        return self.market.fetch_exchange_specs(symbols)

    def fetch_mark_prices(self, symbols: list[str]) -> dict[str, float]:
        self._last_prices = self.market.fetch_mark_prices(symbols)
        return dict(self._last_prices)

    def fetch_top_of_book(self, symbol: str) -> tuple[float, float]:
        return self.market.fetch_book_ticker(symbol)

    def fetch_closed_klines(self, symbol: str, timeframe: str, limit: int = 260) -> pd.DataFrame:
        return self.market.fetch_latest_closed_klines(symbol, timeframe, limit=limit)

    def fetch_recent_funding(self, symbol: str, limit: int = 30) -> pd.DataFrame:
        return self.market.fetch_recent_funding(symbol, limit=limit)

    def _reload_from_disk(self) -> None:
        """Reload persisted paper state so out-of-process containers (e.g. watchdog) stay in sync."""
        self.broker.load()

    def get_balances(self) -> tuple[float, float]:
        self._reload_from_disk()
        return self.broker.equity(self._last_prices), self.broker.cash

    def get_open_positions(self) -> dict[str, dict[str, Any]]:
        self._reload_from_disk()
        out: dict[str, dict[str, Any]] = {}
        for sym, pos in self.broker.positions.items():
            mp = self._last_prices.get(sym, pos.entry_price)
            out[sym] = {
                "symbol": sym,
                "side": pos.side,
                "qty": pos.qty,
                "entry_price": pos.entry_price,
                "mark_price": mp,
                "unrealized_pnl": pos.unrealized_pnl(mp),
                "liquidation_price": pos.liquidation_price,
                "leverage": pos.leverage,
                "margin_type": "ISOLATED",
            }
        return out

    def get_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        self._reload_from_disk()
        rows = []
        for sym, p in self.broker.positions.items():
            if symbol is None or sym == symbol:
                sp = self._stops.get(sym, p.stop_price)
                if sp > 0.0:
                    rows.append(
                        {
                            "order_id": f"paper_stop_{sym}",
                            "symbol": sym,
                            "side": "SELL" if p.side == "LONG" else "BUY",
                            "type": "STOP_MARKET",
                            "stop_price": sp,
                            "is_stop": True,
                        }
                    )
        return rows

    def ensure_leverage(self, symbol: str, leverage: int, margin_type: str = "ISOLATED") -> None:
        _ = (symbol, leverage, margin_type)

    def _execute_paper_fill(
        self,
        symbol: str,
        order_side: str,
        qty: float,
        fill_price: float,
        fee_rate: float,
        spec: SymbolSpec,
        reduce_only: bool,
    ) -> OrderStatusSnapshot:
        self._seq += 1
        oid = f"paper_{self._seq}"
        rounded_qty = floor_to_step(qty, spec.step_size)
        if rounded_qty <= 0.0:
            return OrderStatusSnapshot(oid, "REJECTED", 0.0, 0.0)

        existing = self.broker.positions.get(symbol)
        desired_side: Side = "LONG" if order_side.upper() == "BUY" else "SHORT"

        if existing is not None and existing.side != desired_side:
            close_qty = min(rounded_qty, existing.qty)
            if close_qty >= existing.qty - 1e-12:
                self.broker.close_position(symbol=symbol, mark_price=fill_price, reason="NET_REBALANCE")
                self._stops.pop(symbol, None)
            else:
                fraction = close_qty / existing.qty
                released_margin = existing.margin * fraction
                gross = (
                    (fill_price - existing.entry_price) * close_qty
                    if existing.side == "LONG"
                    else (existing.entry_price - fill_price) * close_qty
                )
                fee = close_qty * fill_price * fee_rate
                self.broker.cash += max(0.0, released_margin + gross - fee)
                existing.qty = floor_to_step(existing.qty - close_qty, spec.step_size)
                existing.margin -= released_margin
                self.broker.save()
            return OrderStatusSnapshot(oid, "FILLED", close_qty, fill_price)

        if reduce_only:
            return OrderStatusSnapshot(oid, "CANCELED", 0.0, 0.0)

        lev = float(self.broker.config.execution.default_leverage_setting)
        notional = rounded_qty * fill_price
        margin = notional / lev
        fee = notional * fee_rate
        if margin + fee > self.broker.cash:
            return OrderStatusSnapshot(oid, "REJECTED", 0.0, 0.0)

        self.broker.cash -= margin + fee
        if existing is None:
            stop_default = fill_price * 0.90 if desired_side == "LONG" else fill_price * 1.10
            liq = self.broker.risk.estimate_liquidation_price(desired_side, fill_price, lev)
            self.broker.positions[symbol] = Position(
                symbol=symbol,
                side=desired_side,
                entry_time=int(time.time() * 1000),
                entry_price=fill_price,
                qty=rounded_qty,
                margin=margin,
                leverage=lev,
                initial_stop=stop_default,
                stop_price=stop_default,
                liquidation_price=liq,
                entry_fee=fee,
                highest_price=fill_price,
                lowest_price=fill_price,
            )
        else:
            tot_qty = floor_to_step(existing.qty + rounded_qty, spec.step_size)
            avg_entry = (existing.entry_price * existing.qty + fill_price * rounded_qty) / tot_qty
            existing.entry_price = avg_entry
            existing.qty = tot_qty
            existing.margin += margin
            existing.entry_fee += fee
            existing.liquidation_price = self.broker.risk.estimate_liquidation_price(
                existing.side, avg_entry, lev
            )

        self.broker.save()
        return OrderStatusSnapshot(oid, "FILLED", rounded_qty, fill_price)

    def place_post_only_limit(
        self,
        symbol: str,
        order_side: str,
        qty: float,
        price: float,
        spec: SymbolSpec,
        reduce_only: bool = False,
    ) -> str:
        bid, ask = self.fetch_top_of_book(symbol)
        px = round_price_to_tick(price, spec.tick_size)
        if order_side.upper() == "BUY" and px >= ask:
            raise PostOnlyRejectedError(f"BUY post-only {px} crosses ask {ask}")
        if order_side.upper() == "SELL" and px <= bid:
            raise PostOnlyRejectedError(f"SELL post-only {px} crosses bid {bid}")
        snap = self._execute_paper_fill(
            symbol=symbol,
            order_side=order_side,
            qty=qty,
            fill_price=px,
            fee_rate=self.broker.config.execution.maker_fee_rate,
            spec=spec,
            reduce_only=reduce_only,
        )
        self._last_paper_snap = snap
        return snap.order_id

    def get_order_status(self, symbol: str, order_id: str) -> OrderStatusSnapshot:
        _ = symbol
        snap = getattr(self, "_last_paper_snap", None)
        if snap is not None and snap.order_id == order_id:
            return snap
        return OrderStatusSnapshot(order_id, "FILLED", 0.0, 0.0)

    def cancel_order(self, symbol: str, order_id: str) -> None:
        _ = (symbol, order_id)

    def cancel_all_orders(self, symbol: str) -> None:
        self._stops.pop(symbol, None)

    def place_market_order(
        self,
        symbol: str,
        order_side: str,
        qty: float,
        spec: SymbolSpec,
        reduce_only: bool = False,
    ) -> OrderStatusSnapshot:
        bid, ask = self.fetch_top_of_book(symbol)
        slip = self.broker.config.execution.slippage_rate
        raw_px = ask * (1.0 + slip) if order_side.upper() == "BUY" else bid * (1.0 - slip)
        return self._execute_paper_fill(
            symbol=symbol,
            order_side=order_side,
            qty=qty,
            fill_price=raw_px,
            fee_rate=self.broker.config.execution.taker_fee_rate,
            spec=spec,
            reduce_only=reduce_only,
        )

    def place_protective_stop(
        self,
        symbol: str,
        position_side: Side,
        qty: float,
        stop_price: float,
        spec: SymbolSpec,
    ) -> str:
        _ = (position_side, qty)
        rounded = round_price_to_tick(stop_price, spec.tick_size)
        self._stops[symbol] = rounded
        if symbol in self.broker.positions:
            self.broker.positions[symbol].stop_price = rounded
            self.broker.save()
        return f"paper_stop_{symbol}"

    def close(self) -> None:
        self.market.close()
