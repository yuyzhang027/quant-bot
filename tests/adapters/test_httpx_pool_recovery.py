from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from quant_bot.adapters.binance import BinanceFuturesClient
from quant_bot.adapters.market_data import BinanceMarketData
from quant_bot.core.config import BotConfig, EnvSettings
from quant_bot.engine.watchdog import WatchdogDaemon


def test_binance_client_resets_httpx_pool_on_pool_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(BinanceFuturesClient, "sync_server_time", lambda self: 0)
    monkeypatch.setattr(time, "sleep", lambda _: None)

    cli = BinanceFuturesClient(api_key="k", api_secret="s", max_retries=2)
    first_client = cli._client
    calls = {"n": 0}

    def fake_request(self: httpx.Client, method: str, url: str, *args: Any, **kwargs: Any) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.PoolTimeout("pool exhausted")
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(httpx.Client, "request", fake_request)
    try:
        res = cli._signed_request("GET", "/fapi/v2/balance")
        assert res == {"ok": True}
        assert calls["n"] == 2
        assert cli._client is not first_client
    finally:
        cli.close()


def test_market_data_resets_httpx_pool_on_connect_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "sleep", lambda _: None)
    md = BinanceMarketData()
    first_client = md._client
    calls = {"n": 0}

    def fake_get(self: httpx.Client, path: str, *args: Any, **kwargs: Any) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("SSL: UNEXPECTED_EOF_WHILE_READING")
        return httpx.Response(
            200,
            json={"serverTime": 123456},
            request=httpx.Request("GET", "https://fapi.binance.com/fapi/v1/time"),
        )

    monkeypatch.setattr(httpx.Client, "get", fake_get)
    try:
        res = md._get("/fapi/v1/time", retries=2)
        assert res == {"serverTime": 123456}
        assert calls["n"] == 2
        assert md._client is not first_client
    finally:
        md.close()


def test_watchdog_alerts_on_repeated_upstream_timeouts(tmp_path: Path) -> None:
    class FailingGateway:
        venue_name = "binance"

        def fetch_specs(self, symbols: list[str]) -> dict[str, Any]:
            raise httpx.PoolTimeout("pool deadlocked")

        def get_balances(self) -> tuple[float, float]:
            raise httpx.PoolTimeout("pool deadlocked")

        def get_open_positions(self) -> dict[str, Any]:
            return {}

        def get_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
            return []

        def close(self) -> None:
            pass

    cfg = BotConfig(symbols=["ETHUSDT"])
    env = EnvSettings()
    wd = WatchdogDaemon(cfg, env, venue="binance", mode="live", root_dir=tmp_path, gateway=FailingGateway())
    # Seed stale trader heartbeat
    hb_path = tmp_path / "state" / "heartbeat_binance_live.json"
    hb_path.parent.mkdir(parents=True, exist_ok=True)
    hb_path.write_text(json.dumps({"timestamp_ms": int((time.time() - 600) * 1000)}), encoding="utf-8")

    alerts: list[str] = []
    wd._alert = lambda msg, throttle_key=None: alerts.append(msg)  # type: ignore[method-assign]

    r1 = wd.audit_once()
    r2 = wd.audit_once()
    r3 = wd.audit_once()

    assert r1["actions_taken"] == ["SKIPPED_UPSTREAM_TIMEOUT"]
    assert r2["actions_taken"] == ["SKIPPED_UPSTREAM_TIMEOUT"]
    assert "ALERT_UPSTREAM_TIMEOUT" in r3["actions_taken"]
    assert len(alerts) == 1
    assert "PoolTimeout" in alerts[0]
    assert "TRADER HEARTBEAT STALE" in alerts[0]
