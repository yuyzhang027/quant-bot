from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from quant_bot.backtest.metrics import compute_metrics
from quant_bot.core.config import BotConfig
from quant_bot.core.models import (
    BacktestResult,
    EquityPoint,
    Position,
    Side,
    SymbolSpec,
    TradeRecord,
)
from quant_bot.portfolio.capital_tiers import CapitalTierConfig, CapitalTierManager, TierName
from quant_bot.portfolio.risk_manager import floor_to_step
from quant_bot.strategy.cta_tsmom import CtaTsmomConfig, CtaTsmomStrategy
from quant_bot.strategy.funding_carry import FundingCarryBacktester, FundingCarryConfig
from quant_bot.strategy.momentum_rotation import (
    CrossSectionalMomentumStrategy,
    MomentumRotationConfig,
)


class MomentumRotationBacktester:
    """
    Event-driven backtester for dollar-neutral Cross-Sectional Momentum Rotation.
    Includes exchange fees, slippage, 8h funding rates, stepSize/minNotional, and liquidation.
    """

    def __init__(
        self,
        bot_config: BotConfig,
        mom_config: MomentumRotationConfig,
        specs: dict[str, SymbolSpec],
        initial_equity: float | None = None,
        effective_fee_rate: float | None = None,
    ) -> None:
        self.bot_config = bot_config
        self.mom_config = mom_config
        self.specs = specs
        self.initial_equity = (
            float(initial_equity)
            if initial_equity is not None
            else float(bot_config.risk.initial_equity)
        )
        self.effective_fee_rate = (
            float(effective_fee_rate)
            if effective_fee_rate is not None
            else float(bot_config.execution.taker_fee_rate)
        )
        self.strategy = CrossSectionalMomentumStrategy(mom_config)

    def run(
        self,
        klines_by_symbol: dict[str, pd.DataFrame],
        funding_by_symbol: dict[str, pd.DataFrame] | None = None,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> BacktestResult:
        prepared: dict[str, pd.DataFrame] = {}
        row_maps: dict[str, dict[int, int]] = {}
        all_timestamps: set[int] = set()

        for sym in self.bot_config.symbols:
            raw_df = klines_by_symbol.get(sym)
            if raw_df is None or raw_df.empty:
                continue
            ind_df = self.strategy.prepare(raw_df)
            if start_ms is not None:
                ind_df = ind_df[ind_df["open_time"] >= start_ms]
            if end_ms is not None:
                ind_df = ind_df[ind_df["open_time"] <= end_ms]
            ind_df = ind_df.reset_index(drop=True)
            if ind_df.empty:
                continue
            prepared[sym] = ind_df
            ts_list = ind_df["open_time"].astype(int).tolist()
            row_maps[sym] = {ts: idx for idx, ts in enumerate(ts_list)}
            all_timestamps.update(ts_list)

        timeline = sorted(all_timestamps)
        if not timeline:
            return BacktestResult(
                initial_equity=self.initial_equity,
                final_equity=self.initial_equity,
                metrics=compute_metrics(self.initial_equity, [], []),
            )

        funding_events: dict[str, list[tuple[int, float]]] = {}
        funding_cursors: dict[str, int] = {}
        first_ts = timeline[0]
        for sym in prepared:
            f_df = (funding_by_symbol or {}).get(sym)
            events = (
                list(
                    zip(
                        f_df["funding_time"].astype(int).tolist(),
                        f_df["funding_rate"].astype(float).tolist(),
                    )
                )
                if f_df is not None and not f_df.empty
                else []
            )
            funding_events[sym] = events
            c = 0
            while c < len(events) and events[c][0] <= first_ts:
                c += 1
            funding_cursors[sym] = c

        cash = self.initial_equity
        positions: dict[str, Position] = {}
        trades: list[TradeRecord] = []
        equity_curve: list[EquityPoint] = []
        pending_target: tuple[str, str] | None = None
        bars_since_rebalance = self.mom_config.rebalance_bars

        slip = self.bot_config.execution.slippage_rate
        fee_rate = self.effective_fee_rate
        mmr = self.bot_config.execution.maintenance_margin_rate
        lev = self.mom_config.leg_leverage

        def mark_equity(ts_val: int, col: str = "close") -> tuple[float, float, float]:
            used_m = 0.0
            unrl = 0.0
            for s, p in positions.items():
                used_m += p.margin
                idx = row_maps[s].get(ts_val)
                if idx is not None:
                    unrl += p.unrealized_pnl(float(prepared[s].iloc[idx][col]))
            return cash + used_m + unrl, used_m, unrl

        def close_pos(sym: str, ts_val: int, exit_px: float, reason: str, liquidated: bool = False) -> None:
            nonlocal cash
            pos = positions.pop(sym)
            if liquidated:
                gross_pnl = -pos.margin
                exit_fee = 0.0
                returned = 0.0
            else:
                gross_pnl = (
                    (exit_px - pos.entry_price) * pos.qty
                    if pos.side == "LONG"
                    else (pos.entry_price - exit_px) * pos.qty
                )
                exit_fee = pos.qty * exit_px * fee_rate
                returned = max(0.0, pos.margin + gross_pnl - exit_fee)

            cash += returned
            net_pnl = returned - pos.margin - pos.entry_fee - pos.funding_paid
            init_risk = pos.initial_risk_per_unit * pos.qty
            r_mult = (net_pnl / init_risk) if init_risk > 0.0 else 0.0
            rom = (net_pnl / pos.margin) if pos.margin > 0.0 else 0.0
            eq_after = cash + sum(p.margin for p in positions.values())
            trades.append(
                TradeRecord(
                    symbol=sym,
                    side=pos.side,
                    entry_time=pos.entry_time,
                    exit_time=ts_val,
                    entry_price=pos.entry_price,
                    exit_price=exit_px,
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
            )

        def open_leg(sym: str, side: Side, ts_val: int, target_notional: float) -> None:
            nonlocal cash
            idx = row_maps[sym].get(ts_val)
            spec = self.specs.get(sym)
            if idx is None or spec is None or target_notional <= 0.0:
                return
            bar_open = float(prepared[sym].iloc[idx]["open"])
            fill_px = bar_open * (1.0 + slip) if side == "LONG" else bar_open * (1.0 - slip)
            max_by_cash = (cash * 0.90) / ((1.0 / lev) + fee_rate)
            eff_notional = min(target_notional, max_by_cash)
            qty = floor_to_step(eff_notional / fill_px, spec.step_size)
            if qty < spec.min_qty or qty * fill_px < spec.min_notional:
                return
            notional = qty * fill_px
            margin = notional / lev
            entry_fee = notional * fee_rate
            if margin + entry_fee > cash:
                return
            stop_px = (
                fill_px * (1.0 - self.mom_config.leg_stop_loss_pct)
                if side == "LONG"
                else fill_px * (1.0 + self.mom_config.leg_stop_loss_pct)
            )
            liq_px = (
                max(fill_px * (1.0 - (1.0 / lev) + mmr), 0.0)
                if side == "LONG"
                else fill_px * (1.0 + (1.0 / lev) - mmr)
            )
            cash -= margin + entry_fee
            positions[sym] = Position(
                symbol=sym,
                side=side,
                entry_time=ts_val,
                entry_price=fill_px,
                qty=qty,
                margin=margin,
                leverage=lev,
                initial_stop=stop_px,
                stop_price=stop_px,
                liquidation_price=liq_px,
                entry_fee=entry_fee,
                highest_price=fill_px,
                lowest_price=fill_px,
            )

        for bar_i, ts in enumerate(timeline):
            for sym in prepared:
                events = funding_events[sym]
                cursor = funding_cursors[sym]
                if sym in positions:
                    pos = positions[sym]
                    idx = row_maps[sym].get(ts)
                    mark_px = float(prepared[sym].iloc[idx]["open"]) if idx is not None else pos.entry_price
                    while cursor < len(events) and events[cursor][0] <= ts:
                        _, rate = events[cursor]
                        cost = pos.qty * mark_px * rate
                        if pos.side == "SHORT":
                            cost = -cost
                        cash -= cost
                        pos.funding_paid += cost
                        cursor += 1
                else:
                    while cursor < len(events) and events[cursor][0] <= ts:
                        cursor += 1
                funding_cursors[sym] = cursor

            if pending_target is not None:
                long_sym, short_sym = pending_target
                desired: dict[str, Side] = {long_sym: "LONG", short_sym: "SHORT"}
                for sym in list(positions.keys()):
                    if desired.get(sym) != positions[sym].side:
                        idx = row_maps[sym].get(ts)
                        if idx is not None:
                            bar_open = float(prepared[sym].iloc[idx]["open"])
                            pos = positions[sym]
                            exit_px = (
                                bar_open * (1.0 - slip)
                                if pos.side == "LONG"
                                else bar_open * (1.0 + slip)
                            )
                            close_pos(sym, ts, exit_px, "REBALANCE")

                eq_open, _, _ = mark_equity(ts, col="open")
                leg_notional = eq_open * self.mom_config.leg_notional_ratio
                for sym, side in desired.items():
                    if sym not in positions:
                        open_leg(sym, side, ts, leg_notional)
                pending_target = None

            for sym in list(positions.keys()):
                idx = row_maps[sym].get(ts)
                if idx is None:
                    continue
                row = prepared[sym].iloc[idx]
                bar_open = float(row["open"])
                bar_high = float(row["high"])
                bar_low = float(row["low"])
                pos = positions[sym]

                if pos.side == "LONG":
                    if bar_low <= pos.liquidation_price:
                        close_pos(sym, ts, pos.liquidation_price, "LIQUIDATION", liquidated=True)
                    elif bar_low <= pos.stop_price:
                        raw_exit = min(bar_open, pos.stop_price)
                        close_pos(sym, ts, raw_exit * (1.0 - slip), "EMERGENCY_STOP")
                else:
                    if bar_high >= pos.liquidation_price:
                        close_pos(sym, ts, pos.liquidation_price, "LIQUIDATION", liquidated=True)
                    elif bar_high >= pos.stop_price:
                        raw_exit = max(bar_open, pos.stop_price)
                        close_pos(sym, ts, raw_exit * (1.0 + slip), "EMERGENCY_STOP")

            eq_close, used_m, unrl = mark_equity(ts, col="close")
            equity_curve.append(
                EquityPoint(
                    timestamp=ts,
                    equity=eq_close,
                    cash=cash,
                    used_margin=used_m,
                    unrealized_pnl=unrl,
                    open_positions=len(positions),
                )
            )

            bars_since_rebalance += 1
            if bars_since_rebalance >= self.mom_config.rebalance_bars and bar_i < len(timeline) - 1:
                ranked = self.strategy.rank_at_timestamp(prepared, row_maps, ts)
                if ranked is not None:
                    pending_target = (ranked[0], ranked[1])
                    bars_since_rebalance = 0

        last_ts = timeline[-1]
        for sym in list(positions.keys()):
            idx = row_maps[sym].get(last_ts)
            if idx is None:
                continue
            bar_close = float(prepared[sym].iloc[idx]["close"])
            pos = positions[sym]
            exit_px = bar_close * (1.0 - slip) if pos.side == "LONG" else bar_close * (1.0 + slip)
            close_pos(sym, last_ts, exit_px, "END_OF_BACKTEST")

        final_eq = cash
        if equity_curve:
            equity_curve[-1] = EquityPoint(
                timestamp=last_ts,
                equity=final_eq,
                cash=cash,
                used_margin=0.0,
                unrealized_pnl=0.0,
                open_positions=0,
            )

        metrics = compute_metrics(self.initial_equity, equity_curve, trades)
        return BacktestResult(
            initial_equity=self.initial_equity,
            final_equity=final_eq,
            trades=trades,
            equity_curve=equity_curve,
            metrics=metrics,
        )


class CtaTsmomBacktester:
    """
    Event-driven backtester for Continuous Multi-Horizon Volatility-Targeted CTA TSMOM.
    """

    def __init__(
        self,
        symbols: list[str],
        cfg: CtaTsmomConfig | None = None,
        initial_equity: float = 100.0,
        fee_plus_slippage_rate: float = 0.0010,
    ) -> None:
        self.symbols = symbols
        self.cfg = cfg or CtaTsmomConfig()
        self.initial_equity = float(initial_equity)
        self.fee_plus_slippage_rate = float(fee_plus_slippage_rate)
        self.strategy = CtaTsmomStrategy(self.cfg)

    def run(
        self,
        klines_by_symbol: dict[str, pd.DataFrame],
        funding_by_symbol: dict[str, pd.DataFrame] | None = None,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> BacktestResult:
        prepared: dict[str, pd.DataFrame] = {}
        row_maps: dict[str, dict[int, int]] = {}

        for sym in self.symbols:
            raw = klines_by_symbol.get(sym)
            if raw is None or raw.empty:
                continue
            ind = self.strategy.prepare(raw)
            f_df = (funding_by_symbol or {}).get(sym)
            if f_df is not None and not f_df.empty:
                ft = f_df.copy()
                ft["open_time"] = (ft["funding_time"].astype(int) // (4 * 3600 * 1000)) * (
                    4 * 3600 * 1000
                )
                f_agg = ft.groupby("open_time")["funding_rate"].sum()
                ind["fund"] = ind["open_time"].map(f_agg).fillna(0.0)
            else:
                ind["fund"] = 0.0

            if start_ms is not None:
                ind = ind[ind["open_time"] >= start_ms]
            if end_ms is not None:
                ind = ind[ind["open_time"] <= end_ms]
            ind = ind.reset_index(drop=True)
            if ind.empty:
                continue
            prepared[sym] = ind
            row_maps[sym] = {int(t): i for i, t in enumerate(ind["open_time"])}

        if not prepared:
            return BacktestResult(
                initial_equity=self.initial_equity,
                final_equity=self.initial_equity,
                metrics=compute_metrics(self.initial_equity, [], []),
            )

        common_ts = sorted(set.intersection(*(set(m.keys()) for m in row_maps.values())))
        if len(common_ts) < 2:
            return BacktestResult(
                initial_equity=self.initial_equity,
                final_equity=self.initial_equity,
                metrics=compute_metrics(self.initial_equity, [], []),
            )

        eq = self.initial_equity
        weights = {s: 0.0 for s in prepared}
        curve: list[EquityPoint] = [EquityPoint(int(common_ts[0]), eq, eq, 0.0, 0.0, 0)]
        rebalance_events = 0

        for i in range(1, len(common_ts)):
            t0, t1 = common_ts[i - 1], common_ts[i]
            bar_ret = 0.0
            for s in prepared:
                w = weights[s]
                if w != 0.0:
                    p0 = float(prepared[s].iloc[row_maps[s][t0]]["close"])
                    p1 = float(prepared[s].iloc[row_maps[s][t1]]["close"])
                    fr = float(prepared[s].iloc[row_maps[s][t1]]["fund"])
                    bar_ret += w * ((p1 / p0) - 1.0) - w * fr
            eq *= 1.0 + bar_ret

            if i % self.cfg.rebalance_bars == 0:
                new_w = self.strategy.compute_target_weights(
                    prepared, row_maps, t1, weights, risk_scale=1.0
                )
                turnover = sum(abs(new_w[s] - weights[s]) for s in prepared)
                if turnover > 1e-6:
                    rebalance_events += 1
                    eq *= max(0.0, 1.0 - turnover * self.fee_plus_slippage_rate)
                    weights = new_w

            open_cnt = sum(1 for v in weights.values() if abs(v) > 0.01)
            curve.append(EquityPoint(int(t1), eq, eq, 0.0, 0.0, open_cnt))

        metrics = compute_metrics(self.initial_equity, curve, [])
        metrics["rebalance_events"] = rebalance_events
        return BacktestResult(
            initial_equity=self.initial_equity,
            final_equity=eq,
            trades=[],
            equity_curve=curve,
            metrics=metrics,
        )


@dataclass
class TierBacktestSummary:
    tier_label: str
    initial_equity: float
    metrics: dict[str, float | int | str]
    yearly_breakdown: dict[str, dict[str, float]]
    equity_curve: list[EquityPoint]


@dataclass
class AllWeatherAuditReport:
    fee_model: str
    correlation_matrix: dict[str, dict[str, float]]
    sleeve_metrics: dict[str, dict[str, float | int | str]]
    tier_summaries: dict[str, TierBacktestSummary]
    btc_benchmark_curve: list[EquityPoint]
    btc_yearly_returns: dict[str, float]


def _yearly_stats(curve: list[EquityPoint]) -> dict[str, dict[str, float]]:
    if not curve:
        return {}
    df = pd.DataFrame([{"ts": p.timestamp, "eq": p.equity} for p in curve])
    df["year"] = pd.to_datetime(df["ts"], unit="ms", utc=True).dt.year
    out: dict[str, dict[str, float]] = {}
    for yr, grp in df.groupby("year"):
        if len(grp) < 30:
            continue
        start_eq = float(grp["eq"].iloc[0])
        end_eq = float(grp["eq"].iloc[-1])
        ret_pct = ((end_eq / start_eq) - 1.0) * 100.0 if start_eq > 0 else 0.0
        peak = grp["eq"].cummax()
        dd_pct = float(((peak - grp["eq"]) / peak).max() * 100.0)
        pts = [EquityPoint(int(r.ts), float(r.eq), float(r.eq), 0, 0, 0) for r in grp.itertuples()]
        m = compute_metrics(start_eq, pts, [])
        out[str(int(yr))] = {
            "return_pct": round(ret_pct, 2),
            "max_drawdown_pct": round(dd_pct, 2),
            "sharpe": float(m["sharpe_ratio"]),
        }
    return out


def run_all_weather_4y_audit(
    bot_config: BotConfig,
    specs: dict[str, SymbolSpec],
    klines_by_symbol: dict[str, pd.DataFrame],
    funding_by_symbol: dict[str, pd.DataFrame],
    *,
    use_maker_fees: bool = True,
) -> AllWeatherAuditReport:
    """
    4-year multi-regime audit of the All-Weather 3-Engine Portfolio
    (CTA TSMOM + Dollar-Neutral XSMOM + Delta-Neutral Funding Carry) across capital tiers.
    """
    syms_small = [s for s in bot_config.symbols if s != "BTCUSDT" and s in klines_by_symbol]
    syms_full = list(syms_small)
    if "BTCUSDT" in klines_by_symbol and "BTCUSDT" not in syms_full:
        syms_full = ["BTCUSDT"] + syms_full

    fee_slip = 0.0004 if use_maker_fees else 0.0010
    xsmom_fee = bot_config.execution.maker_fee_rate if use_maker_fees else bot_config.execution.taker_fee_rate
    fee_model = "MAKER-FIRST (2bp + 2bp slip)" if use_maker_fees else "CONSERVATIVE TAKER (5bp + 5bp slip)"

    tsmom_cfg = CtaTsmomConfig(target_annual_vol=0.24)
    tsmom5_res = CtaTsmomBacktester(syms_small, tsmom_cfg, 100.0, fee_slip).run(
        klines_by_symbol, funding_by_symbol
    )
    tsmom6_res = CtaTsmomBacktester(syms_full, tsmom_cfg, 100.0, fee_slip).run(
        klines_by_symbol, funding_by_symbol
    )

    xm_bot = bot_config.model_copy(deep=True)
    xm_bot.symbols = syms_small
    xm_bot.execution.slippage_rate = fee_slip / 2.0
    xsmom_cfg = MomentumRotationConfig(
        lookback_windows=bot_config.momentum.lookback_windows,
        vol_lookback_bars=bot_config.momentum.vol_lookback_bars,
        rebalance_bars=bot_config.momentum.rebalance_bars,
        leg_notional_ratio=0.50,
    )
    xsmom_res = MomentumRotationBacktester(
        xm_bot, xsmom_cfg, specs, initial_equity=100.0, effective_fee_rate=xsmom_fee
    ).run(klines_by_symbol, funding_by_symbol)

    carry_res = FundingCarryBacktester(syms_full, FundingCarryConfig(), 100.0).run(
        klines_by_symbol, funding_by_symbol
    )

    def _to_series(curve: list[EquityPoint]) -> pd.Series:
        return (
            pd.DataFrame([{"ts": p.timestamp, "eq": p.equity} for p in curve])
            .drop_duplicates("ts")
            .set_index("ts")["eq"]
        )

    aligned = pd.concat(
        {
            "tsmom5": _to_series(tsmom5_res.equity_curve),
            "tsmom6": _to_series(tsmom6_res.equity_curve),
            "xsmom": _to_series(xsmom_res.equity_curve),
            "carry": _to_series(carry_res.equity_curve),
        },
        axis=1,
    ).dropna()

    dt_idx = pd.to_datetime(aligned.index, unit="ms", utc=True)
    daily_df = aligned.set_index(dt_idx).resample("1D").last().pct_change().dropna()
    corr_raw = daily_df[["tsmom6", "xsmom", "carry"]].corr().fillna(0.0)
    corr_map = {
        r: {c: round(float(corr_raw.loc[r, c]), 3) for c in ("tsmom6", "xsmom", "carry")}
        for r in ("tsmom6", "xsmom", "carry")
    }

    bar_rets = aligned.pct_change().fillna(0.0)

    def _sim_tier(label: str, init_eq: float, override: TierName | None, smooth: bool) -> TierBacktestSummary:
        mgr = CapitalTierManager(
            CapitalTierConfig(
                tier_override=override or "AUTO",
                enable_smooth_transition=smooth,
                enable_drawdown_throttle=True,
            )
        )
        eq = init_eq
        peak = eq
        curve: list[EquityPoint] = []
        for ts, row in bar_rets.iterrows():
            dd = (peak - eq) / peak if peak > 0 else 0.0
            prof = mgr.profile_for_equity(eq, current_drawdown_pct=dd)
            ts_col = "tsmom6" if prof.allow_btc_on_binance else "tsmom5"
            wts = prof.target_sleeve_weights
            step_r = (
                wts.get("tsmom", 0.0) * float(row[ts_col]) * prof.directional_scale
                + wts.get("xsmom", 0.0) * float(row["xsmom"]) * prof.directional_scale
                + wts.get("carry", 0.0) * float(row["carry"])
            )
            eq *= max(0.0, 1.0 + step_r)
            peak = max(peak, eq)
            curve.append(EquityPoint(int(ts), eq, eq, 0.0, 0.0, 0))
        return TierBacktestSummary(
            tier_label=label,
            initial_equity=init_eq,
            metrics=compute_metrics(init_eq, curve, []),
            yearly_breakdown=_yearly_stats(curve),
            equity_curve=curve,
        )

    tier_summaries = {
        "SMALL": _sim_tier("TIER 1 SMALL (100U Growth/Trial)", 100.0, "SMALL", False),
        "MEDIUM": _sim_tier("TIER 2 MEDIUM (1,000U Balanced)", 1000.0, "MEDIUM", False),
        "LARGE": _sim_tier("TIER 3 LARGE (10,000U Steady)", 10000.0, "LARGE", False),
        "ADAPTIVE_100U": _sim_tier("AUTO-ADAPTIVE (100U Continuous)", 100.0, None, True),
    }

    btc_curve: list[EquityPoint] = []
    btc_yearly: dict[str, float] = {}
    if "BTCUSDT" in klines_by_symbol:
        bdf = klines_by_symbol["BTCUSDT"].set_index("open_time").reindex(aligned.index).dropna()
        if not bdf.empty:
            b0 = float(bdf["close"].iloc[0])
            for ts, row in bdf.iterrows():
                val = 100.0 * (float(row["close"]) / b0)
                btc_curve.append(EquityPoint(int(ts), val, val, 0.0, 0.0, 1))
            btc_yearly = {yr: info["return_pct"] for yr, info in _yearly_stats(btc_curve).items()}

    return AllWeatherAuditReport(
        fee_model=fee_model,
        correlation_matrix=corr_map,
        sleeve_metrics={
            "tsmom_5coin": tsmom5_res.metrics,
            "tsmom_6coin_btc": tsmom6_res.metrics,
            "xsmom_dollar_neutral": xsmom_res.metrics,
            "funding_carry": carry_res.metrics,
        },
        tier_summaries=tier_summaries,
        btc_benchmark_curve=btc_curve,
        btc_yearly_returns=btc_yearly,
    )
