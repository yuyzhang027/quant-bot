from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import pandas as pd

from quant_bot.core.models import Side, SymbolSpec
from quant_bot.portfolio.risk_manager import floor_to_step, round_price_to_tick


@dataclass(frozen=True)
class RiskParityConfig:
    vol_lookback_days: int = 30
    min_annual_vol_floor: float = 0.08
    min_sleeve_weight: float = 0.15
    max_sleeve_weight: float = 0.55
    target_portfolio_vol: float = 0.35


class RiskParityAllocator:
    """
    Inverse-volatility Risk-Parity sleeve allocator with drift-multiplier scaling.

    Each sleeve's base weight is inversely proportional to its trailing realized
    annualized volatility:
        raw_i = drift_multiplier_i / max(vol_i, min_annual_vol_floor)
    If a sleeve is scaled down or suspended by the Live Drift Monitor (`drift_multiplier < 1`),
    its capital allocation automatically shrinks without destabilizing healthy sleeves.
    """

    def __init__(self, cfg: RiskParityConfig | None = None) -> None:
        self.cfg = cfg or RiskParityConfig()

    def compute_weights(
        self,
        daily_returns_by_sleeve: dict[str, pd.Series],
        drift_multipliers: dict[str, float] | None = None,
    ) -> dict[str, float]:
        sleeves = list(daily_returns_by_sleeve.keys())
        if not sleeves:
            return {}

        mults = drift_multipliers or {}
        inv_vols: dict[str, float] = {}

        for name in sleeves:
            m = max(0.0, min(1.0, float(mults.get(name, 1.0))))
            if m <= 0.0:
                inv_vols[name] = 0.0
                continue
            series = daily_returns_by_sleeve[name].dropna().tail(self.cfg.vol_lookback_days)
            if len(series) >= 5:
                ann_vol = float(series.std(ddof=1)) * math.sqrt(365.0)
            else:
                ann_vol = 0.25
            eff_vol = max(ann_vol, self.cfg.min_annual_vol_floor)
            inv_vols[name] = m / eff_vol

        total_inv = sum(inv_vols.values())
        if total_inv <= 0.0:
            return {name: 0.0 for name in sleeves}

        raw_weights = {name: val / total_inv for name, val in inv_vols.items()}

        # Apply floor/cap across active sleeves, then re-normalize active weights
        active = [k for k, v in raw_weights.items() if v > 0.0]
        if len(active) <= 1:
            single_scale = max(0.0, min(1.0, float(mults.get(active[0], 1.0)))) if active else 0.0
            return {k: (single_scale if k in active else 0.0) for k in sleeves}

        clipped: dict[str, float] = {}
        for k in sleeves:
            if k not in active:
                clipped[k] = 0.0
            else:
                m = max(0.0, min(1.0, float(mults.get(k, 1.0))))
                lo = self.cfg.min_sleeve_weight * m
                hi = self.cfg.max_sleeve_weight
                clipped[k] = min(max(raw_weights[k], lo), hi)

        clip_sum = sum(clipped.values())
        # Respect overall drift reduction if all sleeves were scaled down
        avg_active_mult = float(np.mean([max(0.0, min(1.0, float(mults.get(k, 1.0)))) for k in active]))
        gross_budget = min(1.0, max(avg_active_mult, 0.0)) if all(float(mults.get(k, 1.0)) < 1.0 for k in active) else 1.0

        return {
            k: round((v / clip_sum) * gross_budget, 6) if clip_sum > 0 else 0.0
            for k, v in clipped.items()
        }


@dataclass(frozen=True)
class SleeveTargetPosition:
    sleeve: str
    symbol: str
    side: Side
    qty: float
    stop_price: float | None = None


@dataclass(frozen=True)
class NetPositionTarget:
    symbol: str
    side: Side | None          # None means flat (qty == 0)
    net_qty: float             # Always >= 0
    gross_sleeve_qty: float    # Sum of absolute sleeve quantities
    saved_crossed_qty: float   # Internal matched volume saved from exchange execution
    protective_stop: float | None
    contributing_sleeves: tuple[str, ...]


@dataclass(frozen=True)
class OrderDelta:
    symbol: str
    action: str                # "OPEN", "INCREASE", "REDUCE", "CLOSE", "FLIP"
    order_side: str            # "BUY" or "SELL"
    delta_qty: float           # Positive rounded order quantity
    reduce_only: bool
    target_side: Side | None
    target_net_qty: float
    protective_stop: float | None


