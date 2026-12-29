from __future__ import annotations

import json
import math
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

DriftStatus = Literal["HEALTHY", "DEGRADED", "SUSPENDED"]


@dataclass(frozen=True)
class SleeveBaseline:
    sleeve: str
    expected_win_rate: float
    expected_avg_r: float
    max_slippage_bps: float = 10.0
    soft_drawdown_pct: float = 0.18
    hard_drawdown_pct: float = 0.28
    min_trades_for_check: int = 10
    rolling_window: int = 20


DEFAULT_SLEEVE_BASELINES: dict[str, SleeveBaseline] = {
    "trend": SleeveBaseline(
        sleeve="trend",
        expected_win_rate=0.36,
        expected_avg_r=0.24,
        max_slippage_bps=10.0,
        soft_drawdown_pct=0.22,
        hard_drawdown_pct=0.32,
    ),
    "momentum": SleeveBaseline(
        sleeve="momentum",
        expected_win_rate=0.46,
        expected_avg_r=0.12,
        max_slippage_bps=10.0,
        soft_drawdown_pct=0.18,
        hard_drawdown_pct=0.28,
    ),
    "reversion": SleeveBaseline(
        sleeve="reversion",
        expected_win_rate=0.55,
        expected_avg_r=0.18,
        max_slippage_bps=8.0,
        soft_drawdown_pct=0.12,
        hard_drawdown_pct=0.20,
    ),
}


@dataclass
class TradeObservation:
    sleeve: str
    symbol: str
    timestamp_ms: int
    net_pnl: float
    r_multiple: float
    slippage_bps: float = 0.0


@dataclass
class SleeveDriftReport:
    sleeve: str
    status: DriftStatus
    weight_multiplier: float
    sample_trades: int
    realized_win_rate: float
    realized_avg_r: float
    realized_slippage_bps: float
    current_drawdown_pct: float
    reasons: list[str] = field(default_factory=list)


