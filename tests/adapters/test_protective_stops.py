from unittest.mock import Mock

import pytest

from quant_bot.adapters.binance import (
    BinanceAPIError,
    BinanceFuturesClient,
    BinanceGateway,
)
from quant_bot.core.config import BotConfig, EnvSettings
from quant_bot.core.models import SymbolSpec
from quant_bot.engine.watchdog import WatchdogDaemon


def orders(**fields):
    client = Mock()
    row = dict(
        symbol="ETHUSDT",
        side="SELL",
        orderType="STOP_MARKET",
        algoStatus="NEW",
        triggerPrice="90",
        closePosition=True,
        positionSide="BOTH",
    )
    client.get_open_orders.return_value = [{**row, **fields}]
    return BinanceGateway(Mock(), client).get_open_orders()


@pytest.mark.parametrize(
    "fields,protected",
    [
        ({}, True),
        (dict(orderType="TAKE_PROFIT_MARKET"), False),
        (dict(side="BUY"), False),
        (dict(positionSide="SHORT"), False),
        (dict(triggerPrice="101"), False),
        (dict(algoStatus="CANCELED"), False),
        (dict(closePosition="false", quantity="4", reduceOnly=False), False),
        (dict(closePosition=False, quantity="1", reduceOnly=True), False),
        (dict(closePosition=False, quantity="2", reduceOnly="true"), True),
    ],
)
def test_watchdog_requires_downside_coverage(tmp_path, fields, protected):
    gw = Mock()
    gw.get_balances.return_value = (100, 80)
    gw.fetch_specs.return_value = {
        "ETHUSDT": SymbolSpec("ETHUSDT", 0.01, 0.01, 0.01, 5)
    }
    gw.get_open_positions.return_value = {
        "ETHUSDT": dict(side="LONG", qty=2, mark_price=100)
    }
    gw.get_open_orders.return_value = orders(**fields)
    wd = WatchdogDaemon(
        BotConfig(symbols=["ETHUSDT"]),
        EnvSettings(),
        "binance",
        "testnet",
        tmp_path,
        gateway=gw,
    )
    report = wd.audit_once()
    assert report["repaired_naked_stops"] == ([] if protected else ["ETHUSDT"])
    assert gw.place_protective_stop.call_count == (0 if protected else 1)


def test_failed_algo_query_is_not_an_empty_order_book():
    client = Mock()
    client._signed_request.side_effect = [[], BinanceAPIError(-1007, "timeout", 503)]
    with pytest.raises(BinanceAPIError):
        BinanceFuturesClient.get_open_orders(client)


def test_short_needs_buy_trigger_above_mark():
    from quant_bot.adapters.base import protects_position

    position = dict(side="SHORT", qty=2, mark_price=100)
    assert protects_position(orders(side="BUY", triggerPrice="110")[0], position)
    assert not protects_position(orders(side="BUY", triggerPrice="90")[0], position)
    assert not orders(orderType="TAKE_PROFIT_MARKET")[0]["is_stop"]
