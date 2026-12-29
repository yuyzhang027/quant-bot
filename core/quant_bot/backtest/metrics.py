from __future__ import annotations

import math

import numpy as np
import pandas as pd

from quant_bot.core.models import EquityPoint, TradeRecord


def compute_metrics(
    initial_equity: float,
    equity_curve: list[EquityPoint],
    trades: list[TradeRecord],
) -> dict[str, float | int | str]:
    if not equity_curve:
        return {
            "initial_equity": initial_equity,
            "final_equity": initial_equity,
            "total_return_pct": 0.0,
            "cagr_pct": 0.0,
            "max_drawdown_pct": 0.0,
            "calmar_ratio": 0.0,
            "sharpe_ratio": 0.0,
            "sortino_ratio": 0.0,
            "total_trades": 0,
            "win_rate_pct": 0.0,
            "profit_factor": 0.0,
            "avg_win_usd": 0.0,
            "avg_loss_usd": 0.0,
            "avg_r_multiple": 0.0,
            "max_consecutive_losses": 0,
            "total_fees_usd": 0.0,
            "total_funding_usd": 0.0,
            "liquidations": 0,
            "duration_days": 0.0,
        }

    eq_df = pd.DataFrame(
        [{"timestamp": p.timestamp, "equity": p.equity} for p in equity_curve]
    )
    eq_df["dt"] = pd.to_datetime(eq_df["timestamp"], unit="ms", utc=True)
    eq_df = eq_df.set_index("dt").sort_index()

    final_equity = float(eq_df["equity"].iloc[-1])
    total_return_pct = ((final_equity / initial_equity) - 1.0) * 100.0

    duration_days = max(
        (eq_df.index[-1] - eq_df.index[0]).total_seconds() / 86400.0,
        1.0 / 24.0,
    )
    years = duration_days / 365.25
    if final_equity > 0.0 and years > 0.0:
        cagr_pct = ((final_equity / initial_equity) ** (1.0 / years) - 1.0) * 100.0
    else:
        cagr_pct = -100.0

    running_peak = eq_df["equity"].cummax()
    drawdowns = (running_peak - eq_df["equity"]) / running_peak.replace(0.0, np.nan)
    max_drawdown_pct = float(drawdowns.max() * 100.0) if not drawdowns.isna().all() else 0.0
    calmar_ratio = (cagr_pct / max_drawdown_pct) if max_drawdown_pct > 0.0 else 0.0

    # Daily resampled equity returns for standard annualized Sharpe & Sortino
    daily_eq = eq_df["equity"].resample("1D").last().dropna()
    daily_ret = daily_eq.pct_change().dropna()
    if len(daily_ret) >= 2 and float(daily_ret.std(ddof=1)) > 0.0:
        sharpe_ratio = float((daily_ret.mean() / daily_ret.std(ddof=1)) * math.sqrt(365.0))
        downside = daily_ret[daily_ret < 0.0]
        downside_std = float(downside.std(ddof=1)) if len(downside) >= 2 else 0.0
        sortino_ratio = (
            float((daily_ret.mean() / downside_std) * math.sqrt(365.0))
            if downside_std > 0.0
            else 0.0
        )
    else:
        sharpe_ratio = 0.0
        sortino_ratio = 0.0

    total_trades = len(trades)
    wins = [t for t in trades if t.net_pnl > 0.0]
    losses = [t for t in trades if t.net_pnl <= 0.0]
    win_rate_pct = (len(wins) / total_trades * 100.0) if total_trades > 0 else 0.0

    gross_profit = sum(t.net_pnl for t in wins)
    gross_loss = abs(sum(t.net_pnl for t in losses))
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0.0 else (99.0 if gross_profit > 0 else 0.0)

    avg_win_usd = (gross_profit / len(wins)) if wins else 0.0
    avg_loss_usd = (-gross_loss / len(losses)) if losses else 0.0
    avg_r = (sum(t.r_multiple for t in trades) / total_trades) if total_trades > 0 else 0.0

    max_consec_losses = 0
    curr_streak = 0
    for t in trades:
        if t.net_pnl <= 0.0:
            curr_streak += 1
            max_consec_losses = max(max_consec_losses, curr_streak)
        else:
            curr_streak = 0

    total_fees = sum(t.entry_fee + t.exit_fee for t in trades)
    total_funding = sum(t.funding_paid for t in trades)
    liquidations = sum(1 for t in trades if t.exit_reason == "LIQUIDATION")

    return {
        "initial_equity": round(initial_equity, 4),
        "final_equity": round(final_equity, 4),
        "total_return_pct": round(total_return_pct, 2),
        "cagr_pct": round(cagr_pct, 2),
        "max_drawdown_pct": round(max_drawdown_pct, 2),
        "calmar_ratio": round(calmar_ratio, 2),
        "sharpe_ratio": round(sharpe_ratio, 2),
        "sortino_ratio": round(sortino_ratio, 2),
        "total_trades": total_trades,
        "win_rate_pct": round(win_rate_pct, 2),
        "profit_factor": round(profit_factor, 2),
        "avg_win_usd": round(avg_win_usd, 4),
        "avg_loss_usd": round(avg_loss_usd, 4),
        "avg_r_multiple": round(avg_r, 3),
        "max_consecutive_losses": max_consec_losses,
        "total_fees_usd": round(total_fees, 4),
        "total_funding_usd": round(total_funding, 4),
        "liquidations": liquidations,
        "duration_days": round(duration_days, 1),
    }


def format_metrics_table(title: str, metrics: dict[str, float | int | str]) -> str:
    lines = [
        f"=== {title} ===",
        f"Duration (days)        : {metrics['duration_days']}",
        f"Initial -> Final (USDT): {metrics['initial_equity']:.2f} -> {metrics['final_equity']:.2f}",
        f"Total Return (%)       : {metrics['total_return_pct']:+.2f}%",
        f"CAGR (%)               : {metrics['cagr_pct']:+.2f}%",
        f"Max Drawdown (%)       : {metrics['max_drawdown_pct']:.2f}%",
        f"Sharpe / Sortino       : {metrics['sharpe_ratio']:.2f} / {metrics['sortino_ratio']:.2f}",
        f"Calmar Ratio           : {metrics['calmar_ratio']:.2f}",
        f"Trades / Win Rate      : {metrics['total_trades']} / {metrics['win_rate_pct']:.2f}%",
        f"Profit Factor / Avg R  : {metrics['profit_factor']:.2f} / {metrics['avg_r_multiple']:+.3f}R",
        f"Avg Win / Avg Loss ($) : {metrics['avg_win_usd']:+.2f} / {metrics['avg_loss_usd']:+.2f}",
        f"Max Consec. Losses     : {metrics['max_consecutive_losses']}",
        f"Total Fees / Funding($): {metrics['total_fees_usd']:.2f} / {metrics['total_funding_usd']:+.2f}",
        f"Liquidations           : {metrics['liquidations']}",
    ]
    return "\n".join(lines)
