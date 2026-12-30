import json
import subprocess
from xml.etree import ElementTree

import pytest

from integrations.publisher.delayed import HOUR, collect
from integrations.publisher.pages import build_site, push_site

T = 1_800_000_000_000
TAG = "binance_live"


def snapshot(path, ts, *, side="LONG", hidden=False, halted=False):
    position = dict(
        symbol="ETHUSDT",
        side=side,
        weight_pct=14.3,
        entry_price=123,
        clientOrderId="sensitive",
        qty=12,
    )
    obj = dict(
        meta=dict(
            updated_at_ms=ts, mode="live", version="0.1.0", initial_capital_usd=100
        ),
        summary=dict(
            tier="SMALL",
            trading_paused=False,
            drawdown_throttle_active=False,
            open_positions_count=1,
        ),
        allocation=dict(
            positions_summary=[] if hidden else [position],
            engine_weights={"tsmom": 0.6, "xsmom": 0.4},
            gross_exposure_pct=14.3,
            net_exposure_pct=14.3,
            free_margin_pct=90,
        ),
        execution_quality=dict(maker_fill_ratio_pct=70),
        raw="sensitive",
    )
    (path / f"heartbeat_{TAG}.json").write_text(
        json.dumps(
            dict(
                mode="live", venue="binance", timestamp_ms=ts, kill_switch_active=halted
            )
        )
    )
    (path / f"public_metrics_{TAG}.json").write_text(json.dumps(obj))
    with (path / f"public_metrics_{TAG}.jsonl").open("a") as f:
        f.write(
            json.dumps(
                dict(
                    ts=ts,
                    btc_price=100 + (ts - T) / HOUR,
                    equity_usd=101,
                    drawdown_pct=0,
                    memo="sensitive",
                )
            )
            + "\n"
        )


def test_delay_whole_report_and_isolate_fields(tmp_path):
    cache = tmp_path / "private"
    snapshot(tmp_path, T)
    assert collect(tmp_path, cache, TAG, T + 100) is None
    assert collect(tmp_path, cache, TAG, T + HOUR + 99) is None
    snapshot(tmp_path, T + HOUR, side="SHORT")
    feed = collect(tmp_path, cache, TAG, T + HOUR + 100)
    assert feed["snapshot"]["ts"] == T
    assert len(feed["series"]) == len(feed["history"]) == 1
    for forbidden in (
        "SHORT",
        "sensitive",
        "qty",
        "entry_price",
        "clientOrderId",
        "received",
    ):
        assert forbidden not in json.dumps(feed)
    later = collect(tmp_path, cache, TAG, T + 2 * HOUR + 100)
    assert later["series"][-1]["btc"] == 1
    assert [x["positions"][0]["side"] for x in later["history"]] == ["LONG", "SHORT"]


@pytest.mark.parametrize("halted,hidden", [(True, False), (False, True)])
def test_no_false_flat(tmp_path, halted, hidden):
    snapshot(tmp_path, T, hidden=hidden, halted=halted)
    cache = tmp_path / "private"
    collect(tmp_path, cache, TAG, T)
    feed = collect(tmp_path, cache, TAG, T + HOUR)
    assert feed["snapshot"]["positions"] is None
    assert feed["snapshot"]["count"] == (None if halted else 1)


def test_reject_invalid_position_side(tmp_path):
    snapshot(tmp_path, T, side="<script>")
    with pytest.raises(ValueError, match="position"):
        collect(tmp_path, tmp_path / "private", TAG, T)


def test_reject_rewind_and_keep_mode_separate(tmp_path):
    snapshot(tmp_path, T)
    cache = tmp_path / "private"
    collect(tmp_path, cache, TAG, T)
    snapshot(tmp_path, T - HOUR)
    with pytest.raises(ValueError, match="reset"):
        collect(tmp_path, cache, TAG, T)
    snapshot(tmp_path, T + HOUR)
    src = tmp_path / f"public_metrics_{TAG}.json"
    src.write_text(src.read_text().replace('"live"', '"paper"'))
    with pytest.raises(ValueError, match="mismatch"):
        collect(tmp_path, cache, TAG, T + HOUR)


