from __future__ import annotations

import json
import math
import os
import re
import time
from collections import deque
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from quant_bot import __version__

FORBIDDEN_KEY_FRAGMENTS: tuple[str, ...] = (
    "secret",
    "token",
    "api_key",
    "private_key",
    "password",
    "account_id",
    "order_id",
    "client_order",
    "liquidation",
    "entry_price",
    "ssh",
    "host_ip",
    "pid",
)

_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_SECRET_VALUE_RE = re.compile(r"(BEGIN [A-Z ]*PRIVATE KEY|gho_[A-Za-z0-9]{10,}|sk-[A-Za-z0-9]{16,})")


def assert_sanitized_payload(obj: Any, path: str = "root") -> None:
    """Recursively verifies that no forbidden key names, IPv4 addresses, or secret patterns appear."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            for bad in FORBIDDEN_KEY_FRAGMENTS:
                if bad in kl:
                    raise ValueError(f"Forbidden field detected in public metrics at {path}.{k}")
            assert_sanitized_payload(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            assert_sanitized_payload(item, f"{path}[{idx}]")
    elif isinstance(obj, str):
        if _IPV4_RE.search(obj):
            raise ValueError(f"IPv4-like address detected in public metrics at {path}: {obj!r}")
        if _SECRET_VALUE_RE.search(obj):
            raise ValueError(f"Secret-like string detected in public metrics at {path}")


def _iso_utc(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _annualized_sharpe_from_series(series: list[dict[str, Any]]) -> float:
    if len(series) < 3:
        return 0.0
    rets: list[float] = []
    dt_hours: list[float] = []
    for i in range(1, len(series)):
        eq0 = float(series[i - 1].get("equity_usd", 0.0))
        eq1 = float(series[i].get("equity_usd", 0.0))
        t0 = int(series[i - 1].get("ts", 0))
        t1 = int(series[i].get("ts", 0))
        if eq0 > 0.0 and t1 > t0:
            rets.append((eq1 / eq0) - 1.0)
            dt_hours.append((t1 - t0) / 3_600_000.0)
    if len(rets) < 2:
        return 0.0
    mean_r = sum(rets) / len(rets)
    var = sum((r - mean_r) ** 2 for r in rets) / (len(rets) - 1)
    std_r = math.sqrt(max(var, 0.0))
    if std_r <= 1e-12:
        return 0.0
    avg_h = max(sum(dt_hours) / len(dt_hours), 1e-3)
    periods_per_year = (365.0 * 24.0) / avg_h
    return round((mean_r / std_r) * math.sqrt(periods_per_year), 2)


def _tier_progress_pct(equity_usd: float, small_upper: float = 500.0, large_lower: float = 3000.0) -> float:
    if equity_usd < small_upper:
        return round(max(0.0, min(100.0, (equity_usd / small_upper) * 100.0)), 1)
    if equity_usd < large_lower:
        span = max(large_lower - small_upper, 1.0)
        return round(max(0.0, min(100.0, ((equity_usd - small_upper) / span) * 100.0)), 1)
    return 100.0


def load_changelog(changelog_path: Path | None) -> list[dict[str, str]]:
    if changelog_path is None or not changelog_path.exists():
        return []
    try:
        with changelog_path.open("r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, list):
            return []
        cleaned: list[dict[str, str]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            cleaned.append(
                {
                    "version": str(item.get("version", "")),
                    "date": str(item.get("date", "")),
                    "title": str(item.get("title", "")),
                    "summary": str(item.get("summary", "")),
                }
            )
        return cleaned
    except Exception:
        return []


def build_public_metrics_payload(
    *,
    project_name: str,
    mode: str,
    initial_capital_usd: float,
    equity_usd: float,
    available_usd: float,
    peak_equity_usd: float,
    tier: str,
    drawdown_throttle_active: bool,
    trading_paused: bool,
    engine_weights: dict[str, float],
    positions: dict[str, dict[str, Any]],
    mark_prices: dict[str, float],
    stop_symbols: set[str],
    maker_filled_usd: float,
    taker_filled_usd: float,
    saved_crossed_notional_usd: float,
    series: list[dict[str, Any]],
    changelog: list[dict[str, str]] | None = None,
    expose_position_symbols: bool = True,
    small_upper_usd: float = 500.0,
    large_lower_usd: float = 3000.0,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Builds a strictly allowlisted public JSON payload safe for open dashboards."""
    ts_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    init_eq = max(float(initial_capital_usd), 1e-6)
    total_ret_pct = ((equity_usd / init_eq) - 1.0) * 100.0
    dd_pct = ((peak_equity_usd - equity_usd) / peak_equity_usd * 100.0) if peak_equity_usd > 0 else 0.0
    max_dd_series = max((float(p.get("drawdown_pct", 0.0)) for p in series), default=dd_pct)
    max_dd_pct = max(dd_pct, max_dd_series)

    btc_ret_pct = float(series[-1].get("btc_return_pct", 0.0)) if series else 0.0
    alpha_vs_btc_pct = total_ret_pct - btc_ret_pct

    gross_notional = 0.0
    net_notional = 0.0
    protected_cnt = 0
    pos_summary: list[dict[str, Any]] = []
    for sym, pinfo in sorted(positions.items()):
        side = str(pinfo.get("side", "LONG")).upper()
        qty = float(pinfo.get("qty", 0.0) or 0.0)
        mark_px = float(mark_prices.get(sym, pinfo.get("mark_price", 0.0)) or 0.0)
        notional = abs(qty * mark_px)
        signed_notional = notional if side == "LONG" else -notional
        gross_notional += notional
        net_notional += signed_notional
        if sym in stop_symbols:
            protected_cnt += 1
        unrl = float(pinfo.get("unrealized_pnl", 0.0) or 0.0)
        unrl_pct = (unrl / equity_usd * 100.0) if equity_usd > 0 else 0.0
        weight_pct = (notional / equity_usd * 100.0) if equity_usd > 0 else 0.0
        if expose_position_symbols:
            pos_summary.append(
                {
                    "symbol": sym,
                    "side": side,
                    "weight_pct": round(weight_pct, 2),
                    "unrealized_pnl_pct": round(unrl_pct, 2),
                    "stop_protected": sym in stop_symbols,
                }
            )

    gross_exp_pct = (gross_notional / equity_usd * 100.0) if equity_usd > 0 else 0.0
    net_exp_pct = (net_notional / equity_usd * 100.0) if equity_usd > 0 else 0.0
    free_margin_pct = (available_usd / equity_usd * 100.0) if equity_usd > 0 else 0.0
    stop_cov_pct = (protected_cnt / len(positions) * 100.0) if positions else 100.0

    total_fill_usd = maker_filled_usd + taker_filled_usd
    maker_ratio_pct = (maker_filled_usd / total_fill_usd * 100.0) if total_fill_usd > 0 else 0.0

    clean_series = [
        {
            "ts": int(p["ts"]),
            "iso": _iso_utc(int(p["ts"])),
            "equity_usd": round(float(p["equity_usd"]), 4),
            "return_pct": round(float(p["return_pct"]), 2),
            "drawdown_pct": round(float(p["drawdown_pct"]), 2),
            "btc_return_pct": round(float(p.get("btc_return_pct", 0.0)), 2),
            "tier": str(p.get("tier", tier)),
        }
        for p in series
    ]

    payload: dict[str, Any] = {
        "meta": {
            "project_name": project_name,
            "version": __version__,
            "mode": mode,
            "updated_at_ms": ts_ms,
            "updated_at_utc": _iso_utc(ts_ms),
            "initial_capital_usd": round(init_eq, 2),
            "tier_thresholds_usd": {
                "small_upper": round(small_upper_usd, 2),
                "large_lower": round(large_lower_usd, 2),
            },
        },
        "summary": {
            "equity_usd": round(equity_usd, 2),
            "total_return_pct": round(total_ret_pct, 2),
            "current_drawdown_pct": round(dd_pct, 2),
            "max_drawdown_pct": round(max_dd_pct, 2),
            "btc_benchmark_return_pct": round(btc_ret_pct, 2),
            "alpha_vs_btc_pct": round(alpha_vs_btc_pct, 2),
            "sharpe_annualized": _annualized_sharpe_from_series(clean_series),
            "tier": tier,
            "tier_progress_pct": _tier_progress_pct(equity_usd, small_upper_usd, large_lower_usd),
            "drawdown_throttle_active": bool(drawdown_throttle_active),
            "trading_paused": bool(trading_paused),
            "stop_loss_coverage_pct": round(stop_cov_pct, 1),
            "open_positions_count": len(positions),
        },
        "execution_quality": {
            "maker_fill_ratio_pct": round(maker_ratio_pct, 1),
            "maker_filled_usd": round(maker_filled_usd, 2),
            "taker_filled_usd": round(taker_filled_usd, 2),
            "saved_crossed_notional_usd": round(saved_crossed_notional_usd, 2),
        },
        "allocation": {
            "gross_exposure_pct": round(gross_exp_pct, 1),
            "net_exposure_pct": round(net_exp_pct, 1),
            "free_margin_pct": round(free_margin_pct, 1),
            "engine_weights": {k: round(float(v), 4) for k, v in engine_weights.items()},
            "positions_summary": pos_summary,
        },
        "series": clean_series,
        "changelog": changelog or [],
    }
    assert_sanitized_payload(payload)
    return payload


