import json
from unittest.mock import Mock

from quant_bot.adapters.base import OrderStatusSnapshot
from quant_bot.core.config import BotConfig, EnvSettings
from quant_bot.core.models import SymbolSpec
from quant_bot.engine.runner import PortfolioRunner
from quant_bot.engine.watchdog import WatchdogDaemon


def gateway():
    gw = Mock()
    gw.get_balances.return_value = (10, 8)
    gw.get_open_positions.return_value = {
        "ETHUSDT": dict(side="LONG", qty=2, mark_price=100)
    }
    gw.fetch_mark_prices.return_value = {"ETHUSDT": 100, "BTCUSDT": 100}
    gw.fetch_specs.return_value = {
        "ETHUSDT": SymbolSpec("ETHUSDT", 0.01, 0.01, 0.01, 5)
    }
    gw.get_open_orders.return_value = []
    gw.place_market_order.return_value = OrderStatusSnapshot("1", "NEW", 0, 0)
    return gw


def runner(tmp_path, gw):
    return PortfolioRunner(
        BotConfig(symbols=["ETHUSDT"]),
        EnvSettings(),
        "binance",
        "paper",
        tmp_path,
        gateway=gw,
    )


def test_halt_reconciles_remaining_position_after_restart(tmp_path):
    gw = gateway()
    bot = runner(tmp_path, gw)
    assert bot.step_once()["halted"]
    assert json.loads(bot.heartbeat_path.read_text())["open_positions_count"] == 1
    assert (
        json.loads(bot.metrics_json_path.read_text())["summary"]["open_positions_count"]
        == 1
    )
    gw.cancel_all_orders.assert_not_called()
    gw.get_balances.return_value = (100, 100)
    bot = runner(tmp_path, gw)
    gw.get_order_status.return_value = OrderStatusSnapshot(
        "1", "PARTIALLY_FILLED", 1, 100
    )
    gw.get_open_positions.return_value["ETHUSDT"]["qty"] = 1
    assert bot.step_once()["halted"]
    gw.place_market_order.assert_called_once()
    gw.get_order_status.return_value = OrderStatusSnapshot("1", "EXPIRED", 1, 100)
    gw.get_open_positions.side_effect = [gw.get_open_positions.return_value, {}]
    bot.step_once()
    assert gw.place_market_order.call_count == 2
    assert gw.place_market_order.call_args.args[:3] == ("ETHUSDT", "SELL", 1)
    assert gw.place_market_order.call_args.kwargs["reduce_only"]
    assert json.loads(bot.heartbeat_path.read_text())["open_positions_count"] == 0
    assert not bot._last_positions_cache


def test_halt_survives_failure_before_first_order(tmp_path):
    gw = gateway()
    gw.place_market_order.side_effect = RuntimeError("unavailable")
    bot = runner(tmp_path, gw)
    bot.step_once()
    assert json.loads(bot.state_path.read_text())["kill_switch_active"]
    gw.place_market_order.side_effect = None
    gw.get_balances.return_value = (100, 100)
    assert runner(tmp_path, gw).step_once()["halted"]
    assert gw.place_market_order.call_count == 2


def test_watchdog_backstop_checks_actual_result(tmp_path):
    gw = gateway()
    wd = WatchdogDaemon(
        BotConfig(symbols=["ETHUSDT"]),
        EnvSettings(),
        "binance",
        "paper",
        tmp_path,
        gateway=gw,
    )
    wd.heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
    wd.heartbeat_path.write_text(json.dumps({"peak_equity_usdt": 100}))
    result = wd.audit_once()
    assert "EMERGENCY_FLATTEN_PENDING" in result["actions_taken"]
    assert result["open_positions_count"] == 1
    gw.get_order_status.return_value = OrderStatusSnapshot("1", "NEW", 0, 0)
    wd.audit_once()
    gw.place_market_order.assert_called_once()