def test_full_period_drawdown_survives_downsampling(tmp_path):
    from integrations.publisher.delayed import performance

    path = tmp_path / "history"
    points = [
        dict(
            ts=T + i * HOUR,
            equity_usd=100,
            drawdown_pct=9 if i == 1 else 0,
            btc_price=100 + i,
        )
        for i in range(750)
    ]
    path.write_text("".join(json.dumps(p) + "\n" for p in points))
    start, max_dd, series = performance(path, T + 748 * HOUR, 100)
    assert start == T and max_dd == 9
    assert len(series) < 749
    assert series[-1]["ts"] == T + 748 * HOUR
    assert series[-1]["btc"] == 748


def test_demo_scorecard_is_labelled_and_matches_fixture():
    from integrations.publisher.delayed import ROOT
    from integrations.publisher.scorecard import scorecard

    data = json.loads((ROOT / "dashboard/data/metrics.sample.json").read_text())
    assert data["mode"] == "sample"
    assert data["snapshot"]["positions"] == data["history"][-1]["positions"]
    assert data["max_dd"] == max(p["dd"] for p in data["series"])
    assert "非实盘" in scorecard(data)
    assert (
        scorecard(data) == (ROOT / "dashboard/scorecard.sample.svg").read_text().strip()
    )


def test_publish_only_static_assets_and_retry(tmp_path):
    remote = tmp_path / "test.git"
    subprocess.run(["git", "init", "-q", "--bare", remote], check=True)
    cache = tmp_path / "private"
    snapshot(tmp_path, T)
    collect(tmp_path, cache, TAG, T)
    snapshot(tmp_path, T + HOUR, side="SHORT")

    for i, step in enumerate([1, 1, 2]):
        feed = collect(tmp_path, cache, TAG, T + step * HOUR)
        folder = tmp_path / str(i)
        build_site(folder, feed)
        ElementTree.parse(folder / "scorecard.svg")
        (folder / "private.txt").write_text("sensitive")
        push_site(folder, str(remote))

    def git(*args):
        return subprocess.check_output(["git", "-C", remote, *args], text=True).strip()

    assert git("rev-list", "--count", "gh-pages") == "2"
    assert set(git("ls-tree", "-r", "--name-only", "gh-pages").splitlines()) == {
        ".nojekyll",
        "index.html",
        "assets/app.js",
        "assets/styles.css",
        "scorecard.svg",
        "data/feed.json",
        "data/metrics.sample.json",
    }
    assert "SHORT" in git("show", "gh-pages:data/feed.json")


def test_hyperliquid_delayed_collection_and_venue_mismatch(tmp_path):
    hl_tag = "hyperliquid_live"
    obj = dict(
        meta=dict(
            updated_at_ms=T, mode="live", version="0.1.0", initial_capital_usd=100
        ),
        summary=dict(
            tier="SMALL",
            trading_paused=False,
            drawdown_throttle_active=False,
            open_positions_count=1,
        ),
        allocation=dict(
            positions_summary=[dict(symbol="ETHUSDC", side="LONG", weight_pct=22.5)],
            engine_weights={"tsmom": 0.6, "xsmom": 0.4},
            gross_exposure_pct=22.5,
            net_exposure_pct=22.5,
            free_margin_pct=85,
        ),
        execution_quality=dict(maker_fill_ratio_pct=82),
    )
    (tmp_path / f"public_metrics_{hl_tag}.json").write_text(json.dumps(obj))
    (tmp_path / f"public_metrics_{hl_tag}.jsonl").write_text(
        json.dumps(dict(ts=T, btc_price=100, equity_usd=102, drawdown_pct=0.5)) + "\n"
    )
    # Wrong venue in heartbeat must be rejected
    (tmp_path / f"heartbeat_{hl_tag}.json").write_text(
        json.dumps(
            dict(mode="live", venue="binance", timestamp_ms=T, kill_switch_active=False)
        )
    )
    cache = tmp_path / "private"
    with pytest.raises(ValueError, match="mismatch"):
        collect(tmp_path, cache, hl_tag, T)

    # Matching Hyperliquid heartbeat succeeds after 1h embargo
    (tmp_path / f"heartbeat_{hl_tag}.json").write_text(
        json.dumps(
            dict(
                mode="live",
                venue="hyperliquid",
                timestamp_ms=T,
                kill_switch_active=False,
            )
        )
    )
    assert collect(tmp_path, cache, hl_tag, T) is None
    feed = collect(tmp_path, cache, hl_tag, T + HOUR)
    assert feed is not None
    assert feed["mode"] == "live"
    assert feed["snapshot"]["positions"][0]["symbol"] == "ETHUSDC"