class LiveDriftMonitor:
    """
    Compares live/testnet sleeve performance against backtest statistical baselines.

    Actions:
    - HEALTHY   (multiplier = 1.0): within statistical tolerance.
    - DEGRADED  (multiplier = 0.5): soft drawdown exceeded, win-rate z-score < -1.96,
      negative rolling expectancy, or mean execution slippage exceeds budget.
    - SUSPENDED (multiplier = 0.0): hard sleeve drawdown breached or severe rolling R collapse.
    """

    def __init__(
        self,
        state_path: Path,
        baselines: dict[str, SleeveBaseline] | None = None,
    ) -> None:
        self.state_path = state_path
        self.baselines = baselines or dict(DEFAULT_SLEEVE_BASELINES)
        self.trades_by_sleeve: dict[str, list[TradeObservation]] = {
            k: [] for k in self.baselines
        }
        self.sleeve_cum_pnl: dict[str, float] = {k: 0.0 for k in self.baselines}
        self.sleeve_peak_pnl: dict[str, float] = {k: 0.0 for k in self.baselines}
        self.reference_equity: float = 100.0
        self.load()

    def load(self) -> None:
        if not self.state_path.exists():
            return
        with self.state_path.open("r", encoding="utf-8") as f:
            raw = json.load(f)
        self.reference_equity = float(raw.get("reference_equity", 100.0))
        self.sleeve_cum_pnl.update(
            {k: float(v) for k, v in raw.get("sleeve_cum_pnl", {}).items()}
        )
        self.sleeve_peak_pnl.update(
            {k: float(v) for k, v in raw.get("sleeve_peak_pnl", {}).items()}
        )
        for sleeve, items in raw.get("trades_by_sleeve", {}).items():
            self.trades_by_sleeve[sleeve] = [TradeObservation(**it) for it in items]

    def save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "updated_at_utc": int(time.time() * 1000),
            "reference_equity": self.reference_equity,
            "sleeve_cum_pnl": self.sleeve_cum_pnl,
            "sleeve_peak_pnl": self.sleeve_peak_pnl,
            "trades_by_sleeve": {
                k: [asdict(obs) for obs in v[-100:]]
                for k, v in self.trades_by_sleeve.items()
            },
        }
        tmp = self.state_path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp, self.state_path)

    def record_trade(self, obs: TradeObservation, reference_equity: float | None = None) -> None:
        if reference_equity is not None and reference_equity > 0.0:
            self.reference_equity = reference_equity
        self.trades_by_sleeve.setdefault(obs.sleeve, []).append(obs)
        curr = self.sleeve_cum_pnl.get(obs.sleeve, 0.0) + obs.net_pnl
        self.sleeve_cum_pnl[obs.sleeve] = curr
        self.sleeve_peak_pnl[obs.sleeve] = max(self.sleeve_peak_pnl.get(obs.sleeve, 0.0), curr)
        self.save()

    def evaluate_sleeve(self, sleeve: str) -> SleeveDriftReport:
        base = self.baselines[sleeve]
        history = self.trades_by_sleeve.get(sleeve, [])
        window = history[-base.rolling_window :]
        n = len(window)

        peak = self.sleeve_peak_pnl.get(sleeve, 0.0)
        curr = self.sleeve_cum_pnl.get(sleeve, 0.0)
        denom = max(self.reference_equity, 1.0)
        dd_pct = max(0.0, (peak - curr) / denom)

        if n == 0:
            status: DriftStatus = "HEALTHY"
            mult = 1.0
            reasons: list[str] = []
            if dd_pct >= base.hard_drawdown_pct:
                status, mult, reasons = "SUSPENDED", 0.0, [f"hard_drawdown({dd_pct:.1%})"]
            elif dd_pct >= base.soft_drawdown_pct:
                status, mult, reasons = "DEGRADED", 0.5, [f"soft_drawdown({dd_pct:.1%})"]
            return SleeveDriftReport(
                sleeve=sleeve,
                status=status,
                weight_multiplier=mult,
                sample_trades=0,
                realized_win_rate=base.expected_win_rate,
                realized_avg_r=base.expected_avg_r,
                realized_slippage_bps=0.0,
                current_drawdown_pct=round(dd_pct, 4),
                reasons=reasons,
            )

        wins = sum(1 for t in window if t.net_pnl > 0.0)
        win_rate = wins / n
        avg_r = sum(t.r_multiple for t in window) / n
        avg_slip = sum(t.slippage_bps for t in window) / n

        reasons = []
        suspended = False
        degraded = False

        if dd_pct >= base.hard_drawdown_pct:
            suspended = True
            reasons.append(f"hard_drawdown({dd_pct:.1%}>={base.hard_drawdown_pct:.1%})")
        elif dd_pct >= base.soft_drawdown_pct:
            degraded = True
            reasons.append(f"soft_drawdown({dd_pct:.1%}>={base.soft_drawdown_pct:.1%})")

        if n >= base.min_trades_for_check:
            if avg_r <= -0.35:
                suspended = True
                reasons.append(f"severe_negative_avg_r({avg_r:+.2f}R)")
            elif avg_r < -0.10:
                degraded = True
                reasons.append(f"negative_rolling_avg_r({avg_r:+.2f}R)")

            p0 = base.expected_win_rate
            se = math.sqrt(max(p0 * (1.0 - p0) / n, 1e-9))
            z_wr = (win_rate - p0) / se
            if z_wr < -1.96:
                degraded = True
                reasons.append(f"win_rate_drift({win_rate:.1%} vs {p0:.1%}, z={z_wr:+.2f})")

            if avg_slip > base.max_slippage_bps:
                degraded = True
                reasons.append(f"excess_slippage({avg_slip:.1f}bps>{base.max_slippage_bps:.1f}bps)")

        if suspended:
            status = "SUSPENDED"
            mult = 0.0
        elif degraded:
            status = "DEGRADED"
            mult = 0.5
        else:
            status = "HEALTHY"
            mult = 1.0

        return SleeveDriftReport(
            sleeve=sleeve,
            status=status,
            weight_multiplier=mult,
            sample_trades=n,
            realized_win_rate=round(win_rate, 4),
            realized_avg_r=round(avg_r, 4),
            realized_slippage_bps=round(avg_slip, 2),
            current_drawdown_pct=round(dd_pct, 4),
            reasons=reasons,
        )

    def evaluate_all(self) -> dict[str, SleeveDriftReport]:
        return {sleeve: self.evaluate_sleeve(sleeve) for sleeve in self.baselines}

    def weight_multipliers(self) -> dict[str, float]:
        return {k: rep.weight_multiplier for k, rep in self.evaluate_all().items()}