class PositionNetter:
    """
    Aggregates desired positions from multiple independent strategy sleeves per symbol,
    cancels opposing long/short legs internally to save round-trip fees and margin,
    and computes minimal exchange delta orders.
    """

    def __init__(self, min_rebalance_notional_usd: float = 10.0) -> None:
        self.min_rebalance_notional_usd = min_rebalance_notional_usd

    def net_targets(
        self,
        sleeve_positions: list[SleeveTargetPosition],
        specs: dict[str, SymbolSpec],
        mark_prices: dict[str, float],
    ) -> dict[str, NetPositionTarget]:
        by_sym: dict[str, list[SleeveTargetPosition]] = {}
        for sp in sleeve_positions:
            if sp.qty > 0.0:
                by_sym.setdefault(sp.symbol, []).append(sp)

        results: dict[str, NetPositionTarget] = {}
        for sym, items in by_sym.items():
            spec = specs.get(sym)
            px = mark_prices.get(sym, 0.0)
            if spec is None or px <= 0.0:
                continue

            signed_sum = sum(it.qty if it.side == "LONG" else -it.qty for it in items)
            gross_sum = sum(it.qty for it in items)
            abs_net = floor_to_step(abs(signed_sum), spec.step_size)

            if abs_net < spec.min_qty or (abs_net * px) < spec.min_notional:
                results[sym] = NetPositionTarget(
                    symbol=sym,
                    side=None,
                    net_qty=0.0,
                    gross_sleeve_qty=gross_sum,
                    saved_crossed_qty=gross_sum,
                    protective_stop=None,
                    contributing_sleeves=tuple(sorted({it.sleeve for it in items})),
                )
                continue

            net_side: Side = "LONG" if signed_sum > 0 else "SHORT"
            aligned_stops = [
                it.stop_price
                for it in items
                if it.side == net_side and it.stop_price is not None and it.stop_price > 0.0
            ]
            protective_stop: float | None = None
            if aligned_stops:
                # Choose conservative protective stop on the net side (highest stop for LONG, lowest for SHORT)
                raw_stop = max(aligned_stops) if net_side == "LONG" else min(aligned_stops)
                protective_stop = round_price_to_tick(raw_stop, spec.tick_size)
                # Ensure valid side relative to current mark price
                if net_side == "LONG" and protective_stop >= px:
                    protective_stop = round_price_to_tick(px * 0.92, spec.tick_size)
                elif net_side == "SHORT" and protective_stop <= px:
                    protective_stop = round_price_to_tick(px * 1.08, spec.tick_size)
            else:
                # Fallback 12% emergency stop if only un-stopped sleeve contributed
                raw_stop = px * 0.88 if net_side == "LONG" else px * 1.12
                protective_stop = round_price_to_tick(raw_stop, spec.tick_size)

            saved = max(0.0, gross_sum - abs_net)
            results[sym] = NetPositionTarget(
                symbol=sym,
                side=net_side,
                net_qty=abs_net,
                gross_sleeve_qty=gross_sum,
                saved_crossed_qty=saved,
                protective_stop=protective_stop,
                contributing_sleeves=tuple(sorted({it.sleeve for it in items})),
            )

        return results

    def compute_order_deltas(
        self,
        net_targets: dict[str, NetPositionTarget],
        current_positions: dict[str, dict[str, object]],
        specs: dict[str, SymbolSpec],
        mark_prices: dict[str, float],
    ) -> list[OrderDelta]:
        all_syms = sorted(set(net_targets.keys()) | set(current_positions.keys()))
        deltas: list[OrderDelta] = []

        for sym in all_syms:
            spec = specs.get(sym)
            px = mark_prices.get(sym, 0.0)
            if spec is None or px <= 0.0:
                continue

            curr = current_positions.get(sym)
            curr_side: Side | None = curr["side"] if curr else None  # type: ignore[assignment]
            curr_qty = float(curr["qty"]) if curr else 0.0  # type: ignore[arg-type]
            curr_signed = curr_qty if curr_side == "LONG" else (-curr_qty if curr_side == "SHORT" else 0.0)

            tgt = net_targets.get(sym)
            tgt_side = tgt.side if tgt else None
            tgt_qty = tgt.net_qty if (tgt and tgt.side is not None) else 0.0
            tgt_signed = tgt_qty if tgt_side == "LONG" else (-tgt_qty if tgt_side == "SHORT" else 0.0)
            stop_px = tgt.protective_stop if tgt else None

            # Case 1: Target is FLAT, currently holding a position -> full CLOSE
            if tgt_side is None and curr_qty > 0.0 and curr_side is not None:
                close_side = "SELL" if curr_side == "LONG" else "BUY"
                deltas.append(
                    OrderDelta(
                        symbol=sym,
                        action="CLOSE",
                        order_side=close_side,
                        delta_qty=floor_to_step(curr_qty, spec.step_size),
                        reduce_only=True,
                        target_side=None,
                        target_net_qty=0.0,
                        protective_stop=None,
                    )
                )
                continue

            # Case 2: Flipping direction (e.g. LONG -> SHORT) -> close old first, then open new
            if curr_side is not None and tgt_side is not None and curr_side != tgt_side:
                close_side = "SELL" if curr_side == "LONG" else "BUY"
                open_side = "BUY" if tgt_side == "LONG" else "SELL"
                deltas.append(
                    OrderDelta(
                        symbol=sym,
                        action="CLOSE",
                        order_side=close_side,
                        delta_qty=floor_to_step(curr_qty, spec.step_size),
                        reduce_only=True,
                        target_side=None,
                        target_net_qty=0.0,
                        protective_stop=None,
                    )
                )
                deltas.append(
                    OrderDelta(
                        symbol=sym,
                        action="OPEN",
                        order_side=open_side,
                        delta_qty=tgt_qty,
                        reduce_only=False,
                        target_side=tgt_side,
                        target_net_qty=tgt_qty,
                        protective_stop=stop_px,
                    )
                )
                continue

            # Case 3: Same side (or opening from flat)
            diff = tgt_signed - curr_signed
            abs_diff = floor_to_step(abs(diff), spec.step_size)
            min_thresh = max(spec.min_notional, self.min_rebalance_notional_usd)
            if abs_diff < spec.min_qty or (abs_diff * px) < min_thresh:
                continue

            order_side = "BUY" if diff > 0 else "SELL"
            increasing = abs(tgt_signed) > abs(curr_signed)
            action = "OPEN" if curr_qty == 0.0 else ("INCREASE" if increasing else "REDUCE")
            deltas.append(
                OrderDelta(
                    symbol=sym,
                    action=action,
                    order_side=order_side,
                    delta_qty=abs_diff,
                    reduce_only=(not increasing),
                    target_side=tgt_side,
                    target_net_qty=tgt_qty,
                    protective_stop=stop_px,
                )
            )

        return deltas
