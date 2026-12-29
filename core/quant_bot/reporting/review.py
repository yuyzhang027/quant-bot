from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class ReviewSummary:
    period_days: int
    generated_at_utc: str
    snapshots_count: int
    start_equity_usd: float
    end_equity_usd: float
    period_return_pct: float
    btc_period_return_pct: float
    alpha_vs_btc_pct: float
    period_max_drawdown_pct: float
    capital_tier: str
    maker_fill_ratio_pct: float
    saved_crossed_notional_usd: float
    open_positions_count: int
    kill_switch_active: bool

    def to_markdown(self) -> str:
        lines = [
            f"# Quant Bot Review ({self.period_days}D)",
            f"- Generated (UTC): `{self.generated_at_utc}`",
            f"- Capital Tier: `{self.capital_tier}` | Open Positions: `{self.open_positions_count}`",
            f"- Equity: `${self.start_equity_usd:.2f}` -> `${self.end_equity_usd:.2f}` "
            f"(`{self.period_return_pct:+.2f}%`)",
            f"- BTC Buy-and-Hold ({self.period_days}D): `{self.btc_period_return_pct:+.2f}%` "
            f"| Alpha vs BTC: `{self.alpha_vs_btc_pct:+.2f}%`",
            f"- Period Max Drawdown: `{self.period_max_drawdown_pct:.2f}%`",
            f"- Maker Fill Ratio: `{self.maker_fill_ratio_pct:.1f}%` "
            f"| Netting Saved Notional: `${self.saved_crossed_notional_usd:.2f}`",
            f"- Kill-Switch Active: `{self.kill_switch_active}` | Snapshots: `{self.snapshots_count}`",
        ]
        return "\n".join(lines)

    def to_compact_text(self) -> str:
        return (
            f"{self.period_days}D Review | Eq ${self.start_equity_usd:.2f}->${self.end_equity_usd:.2f} "
            f"({self.period_return_pct:+.2f}%) | BTC {self.btc_period_return_pct:+.2f}% "
            f"(Alpha {self.alpha_vs_btc_pct:+.2f}%) | MaxDD {self.period_max_drawdown_pct:.2f}% | "
            f"Maker {self.maker_fill_ratio_pct:.1f}% | Tier {self.capital_tier}"
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def generate_review_report(
    jsonl_path: Path,
    heartbeat_path: Path | None = None,
    *,
    days: int = 7,
    now_ms: int | None = None,
) -> ReviewSummary:
    ts_now = now_ms if now_ms is not None else int(time.time() * 1000)
    cutoff_ms = ts_now - max(1, int(days)) * 86_400_000
    generated_utc = datetime.fromtimestamp(ts_now / 1000.0, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )

    rows: list[dict[str, Any]] = []
    if jsonl_path.exists():
        with jsonl_path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    if int(rec.get("ts", 0)) >= cutoff_ms:
                        rows.append(rec)
                except Exception:
                    continue

    hb: dict[str, Any] = {}
    if heartbeat_path is not None and heartbeat_path.exists():
        try:
            with heartbeat_path.open("r", encoding="utf-8") as f:
                hb = json.load(f)
        except Exception:
            hb = {}

    if rows:
        start_eq = float(rows[0].get("equity_usd", 0.0))
        end_eq = float(rows[-1].get("equity_usd", start_eq))
        period_ret = ((end_eq / start_eq) - 1.0) * 100.0 if start_eq > 0 else 0.0

        btc_start = float(rows[0].get("btc_price", 0.0) or 0.0)
        btc_end = float(rows[-1].get("btc_price", 0.0) or 0.0)
        if btc_start > 0.0 and btc_end > 0.0:
            btc_ret = ((btc_end / btc_start) - 1.0) * 100.0
        else:
            btc_ret = float(rows[-1].get("btc_return_pct", 0.0)) - float(
                rows[0].get("btc_return_pct", 0.0)
            )

        peak = start_eq
        max_dd = 0.0
        for r in rows:
            eq = float(r.get("equity_usd", 0.0))
            peak = max(peak, eq)
            if peak > 0:
                max_dd = max(max_dd, (peak - eq) / peak * 100.0)
        tier = str(rows[-1].get("tier", hb.get("capital_tier", "SMALL")))
    else:
        end_eq = float(hb.get("equity_usdt", 0.0) or 0.0)
        start_eq = end_eq
        period_ret = 0.0
        btc_ret = 0.0
        max_dd = float(hb.get("drawdown_pct", 0.0) or 0.0)
        tier = str(hb.get("capital_tier", "SMALL"))

    maker_usd = float(hb.get("maker_filled_usd", 0.0) or 0.0)
    taker_usd = float(hb.get("taker_filled_usd", 0.0) or 0.0)
    tot_usd = maker_usd + taker_usd
    maker_ratio = (maker_usd / tot_usd * 100.0) if tot_usd > 0 else 0.0

    return ReviewSummary(
        period_days=int(days),
        generated_at_utc=generated_utc,
        snapshots_count=len(rows),
        start_equity_usd=round(start_eq, 2),
        end_equity_usd=round(end_eq, 2),
        period_return_pct=round(period_ret, 2),
        btc_period_return_pct=round(btc_ret, 2),
        alpha_vs_btc_pct=round(period_ret - btc_ret, 2),
        period_max_drawdown_pct=round(max_dd, 2),
        capital_tier=tier,
        maker_fill_ratio_pct=round(maker_ratio, 1),
        saved_crossed_notional_usd=round(float(hb.get("saved_crossed_notional_usd", 0.0) or 0.0), 2),
        open_positions_count=int(hb.get("open_positions_count", 0) or 0),
        kill_switch_active=bool(hb.get("kill_switch_active", False)),
    )
