from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import pandas as pd

from quant_bot.strategy.indicators import atr


@dataclass(frozen=True)
class CtaTsmomConfig:
    """
    Continuous Multi-Horizon Volatility-Targeted Time-Series Momentum (CTA TSMOM).

    Based on Moskowitz, Ooi & Pedersen (2012):
      - Computes volatility-normalized returns across 4 horizons (7d, 14d, 30d, 60d on 4h bars),
        squashed via `tanh` to [-1, +1] to cap extreme outlier distortion.
      - Scales each asset's target weight inversely to its trailing realized volatility:
            w_i = (target_annual_vol / (sqrt(N) * realized_vol_i)) * signal_i
      - Applies a rebalance deadband so small noise fluctuations do NOT incur turnover fees.
    """

    horizons: tuple[int, ...] = (42, 84, 180, 360)  # 7d, 14d, 30d, 60d on 4h bars
    vol_lookback_bars: int = 60                     # 10d realized volatility on 4h bars
    min_ann_vol: float = 0.25
    target_annual_vol: float = 0.22
    max_weight_per_symbol: float = 0.60
    max_gross_leverage: float = 2.0
    rebalance_bars: int = 6                         # Daily rebalance check (6 x 4h = 24h)
    rebalance_deadband: float = 0.25
    emergency_stop_atr: float = 4.5                 # Wide exchange-side crash stop


class CtaTsmomStrategy:
    """Strictly causal multi-horizon volatility-targeted CTA trend engine."""

    def __init__(self, cfg: CtaTsmomConfig | None = None) -> None:
        self.cfg = cfg or CtaTsmomConfig()

    def prepare(self, df: pd.DataFrame) -> pd.DataFrame:
        out = df.sort_values("open_time").reset_index(drop=True).copy()
        bar_ret = out["close"].pct_change()
        ann_vol = (
            bar_ret.rolling(
                window=self.cfg.vol_lookback_bars,
                min_periods=max(20, self.cfg.vol_lookback_bars // 2),
            ).std()
            * math.sqrt(6.0 * 365.0)
        )
        out["tsmom_ann_vol"] = ann_vol.clip(lower=self.cfg.min_ann_vol)

        sigs = []
        for h in self.cfg.horizons:
            r = out["close"].pct_change(h)
            vol_h = (
                bar_ret.rolling(window=h, min_periods=max(20, h // 2)).std()
                * math.sqrt(float(h))
            ).replace(0.0, np.nan)
            z = r / vol_h
            sigs.append(np.tanh(z * 0.75))

        out["tsmom_sig"] = pd.concat(sigs, axis=1).mean(axis=1, skipna=True)
        out["atr"] = atr(out, 14)
        return out

    def compute_target_weights(
        self,
        prepared: dict[str, pd.DataFrame],
        row_maps: dict[str, dict[int, int]],
        ts: int,
        current_weights: dict[str, float],
        risk_scale: float = 1.0,
    ) -> dict[str, float]:
        symbols = list(prepared.keys())
        n = max(len(symbols), 1)
        eff_target_vol = self.cfg.target_annual_vol * max(risk_scale, 0.0)
        eff_max_gross = self.cfg.max_gross_leverage * max(risk_scale, 0.5)

        raw_w: dict[str, float] = {}
        for sym in symbols:
            idx = row_maps[sym].get(ts)
            if idx is None:
                raw_w[sym] = current_weights.get(sym, 0.0)
                continue
            row = prepared[sym].iloc[idx]
            sig = float(row["tsmom_sig"])
            avol = float(row["tsmom_ann_vol"])
            if math.isnan(sig) or math.isnan(avol) or avol <= 0.0:
                raw_w[sym] = 0.0
                continue
            w = (eff_target_vol / (math.sqrt(n) * avol)) * sig
            cap = self.cfg.max_weight_per_symbol * max(risk_scale, 0.5)
            raw_w[sym] = float(np.clip(w, -cap, cap))

        gross = sum(abs(v) for v in raw_w.values())
        if gross > eff_max_gross and gross > 0.0:
            scale = eff_max_gross / gross
            raw_w = {s: v * scale for s, v in raw_w.items()}

        # Apply deadband so tiny drift doesn't trigger wasteful fees
        final_w: dict[str, float] = {}
        for sym in symbols:
            prev_w = current_weights.get(sym, 0.0)
            cand_w = raw_w[sym]
            diff = abs(cand_w - prev_w)
            thresh = self.cfg.rebalance_deadband * max(abs(prev_w), 0.15)
            if diff >= thresh:
                final_w[sym] = cand_w
            else:
                final_w[sym] = prev_w
        return final_w