class PublicMetricsRecorder:
    """Manages periodic append-only sanitized JSONL snapshots and latest JSON export."""

    def __init__(
        self,
        jsonl_path: Path,
        json_output_path: Path,
        *,
        interval_seconds: int = 3600,
        max_points: int = 2000,
    ) -> None:
        self.jsonl_path = jsonl_path
        self.json_output_path = json_output_path
        self.interval_seconds = max(60, int(interval_seconds))
        self.max_points = max(50, int(max_points))
        self._last_recorded_ms: int = 0
        self._btc_anchor_price: float = 0.0
        self._load_anchors()

    def _load_anchors(self) -> None:
        # The BTC baseline belongs to the whole run, not the display window.
        for row in self._iter_points():
            self._last_recorded_ms = int(row.get("ts", 0))
            if self._btc_anchor_price <= 0:
                self._btc_anchor_price = float(row.get("btc_price") or 0)

    def _iter_points(self) -> Iterator[dict[str, Any]]:
        if not self.jsonl_path.exists():
            return
        with self.jsonl_path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    point = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(point, dict):
                    yield point

    def load_series(self) -> list[dict[str, Any]]:
        return list(deque(self._iter_points(), maxlen=self.max_points))

    def should_record(self, now_ms: int) -> bool:
        if self._last_recorded_ms <= 0:
            return True
        return (now_ms - self._last_recorded_ms) >= (self.interval_seconds * 1000)

    def append_point(
        self,
        *,
        ts_ms: int,
        equity_usd: float,
        initial_capital_usd: float,
        peak_equity_usd: float,
        btc_price: float,
        tier: str,
        force: bool = False,
    ) -> bool:
        if not force and not self.should_record(ts_ms):
            return False

        if btc_price > 0.0 and self._btc_anchor_price <= 0.0:
            self._btc_anchor_price = btc_price

        init_eq = max(initial_capital_usd, 1e-6)
        ret_pct = ((equity_usd / init_eq) - 1.0) * 100.0
        dd_pct = ((peak_equity_usd - equity_usd) / peak_equity_usd * 100.0) if peak_equity_usd > 0 else 0.0
        btc_ret_pct = (
            ((btc_price / self._btc_anchor_price) - 1.0) * 100.0
            if (btc_price > 0.0 and self._btc_anchor_price > 0.0)
            else 0.0
        )

        point = {
            "ts": int(ts_ms),
            "equity_usd": round(equity_usd, 4),
            "return_pct": round(ret_pct, 2),
            "drawdown_pct": round(dd_pct, 2),
            "btc_price": round(btc_price, 2),
            "btc_return_pct": round(btc_ret_pct, 2),
            "tier": tier,
        }
        assert_sanitized_payload(point)
        self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        with self.jsonl_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(point) + "\n")
        self._last_recorded_ms = int(ts_ms)
        return True

    def write_latest_json(self, payload: dict[str, Any]) -> Path:
        assert_sanitized_payload(payload)
        self.json_output_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.json_output_path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        os.replace(tmp, self.json_output_path)
        return self.json_output_path
