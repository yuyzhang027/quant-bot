import json
from pathlib import Path

from quant_bot.reporting.public_metrics import PublicMetricsRecorder


def test_restart_keeps_original_btc_anchor_beyond_window(tmp_path: Path):
    path = tmp_path / "points.jsonl"
    path.write_text(
        "".join(
            json.dumps({"ts": i + 1, "btc_price": 100 + i}) + "\n" for i in range(51)
        )
    )
    rec = PublicMetricsRecorder(path, tmp_path / "latest.json", max_points=50)
    rec.append_point(
        ts_ms=9999999,
        equity_usd=99,
        initial_capital_usd=100,
        peak_equity_usd=101,
        btc_price=110,
        tier="SMALL",
        force=True,
    )
    assert len(rec.load_series()) == 50
    assert rec.load_series()[-1]["btc_return_pct"] == 10.0
