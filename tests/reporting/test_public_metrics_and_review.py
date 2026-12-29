from __future__ import annotations

import json
from pathlib import Path

import pytest

from quant_bot.core.config import project_root
from quant_bot.reporting.public_metrics import (
    PublicMetricsRecorder,
    assert_sanitized_payload,
    build_public_metrics_payload,
)
from quant_bot.reporting.review import generate_review_report


def test_assert_sanitized_payload_blocks_forbidden_keys_ips_and_secrets() -> None:
    for bad in (
        {"api_key": "abc"},
        {"nested": {"order_id": "123"}},
        {"nested": {"liquidation_price": 50.0}},
        {"meta": {"note": "server at 203.0.113.42"}},
        {"meta": {"note": "gho_abcdefghijklmnop123456"}},
    ):
        with pytest.raises(ValueError):
            assert_sanitized_payload(bad)


def test_public_metrics_recorder_and_dashboard_sample_pass_sanitization(tmp_path: Path) -> None:
    jsonl = tmp_path / "state" / "public_metrics_paper.jsonl"
    out_json = tmp_path / "state" / "public_metrics_paper.json"
    rec = PublicMetricsRecorder(jsonl, out_json, interval_seconds=3600)

    t0 = 1_798_200_000_000
    assert rec.append_point(
        ts_ms=t0,
        equity_usd=100.0,
        initial_capital_usd=100.0,
        peak_equity_usd=100.0,
        btc_price=100000.0,
        tier="SMALL",
    )
    # Within 1h interval -> skipped unless forced
    assert not rec.append_point(
        ts_ms=t0 + 600_000,
        equity_usd=101.0,
        initial_capital_usd=100.0,
        peak_equity_usd=101.0,
        btc_price=101000.0,
        tier="SMALL",
    )
    # After 1h -> recorded
    assert rec.append_point(
        ts_ms=t0 + 3_600_000,
        equity_usd=105.0,
        initial_capital_usd=100.0,
        peak_equity_usd=105.0,
        btc_price=98000.0,
        tier="SMALL",
    )

    payload = build_public_metrics_payload(
        project_name="Quant Bot 100U Live",
        mode="paper",
        initial_capital_usd=100.0,
        equity_usd=105.0,
        available_usd=80.0,
        peak_equity_usd=105.0,
        tier="SMALL",
        drawdown_throttle_active=False,
        trading_paused=False,
        engine_weights={"tsmom": 0.6, "xsmom": 0.4, "carry": 0.0},
        positions={
            "ETHUSDT": {
                "symbol": "ETHUSDT",
                "side": "LONG",
                "qty": 0.02,
                "entry_price": 3000.0,
                "mark_price": 3100.0,
                "liquidation_price": 2100.0,
                "unrealized_pnl": 2.0,
            }
        },
        mark_prices={"ETHUSDT": 3100.0, "BTCUSDT": 98000.0},
        stop_symbols={"ETHUSDT"},
        maker_filled_usd=400.0,
        taker_filled_usd=100.0,
        saved_crossed_notional_usd=50.0,
        series=rec.load_series(),
        now_ms=t0 + 3_600_000,
    )
    rec.write_latest_json(payload)
    assert payload["summary"]["total_return_pct"] == 5.0
    assert payload["summary"]["btc_benchmark_return_pct"] == -2.0
    assert payload["summary"]["alpha_vs_btc_pct"] == 7.0
    assert payload["execution_quality"]["maker_fill_ratio_pct"] == 80.0
    pos_out = payload["allocation"]["positions_summary"][0]
    assert set(pos_out.keys()) == {"symbol", "side", "weight_pct", "unrealized_pnl_pct", "stop_protected"}

    # Bundled sample dashboard JSON must also pass strict sanitization check
    sample_path = project_root() / "dashboard" / "data" / "metrics.sample.json"
    sample_data = json.loads(sample_path.read_text(encoding="utf-8"))
    assert_sanitized_payload(sample_data)


def test_generate_review_report_computes_alpha_and_markdown(tmp_path: Path) -> None:
    jsonl = tmp_path / "public_metrics_paper.jsonl"
    hb = tmp_path / "heartbeat_paper.json"
    t0 = 1_798_200_000_000
    rows = [
        {"ts": t0, "equity_usd": 100.0, "btc_price": 100000.0, "tier": "SMALL"},
        {"ts": t0 + 86_400_000, "equity_usd": 106.0, "btc_price": 99000.0, "tier": "SMALL"},
        {"ts": t0 + 2 * 86_400_000, "equity_usd": 103.88, "btc_price": 95000.0, "tier": "SMALL"},
    ]
    jsonl.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    hb.write_text(
        json.dumps(
            {
                "capital_tier": "SMALL",
                "maker_filled_usd": 300.0,
                "taker_filled_usd": 100.0,
                "saved_crossed_notional_usd": 45.0,
                "open_positions_count": 2,
                "kill_switch_active": False,
            }
        ),
        encoding="utf-8",
    )

    rep = generate_review_report(jsonl, hb, days=7, now_ms=t0 + 2 * 86_400_000)
    assert rep.period_return_pct == 3.88
    assert rep.btc_period_return_pct == -5.0
    assert rep.alpha_vs_btc_pct == 8.88
    assert rep.period_max_drawdown_pct == 2.0
    assert rep.maker_fill_ratio_pct == 75.0
    md = rep.to_markdown()
    assert "# Quant Bot Review (7D)" in md
    assert "Alpha vs BTC: `+8.88%`" in md
