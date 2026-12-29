from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from quant_bot.core.models import BacktestResult, EquityPoint


@dataclass(frozen=True)
class FundingCarryConfig:
    """
    Delta-Neutral Positive Funding Carry (Cash-and-Carry: 1x Spot Long + 1x Perp Short).

    Designed as the low-drawdown capital-preservation anchor for Medium/Large capital tiers:
      - Enters delta-neutral carry on top liquid coins whose trailing 3-day average 8h
        funding rate exceeds `enter_funding_bp`.
      - Exits cleanly back to USDT cash whenever 3-day average funding drops below
        `exit_funding_bp`, avoiding negative-funding bleed during bear crashes.
      - Zero net directional beta (`corr ~ 0.05` with Trend & Momentum).
    """

    funding_ma_periods: int = 9     # 3 days of 8h funding settlements
    enter_funding_bp: float = 0.70  # Enter when 3d avg >= +0.70 bp / 8h (~7.7% APY)
    exit_funding_bp: float = 0.10   # Exit when 3d avg < +0.10 bp / 8h
    max_slots: int = 3
    notional_multiplier: float = 0.667  # 1x Spot + 2x Perp Short -> 0.667x delta-neutral notional
    roundtrip_cost_rate: float = 0.0014


class FundingCarryStrategy:
    """Evaluates causal funding carry eligibility across a multi-symbol universe."""

    def __init__(self, cfg: FundingCarryConfig | None = None) -> None:
        self.cfg = cfg or FundingCarryConfig()

    def select_active_symbols(
        self,
        funding_ma_bp_by_symbol: dict[str, float],
        currently_active: set[str],
    ) -> set[str]:
        next_active = set(currently_active)
        for sym in list(next_active):
            if funding_ma_bp_by_symbol.get(sym, 0.0) < self.cfg.exit_funding_bp:
                next_active.discard(sym)

        candidates = sorted(
            [
                (bp, sym)
                for sym, bp in funding_ma_bp_by_symbol.items()
                if sym not in next_active and bp >= self.cfg.enter_funding_bp
            ],
            reverse=True,
        )
        for _, sym in candidates:
            if len(next_active) >= self.cfg.max_slots:
                break
            next_active.add(sym)
        return next_active


class FundingCarryBacktester:
    """Simulates delta-neutral funding carry on real 8h historical funding rates."""

    def __init__(
        self,
        symbols: list[str],
        cfg: FundingCarryConfig | None = None,
        initial_equity: float = 100.0,
    ) -> None:
        self.symbols = symbols
        self.cfg = cfg or FundingCarryConfig()
        self.initial_equity = float(initial_equity)
        self.strategy = FundingCarryStrategy(self.cfg)

    def run(
        self,
        klines_by_symbol: dict[str, pd.DataFrame],
        funding_by_symbol: dict[str, pd.DataFrame],
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> BacktestResult:
        from quant_bot.backtest.metrics import compute_metrics

        ref_sym = next((s for s in self.symbols if s in klines_by_symbol and not klines_by_symbol[s].empty), None)
        if ref_sym is None:
            return BacktestResult(
                initial_equity=self.initial_equity,
                final_equity=self.initial_equity,
                metrics=compute_metrics(self.initial_equity, [], []),
            )

        grid_df = klines_by_symbol[ref_sym]
        if start_ms is not None:
            grid_df = grid_df[grid_df["open_time"] >= start_ms]
        if end_ms is not None:
            grid_df = grid_df[grid_df["open_time"] <= end_ms]
        grid = sorted(grid_df["open_time"].astype(int).unique().tolist())
        if not grid:
            return BacktestResult(
                initial_equity=self.initial_equity,
                final_equity=self.initial_equity,
                metrics=compute_metrics(self.initial_equity, [], []),
            )

        series_map: dict[str, pd.Series] = {}
        for sym in self.symbols:
            f = funding_by_symbol.get(sym)
            if f is None or f.empty:
                series_map[sym] = pd.Series(0.0, index=grid)
                continue
            tmp = f.copy()
            tmp["ts4h"] = (tmp["funding_time"].astype(int) // (4 * 3600 * 1000)) * (4 * 3600 * 1000)
            series_map[sym] = tmp.groupby("ts4h")["funding_rate"].sum().reindex(grid).fillna(0.0)

        fm = pd.DataFrame(series_map, index=grid)
        bars_window = self.cfg.funding_ma_periods * 2  # Two 4h bars per 8h funding print
        # Strictly causal trailing average 8h funding rate in basis points
        ma_bp = ((fm.rolling(bars_window, min_periods=max(4, bars_window // 3)).sum() / self.cfg.funding_ma_periods) * 1e4).shift(1)

        eq = self.initial_equity
        active: set[str] = set()
        curve: list[EquityPoint] = []
        half_cost = self.cfg.roundtrip_cost_rate / 2.0

        for ts in grid:
            slot_notional = (eq * self.cfg.notional_multiplier) / max(self.cfg.max_slots, 1)
            row = fm.loc[ts]
            for sym in active:
                eq += slot_notional * float(row[sym])

            m_row = ma_bp.loc[ts]
            bp_map = {
                sym: float(m_row[sym])
                for sym in self.symbols
                if pd.notna(m_row[sym])
            }
            next_active = self.strategy.select_active_symbols(bp_map, active)
            changed = len(active ^ next_active)
            if changed > 0:
                eq -= changed * slot_notional * half_cost
            active = next_active

            curve.append(
                EquityPoint(
                    timestamp=int(ts),
                    equity=eq,
                    cash=eq,
                    used_margin=len(active) * slot_notional,
                    unrealized_pnl=0.0,
                    open_positions=len(active),
                )
            )

        metrics = compute_metrics(self.initial_equity, curve, [])
        return BacktestResult(
            initial_equity=self.initial_equity,
            final_equity=eq,
            trades=[],
            equity_curve=curve,
            metrics=metrics,
        )
