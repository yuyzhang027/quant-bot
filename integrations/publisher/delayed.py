"""Read-only companion for existing runners. No exchange or dotenv imports."""

from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path

from quant_bot.reporting.public_metrics import assert_sanitized_payload

HOUR = 3_600_000
ROOT = Path(__file__).resolve().parents[2]
TAGS = (
    "binance_live",
    "binance_testnet",
    "hyperliquid_live",
    "hyperliquid_testnet",
    "paper",
)


def number(value):
    if type(value) not in (float, int) or not math.isfinite(value):
        raise ValueError("Expected a finite number")
    return value


def observation(data, heartbeat, tag, now):
    meta, summary, alloc = data["meta"], data["summary"], data["allocation"]
    venue, _, mode = tag.partition("_")
    if not mode:
        venue, mode = "", tag
    ts = number(meta["updated_at_ms"])
    if (
        meta["mode"] != mode
        or heartbeat["mode"] != mode
        or (mode != "paper" and heartbeat["venue"] != venue)
        or abs(number(heartbeat["timestamp_ms"]) - ts) > 300_000
        or not 0 < ts <= now
    ):
        raise ValueError("Snapshot and heartbeat mismatch")
    if not re.fullmatch(r"\d{1,3}\.\d{1,3}\.\d{1,3}", meta["version"]):
        raise ValueError("Unexpected version")
    if summary["tier"] not in ("SMALL", "MEDIUM", "LARGE"):
        raise ValueError("Unknown tier")
    halted = heartbeat["kill_switch_active"]
    if type(halted) is not bool:
        raise ValueError("Missing circuit breaker state")
    count = number(summary["open_positions_count"])
    positions = []
    for row in alloc["positions_summary"]:
        symbol, side = row["symbol"], row["side"]
        if not re.fullmatch(r"[A-Z0-9]{1,16}USD[TC]", symbol) or side not in (
            "LONG",
            "SHORT",
        ):
            raise ValueError("Unexpected position")
        positions.append(
            {
                "symbol": symbol,
                "side": side,
                "weight": round(number(row["weight_pct"]), 2),
            }
        )
    if len({p["symbol"] for p in positions}) != len(positions) or (
        positions and len(positions) != count
    ):
        raise ValueError("Inconsistent positions")
    return {
        "ts": ts,
        "version": meta["version"],
        "initial": number(meta["initial_capital_usd"]),
        "tier": summary["tier"],
        "status": "halted"
        if halted
        else "paused"
        if summary["trading_paused"]
        else "throttled"
        if summary["drawdown_throttle_active"]
        else "observed",
        "count": None if halted else count,
        "positions": None if halted or (count and not positions) else positions,
        "gross": None if halted else number(alloc["gross_exposure_pct"]),
        "net": None if halted else number(alloc["net_exposure_pct"]),
        "free": number(alloc["free_margin_pct"]),
        "maker": number(data["execution_quality"]["maker_fill_ratio_pct"]),
        "weights": [
            number(alloc["engine_weights"].get(k, 0))
            for k in ("tsmom", "xsmom", "carry")
        ],
    }


def performance(path, cutoff, initial):
    # Recompute the benchmark from the original mark, even on older runners.
    series = []
    anchor = None
    max_dd = 0
    with path.open() as f:
        for line in f:
            if not line.strip():
                continue
            row = json.loads(line)
            ts = number(row["ts"])
            if ts > cutoff:
                continue
            if series and ts <= series[-1]["ts"]:
                raise ValueError("Non-monotone performance history")
            price = number(row["btc_price"])
            equity = number(row["equity_usd"])
            if not series and price > 0:
                anchor = price
            dd = number(row["drawdown_pct"])
            max_dd = max(max_dd, dd)
            series.append(
                {
                    "ts": ts,
                    "equity": equity,
                    "dd": dd,
                    "ret": round(100 * (equity / initial - 1), 2),
                    "btc": round(100 * (price / anchor - 1), 2)
                    if anchor and price > 0
                    else None,
                }
            )
    if not series:
        raise ValueError("No eligible performance point")
    # Keep daily closes for older points and full hourly detail for 30 days.
    older = {p["ts"] // (24 * HOUR): p for p in series if p["ts"] < cutoff - 720 * HOUR}
    recent = [p for p in series if p["ts"] >= cutoff - 720 * HOUR]
    return series[0]["ts"], max_dd, [*older.values(), *recent]


def collect(state: Path, cache: Path, tag: str, now: int) -> dict | None:
    """Capture at most once per source hour. Hold for one hour after local receipt."""
    if tag not in TAGS:
        raise ValueError("Unknown source")
    source = state / f"public_metrics_{tag}.json"
    heartbeat = json.loads((state / f"heartbeat_{tag}.json").read_text())
    point = observation(json.loads(source.read_text()), heartbeat, tag, now)
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = cache / f"{tag}.json"
    rows = json.loads(path.read_text()) if path.exists() else []
    for row in rows:
        if row.keys() != point.keys() | {"received"} or any(
            pos.keys() != {"symbol", "side", "weight"} for pos in row["positions"] or []
        ):
            raise ValueError("Invalid cache schema")
    if rows and (
        point["ts"] < rows[-1]["ts"] or point["initial"] != rows[-1]["initial"]
    ):
        raise ValueError(
            "Source reset or initial equity changed; use a separate archive"
        )
    if not rows or point["ts"] // HOUR > rows[-1]["ts"] // HOUR:
        rows = [*rows[-721:], dict(point, received=now)]
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows, allow_nan=False))
        os.replace(tmp, path)
    ready = [r for r in rows if max(r["received"], r["ts"]) <= now - HOUR]
    if not ready:
        return None
    latest = dict(ready[-1])
    del latest["received"]
    start, max_dd, series = performance(
        source.with_suffix(".jsonl"), latest["ts"], latest["initial"]
    )
    history = [{"ts": r["ts"], "positions": r["positions"]} for r in ready]
    payload = {
        "mode": tag.split("_")[-1],
        "start": start,
        "max_dd": max_dd,
        "snapshot": latest,
        "history": history,
        "series": series,
    }
    assert_sanitized_payload(payload)
    return payload
