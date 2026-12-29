from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

from quant_bot.adapters.base import OrderStatusSnapshot, PostOnlyRejectedError
from quant_bot.adapters.binance import BinanceAPIError, BinanceFuturesClient
from quant_bot.adapters.hyperliquid import format_hl_price, to_hl_coin
from quant_bot.adapters.paper import PaperBroker, PaperGateway
from quant_bot.cli import build_parser
from quant_bot.core.config import BotConfig, EnvSettings
from quant_bot.core.models import Side, SymbolSpec
from quant_bot.engine.smart_order import SmartOrderExecutor
from quant_bot.engine.watchdog import WatchdogDaemon


def test_binance_client_resyncs_on_1021_and_retries_408_on_get() -> None:
    calls = {"time": 0, "balance": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            calls["time"] += 1
            return httpx.Response(200, json={"serverTime": 1_700_000_000_000})
        if request.url.path == "/fapi/v2/balance":
            calls["balance"] += 1
            if calls["balance"] == 1:
                return httpx.Response(408, json={"code": -1007, "msg": "Timeout waiting for backend."})
            if calls["balance"] == 2:
                return httpx.Response(400, json={"code": -1021, "msg": "Timestamp outside recvWindow."})
            return httpx.Response(
                200,
                json=[{"asset": "USDT", "balance": "5001.25", "availableBalance": "3950.50"}],
            )
        return httpx.Response(404)

    mock_http = httpx.Client(
        base_url="https://testnet.binancefuture.com",
        transport=httpx.MockTransport(handler),
    )
    with patch("quant_bot.adapters.binance.httpx.Client", return_value=mock_http), patch(
        "quant_bot.adapters.binance.time.sleep"
    ):
        client = BinanceFuturesClient("k", "s", max_retries=4)
        wallet, avail = client.get_usdt_wallet_light()
        client.close()

    assert wallet == 5001.25
    assert avail == 3950.50
    assert calls["balance"] == 3
    assert calls["time"] == 2


def test_binance_client_reconciles_idempotent_order_and_ignores_4067() -> None:
    seen_client_ids: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": 1_700_000_000_000})
        if request.url.path == "/fapi/v1/marginType":
            return httpx.Response(400, json={"code": -4067, "msg": "Open orders exist."})
        if request.url.path == "/fapi/v1/leverage":
            return httpx.Response(200, json={"symbol": "SOLUSDT", "leverage": 3})
        if request.url.path == "/fapi/v1/order" and request.method == "POST":
            cid = request.url.params["newClientOrderId"]
            seen_client_ids.append(cid)
            raise httpx.ReadTimeout("simulated timeout")
        if request.url.path == "/fapi/v1/order" and request.method == "GET":
            cid = request.url.params["origClientOrderId"]
            assert cid == seen_client_ids[0]
            return httpx.Response(200, json={"orderId": 12345, "clientOrderId": cid, "status": "FILLED"})
        return httpx.Response(404)

    spec = SymbolSpec("SOLUSDT", 0.01, 0.01, 0.01, 5.0)
    mock_http = httpx.Client(
        base_url="https://testnet.binancefuture.com",
        transport=httpx.MockTransport(handler),
    )
    with patch("quant_bot.adapters.binance.httpx.Client", return_value=mock_http):
        client = BinanceFuturesClient("k", "s")
        client.ensure_margin_and_leverage("SOLUSDT", "ISOLATED", 3)
        res = client.place_market_order("SOLUSDT", "BUY", 1.5, spec)
        client.close()

    assert len(seen_client_ids) == 1
    assert res["orderId"] == 12345


def test_binance_client_algo_stop_order_endpoints() -> None:
    recorded_paths: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        recorded_paths.append((request.method, request.url.path))
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": 1_700_000_000_000})
        if request.url.path == "/fapi/v1/algoOrder" and request.method == "POST":
            assert request.url.params["algoType"] == "CONDITIONAL"
            assert request.url.params["type"] == "STOP_MARKET"
            return httpx.Response(200, json={"algoId": 987654, "algoStatus": "NEW"})
        if request.url.path == "/fapi/v1/openOrders":
            return httpx.Response(200, json=[])
        if request.url.path == "/fapi/v1/openAlgoOrders":
            return httpx.Response(
                200,
                json=[{"algoId": 987654, "symbol": "SOLUSDT", "side": "SELL", "orderType": "STOP_MARKET", "triggerPrice": "55.20"}],
            )
        if request.url.path in ("/fapi/v1/allOpenOrders", "/fapi/v1/algoOpenOrders"):
            return httpx.Response(200, json={"code": 200})
        return httpx.Response(404)

    spec = SymbolSpec("SOLUSDT", 0.01, 0.01, 0.01, 5.0, price_precision=2)
    mock_http = httpx.Client(
        base_url="https://testnet.binancefuture.com",
        transport=httpx.MockTransport(handler),
    )
    with patch("quant_bot.adapters.binance.httpx.Client", return_value=mock_http):
        client = BinanceFuturesClient("k", "s")
        placed = client.place_protective_stop_order("SOLUSDT", "LONG", 55.20, spec)
        assert placed["algoId"] == 987654
        open_all = client.get_open_orders("SOLUSDT")
        assert len(open_all) == 1 and open_all[0]["orderType"] == "STOP_MARKET"
        client.cancel_all_open_orders("SOLUSDT")
        client.close()

    assert ("DELETE", "/fapi/v1/algoOpenOrders") in recorded_paths


def test_hyperliquid_price_and_symbol_formatting() -> None:
    assert to_hl_coin("SOLUSDT") == "SOL"
    assert to_hl_coin("BTC-PERP") == "BTC"
    assert format_hl_price(49279.67, sz_decimals=5) == 49280.0
    assert format_hl_price(61.29876, sz_decimals=2) == 61.299
    assert format_hl_price(0.0499974, sz_decimals=0) == 0.049997


def test_paper_broker_open_persist_reload_and_close(tmp_path: Path) -> None:
    cfg = BotConfig(symbols=["SOLUSDT"])
    broker = PaperBroker(cfg, tmp_path / "paper_state.json", tmp_path / "trades.csv")
    spec = SymbolSpec("SOLUSDT", 0.01, 0.01, 0.01, 5.0)
    ok, reason, pos = broker.open_position(
        symbol="SOLUSDT",
        side="LONG",
        mark_price=100.0,
        stop_price=95.0,
        spec=spec,
        mark_prices={"SOLUSDT": 100.0},
    )
    assert ok and reason == "OPENED" and pos is not None

    reloaded = PaperBroker(cfg, tmp_path / "paper_state.json", tmp_path / "trades.csv")
    assert "SOLUSDT" in reloaded.positions
    trade = reloaded.close_position(symbol="SOLUSDT", mark_price=108.0, reason="TP")
    assert trade is not None and trade.net_pnl > 0.0


class _FakeGateway:
    venue_name = "fake"

    def __init__(
        self,
        reject_first_post_only: bool = False,
        fill_on_maker: bool = True,
        raise_408: bool = False,
    ) -> None:
        self.reject_first = reject_first_post_only
        self.fill_on_maker = fill_on_maker
        self.raise_408 = raise_408
        self.post_calls = 0
        self.market_calls = 0
        self.stops_placed: list[tuple[str, float]] = []
        self.positions: dict[str, dict[str, Any]] = {}
        self.open_orders: list[dict[str, Any]] = []

    def fetch_specs(self, symbols: list[str]) -> dict[str, SymbolSpec]:
        if self.raise_408:
            raise BinanceAPIError(-1007, "Timeout waiting for backend", 408)
        return {s: SymbolSpec(s, 0.01, 0.01, 0.01, 5.0) for s in symbols}

    def fetch_top_of_book(self, symbol: str) -> tuple[float, float]:
        _ = symbol
        return 100.00, 100.04

    def place_post_only_limit(
        self, symbol: str, order_side: str, qty: float, price: float, spec: SymbolSpec, reduce_only: bool = False
    ) -> str:
        _ = (symbol, order_side, spec, reduce_only)
        self.post_calls += 1
        if self.reject_first and self.post_calls == 1:
            raise PostOnlyRejectedError("crossed")
        self._last_qty = qty
        self._last_px = price
        return f"oid_{self.post_calls}"

    def get_order_status(self, symbol: str, order_id: str) -> OrderStatusSnapshot:
        _ = symbol
        if self.fill_on_maker:
            return OrderStatusSnapshot(order_id, "FILLED", self._last_qty, self._last_px)
        return OrderStatusSnapshot(order_id, "NEW", 0.0, self._last_px)

    def cancel_order(self, symbol: str, order_id: str) -> None:
        _ = (symbol, order_id)

    def cancel_all_orders(self, symbol: str) -> None:
        _ = symbol

    def place_market_order(
        self, symbol: str, order_side: str, qty: float, spec: SymbolSpec, reduce_only: bool = False
    ) -> OrderStatusSnapshot:
        _ = (symbol, order_side, spec, reduce_only)
        self.market_calls += 1
        return OrderStatusSnapshot("mkt_1", "FILLED", qty, 100.06)

    def get_balances(self) -> tuple[float, float]:
        return 100.0, 80.0

    def get_open_positions(self) -> dict[str, dict[str, Any]]:
        return self.positions

    def get_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        _ = symbol
        return self.open_orders

    def place_protective_stop(
        self, symbol: str, position_side: Side, qty: float, stop_price: float, spec: SymbolSpec
    ) -> str:
        _ = (position_side, qty, spec)
        self.stops_placed.append((symbol, stop_price))
        return "stop_1"

    def close(self) -> None:
        pass


def test_smart_order_executor_maker_chase_and_fallback() -> None:
    spec = SymbolSpec("SOLUSDT", 0.01, 0.01, 0.01, 5.0)
    gw_maker = _FakeGateway(reject_first_post_only=True, fill_on_maker=True)
    exec_fast = SmartOrderExecutor(max_chase_attempts=3, chase_wait_seconds=0.0)
    rep1 = exec_fast.execute(gw_maker, symbol="SOLUSDT", order_side="BUY", qty=0.50, spec=spec)
    assert rep1.maker_qty == 0.50 and rep1.taker_qty == 0.0 and gw_maker.post_calls == 2

    gw_fallback = _FakeGateway(fill_on_maker=False)
    rep2 = exec_fast.execute(gw_fallback, symbol="SOLUSDT", order_side="BUY", qty=0.50, spec=spec)
    assert rep2.maker_qty == 0.0 and rep2.taker_qty == 0.50 and gw_fallback.market_calls == 1


def test_watchdog_repairs_naked_stop_and_handles_upstream_408(tmp_path: Path) -> None:
    gw = _FakeGateway()
    gw.positions = {
        "SOLUSDT": {"symbol": "SOLUSDT", "side": "LONG", "qty": 1.0, "entry_price": 60.0, "mark_price": 60.0}
    }
    hb_dir = tmp_path / "state"
    hb_dir.mkdir(parents=True, exist_ok=True)
    (hb_dir / "heartbeat_binance_testnet.json").write_text(
        json.dumps({"timestamp_ms": int((time.time() - 600) * 1000), "peak_equity_usdt": 100.0}),
        encoding="utf-8",
    )

    cfg = BotConfig(symbols=["SOLUSDT"])
    env = EnvSettings(bot_venue="binance", bot_mode="testnet")
    wd = WatchdogDaemon(cfg, env, venue="binance", mode="testnet", root_dir=tmp_path, gateway=gw)  # type: ignore[arg-type]
    report = wd.audit_once()
    wd.close()

    assert report["heartbeat_stale"] is True
    assert "SOLUSDT" in report["repaired_naked_stops"]
    assert abs(gw.stops_placed[0][1] - 55.20) < 1e-6
    assert (hb_dir / "heartbeat_watchdog_binance_testnet.json").exists()

    # Upstream 408 timeout must NOT raise or trigger restart storms
    gw_timeout = _FakeGateway(raise_408=True)
    wd2 = WatchdogDaemon(cfg, env, venue="binance", mode="testnet", root_dir=tmp_path, gateway=gw_timeout)  # type: ignore[arg-type]
    res2 = wd2.audit_once()
    wd2.close()
    assert res2["upstream_timeout"] is True
    assert "SKIPPED_UPSTREAM_TIMEOUT" in res2["actions_taken"]


def test_watchdog_import_is_zero_pandas_zero_numpy() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from quant_bot.engine.watchdog import WatchdogDaemon; "
            "assert 'pandas' not in sys.modules, 'pandas leaked'; "
            "assert 'numpy' not in sys.modules, 'numpy leaked'; "
            "print('ZERO_PANDAS_OK')",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "ZERO_PANDAS_OK" in proc.stdout


def test_cli_build_parser_all_v01_commands() -> None:
    parser = build_parser()
    assert parser.parse_args(["backtest", "--taker", "--save-summary"]).taker is True
    assert parser.parse_args(["review", "--days", "30", "--format", "json"]).days == 30
    assert parser.parse_args(["export-metrics", "--push"]).push is True
    assert parser.parse_args(["run", "--once"]).once is True
    assert parser.parse_args(["watchdog", "--once"]).once is True


def test_paper_gateway_reloads_cross_process_state(tmp_path: Path) -> None:
    cfg = BotConfig(symbols=["SOLUSDT"])
    state_p = tmp_path / "paper_state.json"
    trades_p = tmp_path / "trades.csv"
    spec = SymbolSpec("SOLUSDT", 0.01, 0.01, 0.01, 5.0)

    # Separate instances simulate trader container and watchdog container sharing /app/state
    trader_broker = PaperBroker(cfg, state_p, trades_p)
    watchdog_broker = PaperBroker(cfg, state_p, trades_p)
    watchdog_gw = PaperGateway(market=None, broker=watchdog_broker)  # type: ignore[arg-type]

    assert watchdog_gw.get_open_positions() == {}

    ok, _, _ = trader_broker.open_position(
        symbol="SOLUSDT",
        side="LONG",
        mark_price=100.0,
        stop_price=95.0,
        spec=spec,
        mark_prices={"SOLUSDT": 100.0},
    )
    assert ok is True

    # Watchdog gateway must automatically reload disk state without restarting
    wd_positions = watchdog_gw.get_open_positions()
    assert "SOLUSDT" in wd_positions
    assert wd_positions["SOLUSDT"]["side"] == "LONG"
    wd_orders = watchdog_gw.get_open_orders("SOLUSDT")
    assert len(wd_orders) == 1 and wd_orders[0]["is_stop"] is True
    _, wd_cash = watchdog_gw.get_balances()
    assert wd_cash < 100.0
