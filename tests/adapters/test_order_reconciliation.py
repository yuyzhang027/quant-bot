from unittest.mock import patch

import httpx
import pytest

from quant_bot.adapters.binance import BinanceAPIError, BinanceFuturesClient
from quant_bot.core.models import SymbolSpec


@pytest.mark.parametrize("failure", [503, 408, 502, "timeout"])
@pytest.mark.parametrize("visible", [True, False])
def test_unknown_execution_looks_up_original_id_without_resubmission(failure, visible):
    methods = []

    def handler(request):
        if request.url.path.endswith("/time"):
            return httpx.Response(200, json={"serverTime": 1700000000000})
        methods.append(request.method)
        if request.method == "POST":
            assert request.url.params["newClientOrderId"] == "test-intent"
            if failure == "timeout":
                raise httpx.ReadTimeout("unknown")
            return httpx.Response(failure, json={"code": -1007, "msg": "Unknown error"})
        assert request.url.params["origClientOrderId"] == "test-intent"
        if not visible or methods.count("GET") == 1:
            return httpx.Response(
                400, json={"code": -2013, "msg": "Order does not exist"}
            )
        return httpx.Response(200, json={"orderId": 123, "status": "FILLED"})

    http = httpx.Client(
        base_url="https://mock.invalid", transport=httpx.MockTransport(handler)
    )
    with (
        patch("quant_bot.adapters.binance.httpx.Client", return_value=http),
        patch("quant_bot.adapters.binance.time.sleep"),
        BinanceFuturesClient("dummy", "dummy") as client,
    ):
        spec = SymbolSpec("SOLUSDT", 0.01, 0.01, 0.01, 5.0)

        def place():
            return client.place_market_order(
                "SOLUSDT", "BUY", 1.0, spec, client_order_id="test-intent"
            )

        if visible:
            assert place()["orderId"] == 123
        else:
            with pytest.raises(BinanceAPIError, match="unconfirmed"):
                place()
    assert methods[0] == "POST" and methods.count("POST") == 1
    assert methods.count("GET") >= 2
