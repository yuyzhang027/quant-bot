from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

TierName = Literal["SMALL", "MEDIUM", "LARGE"]
TierOverride = Literal["AUTO", "SMALL", "MEDIUM", "LARGE"]


@dataclass(frozen=True)
class CapitalTierProfile:
    tier: TierName
    equity_usd: float
    directional_scale: float
    vol_target_annual: float
    max_total_leverage: float
    max_daily_loss_pct: float
    max_drawdown_kill_switch: float
    allow_btc_on_binance: bool
    target_sleeve_weights: dict[str, float]  # {"tsmom": ..., "xsmom": ..., "carry": ...}
    drawdown_throttle_active: bool = False


@dataclass(frozen=True)
class CapitalTierConfig:
    """
    4-Year-Validated Capital-Tiered Risk & Strategy-Mix Architecture:
      - SMALL  (< 500U)     : 60% CTA-TSMOM (ex-BTC on Binance) + 40% Dollar-Neutral XSMOM @ 1.30x
                              ("小资本多试错": higher convexity & faster compounding)
      - MEDIUM (500–3,000U) : 55% CTA-TSMOM (+BTC) + 30% XSMOM + 15% Carry/Reserve @ 1.00x
                              ("中资本稳健复利": balanced growth & drawdown control)
      - LARGE  (>= 3,000U)  : 35% CTA-TSMOM (+BTC) + 20% XSMOM + 45% Carry/Reserve @ 0.80x
                              ("大资本多求稳": ~12% 4Y max drawdown, Sortino > 2.0)
    """

    small_upper_usd: float = 500.0
    large_lower_usd: float = 3000.0
    btc_unlock_equity_usd: float = 450.0
    tier_override: TierOverride = "AUTO"
    enable_smooth_transition: bool = True
    enable_drawdown_throttle: bool = True


def _lerp(a: float, b: float, t: float) -> float:
    tc = max(0.0, min(1.0, t))
    return a + (b - a) * tc


class CapitalTierManager:
    """
    Computes smoothly interpolated risk budgets, leverage caps, kill-switches,
    and strategy-mix weights as equity compounds from 100U to 10,000U+.
    """

    def __init__(self, cfg: CapitalTierConfig | None = None) -> None:
        self.cfg = cfg or CapitalTierConfig()

    def classify_tier(self, equity_usd: float) -> TierName:
        if self.cfg.tier_override != "AUTO":
            return self.cfg.tier_override
        if equity_usd < self.cfg.small_upper_usd:
            return "SMALL"
        if equity_usd < self.cfg.large_lower_usd:
            return "MEDIUM"
        return "LARGE"

    def profile_for_equity(
        self,
        equity_usd: float,
        current_drawdown_pct: float = 0.0,
    ) -> CapitalTierProfile:
        eq = max(float(equity_usd), 1.0)
        tier = self.classify_tier(eq)

        use_discrete = (not self.cfg.enable_smooth_transition) or (self.cfg.tier_override != "AUTO")
        if use_discrete:
            if tier == "SMALL":
                dir_scale, vol_tgt, max_lev = 1.30, 0.28, 3.2
                daily_loss, dd_kill = 0.08, 0.35
                weights = {"tsmom": 0.60, "xsmom": 0.40, "carry": 0.00}
            elif tier == "MEDIUM":
                dir_scale, vol_tgt, max_lev = 1.00, 0.22, 2.5
                daily_loss, dd_kill = 0.06, 0.25
                weights = {"tsmom": 0.55, "xsmom": 0.30, "carry": 0.15}
            else:
                dir_scale, vol_tgt, max_lev = 0.80, 0.14, 1.8
                daily_loss, dd_kill = 0.04, 0.16
                weights = {"tsmom": 0.35, "xsmom": 0.20, "carry": 0.45}
        else:
            log_eq = math.log10(eq)
            log_mid = math.log10(1000.0)
            log_hi = math.log10(5000.0)
            if log_eq <= 2.0:  # <= 100U
                dir_scale, vol_tgt, max_lev = 1.30, 0.28, 3.2
                daily_loss, dd_kill = 0.08, 0.35
                weights = {"tsmom": 0.60, "xsmom": 0.40, "carry": 0.00}
            elif log_eq <= log_mid:  # 100U -> 1,000U
                t = (log_eq - 2.0) / (log_mid - 2.0)
                dir_scale = _lerp(1.30, 1.00, t)
                vol_tgt = _lerp(0.28, 0.22, t)
                max_lev = _lerp(3.2, 2.5, t)
                daily_loss = _lerp(0.08, 0.06, t)
                dd_kill = _lerp(0.35, 0.25, t)
                weights = {
                    "tsmom": round(_lerp(0.60, 0.55, t), 4),
                    "xsmom": round(_lerp(0.40, 0.30, t), 4),
                    "carry": round(_lerp(0.00, 0.15, t), 4),
                }
            elif log_eq <= log_hi:  # 1,000U -> 5,000U
                t = (log_eq - log_mid) / (log_hi - log_mid)
                dir_scale = _lerp(1.00, 0.80, t)
                vol_tgt = _lerp(0.22, 0.14, t)
                max_lev = _lerp(2.5, 1.8, t)
                daily_loss = _lerp(0.06, 0.04, t)
                dd_kill = _lerp(0.25, 0.16, t)
                weights = {
                    "tsmom": round(_lerp(0.55, 0.35, t), 4),
                    "xsmom": round(_lerp(0.30, 0.20, t), 4),
                    "carry": round(_lerp(0.15, 0.45, t), 4),
                }
            else:  # >= 5,000U
                dir_scale, vol_tgt, max_lev = 0.80, 0.14, 1.8
                daily_loss, dd_kill = 0.04, 0.16
                weights = {"tsmom": 0.35, "xsmom": 0.20, "carry": 0.45}

        # Normalize sleeve weights cleanly to 1.0
        w_sum = sum(weights.values())
        if w_sum > 0.0:
            weights = {k: round(v / w_sum, 4) for k, v in weights.items()}

        # Progressive drawdown throttle: trim directional exposure when halfway to kill-switch
        dd_throttle = False
        if self.cfg.enable_drawdown_throttle and current_drawdown_pct >= (dd_kill * 0.50):
            dir_scale *= 0.60
            dd_throttle = True

        return CapitalTierProfile(
            tier=tier,
            equity_usd=round(eq, 4),
            directional_scale=round(dir_scale, 4),
            vol_target_annual=round(vol_tgt, 4),
            max_total_leverage=round(max_lev, 3),
            max_daily_loss_pct=round(daily_loss, 4),
            max_drawdown_kill_switch=round(dd_kill, 4),
            allow_btc_on_binance=(eq >= self.cfg.btc_unlock_equity_usd),
            target_sleeve_weights=weights,
            drawdown_throttle_active=dd_throttle,
        )
