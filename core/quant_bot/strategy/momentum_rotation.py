from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class MomentumRotationConfig:
    """
    Dollar-neutral Cross-Sectional Momentum Rotation configuration.

    Every `rebalance_bars`, ranks all symbols in the universe by a causal
    multi-horizon risk-adjusted momentum composite (average of return / realized vol
    across `lookback_windows`, reducing single-horizon endpoint noise):
      - Long the top-1 strongest symbol
      - Short the bottom-1 weakest symbol
    Holding unchanged legs skips unnecessary turnover fees.
    """

    lookback_windows: tuple[int, ...] = (42, 84, 126)  # 7d, 14d, 21d on 4h bars
    vol_lookback_bars: int = 42        # 7 days realized vol on 4h bars
    rebalance_bars: int = 30           # Rebalance every 5 days on 4h bars
    leg_notional_ratio: float = 0.60   # 0.60x sleeve equity Long + 0.60x Short (gross 1.2x, net ~0)
    leg_leverage: float = 2.0          # Isolated margin leverage per leg
    leg_stop_loss_pct: float = 0.15    # Emergency hard stop per leg
    min_score_spread: float = 0.0      # Minimum top-minus-bottom score spread to hold positions


class CrossSectionalMomentumStrategy:
    """Computes strictly causal multi-horizon risk-adjusted momentum rankings across symbols."""

    def __init__(self, cfg: MomentumRotationConfig) -> None:
        self.cfg = cfg

    def prepare(self, df: pd.DataFrame) -> pd.DataFrame:
        out = df.copy()
        bar_ret = np.log(out["close"] / out["close"].shift(1))
        vol = bar_ret.rolling(
            window=self.cfg.vol_lookback_bars,
            min_periods=self.cfg.vol_lookback_bars,
        ).std().replace(0.0, np.nan)

        horizon_scores = []
        for lb in self.cfg.lookback_windows:
            ret = out["close"].pct_change(lb)
            horizon_scores.append(ret / (vol * np.sqrt(lb)))

        out["mom_vol"] = vol
        out["mom_score"] = pd.concat(horizon_scores, axis=1).mean(axis=1, skipna=False)
        return out

    def rank_at_timestamp(
        self,
        prepared: dict[str, pd.DataFrame],
        row_maps: dict[str, dict[int, int]],
        ts: int,
    ) -> tuple[str, str, float] | None:
        scores: list[tuple[float, str]] = []
        for sym, df in prepared.items():
            idx = row_maps[sym].get(ts)
            if idx is None:
                continue
            val = float(df.iloc[idx]["mom_score"])
            if np.isnan(val) or not np.isfinite(val):
                continue
            scores.append((val, sym))

        if len(scores) < 2:
            return None

        scores.sort(key=lambda item: item[0])
        bottom_score, short_sym = scores[0]
        top_score, long_sym = scores[-1]
        spread = top_score - bottom_score
        if long_sym == short_sym or spread < self.cfg.min_score_spread:
            return None
        return long_sym, short_sym, spread
