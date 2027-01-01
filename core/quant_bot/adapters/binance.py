from __future__ import annotations

import hashlib
import hmac
import time
import uuid
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import httpx

from quant_bot.adapters.base import OrderStatusSnapshot, PostOnlyRejectedError
from quant_bot.adapters.market_data import BinanceMarketData
from quant_bot.core.models import Side, SymbolSpec
from quant_bot.portfolio.risk_manager import floor_to_step, round_price_to_tick

if TYPE_CHECKING:
    import pandas as pd


class BinanceAPIError(RuntimeError):
    def __init__(self, code: int | None, message: str, status_code: int) -> None:
        self.code = code
        self.status_code = status_code
        super().__init__(f"Binance API error (HTTP {status_code}, code={code}): {message}")

    @property
    def is_upstream_timeout(self) -> bool:
        return self.status_code in (408, 502, 503, 504) or self.code == -1007


class BinanceFuturesClient:
    """
    Authenticated Binance USDT-M Futures REST client for Testnet and Mainnet.

    Hardening features:
    - Automatic server-time sync and transparent re-sync retry on `-1021` timestamp drift.
    - Exponential backoff retries on transient HTTP 408 (-1007 on idempotent GET), 418/429/5xx.
    - Deterministic `newClientOrderId` on order creation with status reconciliation on
      ambiguous network timeouts to prevent duplicate orders.
    - Uses Binance `/fapi/v1/algoOrder` endpoints for conditional `STOP_MARKET` orders.
    """

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        base_url: str = "https://testnet.binancefuture.com",
        timeout: float = 15.0,
        max_retries: int = 3,
    ) -> None:
        if not api_key or not api_secret:
            raise ValueError("Binance API key and secret are required.")
        self.api_key = api_key
        self.api_secret = api_secret
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self._client = self._build_client()
        self._time_offset_ms = 0
        self.sync_server_time()

    def _build_client(self) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            timeout=self.timeout,
            headers={"X-MBX-APIKEY": self.api_key},
            limits=httpx.Limits(
                max_connections=20,
                max_keepalive_connections=5,
                keepalive_expiry=30.0,
            ),
        )

    def reset_client(self) -> None:
        """Close and recreate the underlying httpx.Client to clear leaked proxy pool slots."""
        old = self._client
        if isinstance(getattr(old, "_transport", None), httpx.MockTransport):
            return
        if type(old).__name__ != "Client":
            return
        new_client = self._build_client()
        self._client = new_client
        if new_client is not old:
            try:
                old.close()
            except Exception:
                pass

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "BinanceFuturesClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def sync_server_time(self) -> int:
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            try:
                resp = self._client.get("/fapi/v1/time")
                resp.raise_for_status()
                server_time = int(resp.json()["serverTime"])
                local_time = int(time.time() * 1000)
                self._time_offset_ms = server_time - local_time
                return self._time_offset_ms
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                self.reset_client()
                if attempt == self.max_retries - 1:
                    raise
                time.sleep(0.8 * (2**attempt))
        assert last_exc is not None
        raise last_exc

    def _signed_request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> Any:
        method_up = method.upper()
        last_exc: Exception | None = None

        for attempt in range(self.max_retries):
            payload: dict[str, Any] = dict(params or {})
            payload["timestamp"] = int(time.time() * 1000) + self._time_offset_ms
            payload["recvWindow"] = 5000
            query = urlencode(payload)
            sig = hmac.new(
                self.api_secret.encode("utf-8"),
                query.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            url = f"{path}?{query}&signature={sig}"

            try:
                resp = self._client.request(method_up, url)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                # Drop leaked proxy/TLS pool slots (e.g. httpcore TunnelHTTPConnection start_tls EOF)
                self.reset_client()
                if method_up != "GET" or attempt == self.max_retries - 1:
                    raise
                time.sleep(0.8 * (2**attempt))
                continue

            if resp.status_code < 400:
                return resp.json()

            code: int | None = None
            msg = resp.text
            try:
                body = resp.json()
                code = body.get("code")
                msg = body.get("msg", msg)
            except Exception:
                pass

            err = BinanceAPIError(code=code, message=msg, status_code=resp.status_code)
            last_exc = err

            # -1021: Timestamp drift -> resync and retry
            if code == -1021 and attempt < self.max_retries - 1:
                self.sync_server_time()
                time.sleep(0.3)
                continue

            # HTTP 408 / code -1007 (backend timeout): safe to retry on read-only GET requests
            if (
                method_up == "GET"
                and (resp.status_code == 408 or code == -1007)
                and attempt < self.max_retries - 1
            ):
                time.sleep(1.0 * (2**attempt))
                continue

            # Only replay reads. A failed response can follow a successful write.
            if (
                method_up == "GET"
                and resp.status_code in (418, 429, 500, 502, 503, 504)
                and attempt < self.max_retries - 1
            ):
                time.sleep(1.0 * (2**attempt))
                continue

            raise err

        assert last_exc is not None
        raise last_exc

    def get_account_info(self) -> dict[str, Any]:
        return self._signed_request("GET", "/fapi/v2/account")

    def get_usdt_wallet_light(self) -> tuple[float, float]:
        rows = self._signed_request("GET", "/fapi/v2/balance")
        for row in rows:
            if row.get("asset") == "USDT":
                return (
                    float(row.get("balance", 0.0) or 0.0),
                    float(row.get("availableBalance", 0.0) or 0.0),
                )
        return 0.0, 0.0

    def get_usdt_balances(self) -> tuple[float, float]:
        info = self.get_account_info()
        return float(info.get("totalMarginBalance", 0.0)), float(info.get("availableBalance", 0.0))

    def get_open_positions(self) -> dict[str, dict[str, Any]]:
        rows = self._signed_request("GET", "/fapi/v2/positionRisk")
        active: dict[str, dict[str, Any]] = {}
        for row in rows:
            amt = float(row.get("positionAmt", 0.0))
            if abs(amt) > 0.0:
                active[row["symbol"]] = {
                    "symbol": row["symbol"],
                    "side": "LONG" if amt > 0 else "SHORT",
                    "qty": abs(amt),
                    "entry_price": float(row.get("entryPrice", 0.0)),
                    "mark_price": float(row.get("markPrice", 0.0)),
                    "unrealized_pnl": float(row.get("unRealizedProfit", 0.0)),
                    "liquidation_price": float(row.get("liquidationPrice", 0.0)),
                    "leverage": float(row.get("leverage", 1.0)),
                    "margin_type": row.get("marginType", "isolated").upper(),
                }
        return active

    def ensure_margin_and_leverage(self, symbol: str, margin_type: str, leverage: int) -> None:
        try:
            self._signed_request(
                "POST",
                "/fapi/v1/marginType",
                {"symbol": symbol, "marginType": margin_type.upper()},
            )
        except BinanceAPIError as exc:
            if exc.code not in (-4046, -4047, -4048, -4067):
                raise
        self._signed_request(
            "POST",
            "/fapi/v1/leverage",
            {"symbol": symbol, "leverage": int(leverage)},
        )

    def get_order_by_client_id(self, symbol: str, client_order_id: str) -> dict[str, Any] | None:
        try:
            return self._signed_request(
                "GET",
                "/fapi/v1/order",
                {"symbol": symbol, "origClientOrderId": client_order_id},
            )
        except BinanceAPIError as exc:
            if exc.code == -2013:
                return None
            raise

    def _place_order_idempotent(self, symbol: str, params: dict[str, Any]) -> dict[str, Any]:
        client_id = params.get("newClientOrderId") or f"qb_{uuid.uuid4().hex[:20]}"
        order_params = dict(params)
        order_params["newClientOrderId"] = client_id
        try:
            return self._signed_request("POST", "/fapi/v1/order", order_params)
        except (httpx.TransportError, BinanceAPIError) as exc:
            if isinstance(exc, BinanceAPIError) and not (
                exc.is_upstream_timeout or exc.status_code >= 500 or exc.code == -1006
            ):
                raise
            # A newly accepted order can briefly be absent from the query endpoint.
            # Never use -2013 as permission to replay an ambiguous submission.
            for attempt in range(self.max_retries):
                if attempt:
                    time.sleep(0.5 * 2 ** (attempt - 1))
                existing = self.get_order_by_client_id(symbol, client_id)
                if existing is not None:
                    return existing
            raise BinanceAPIError(
                code=-1007,
                message=f"Order execution unconfirmed for {symbol} ({client_id}); reconcile before retrying",
                status_code=503,
            ) from exc

    def place_market_order(
        self,
        symbol: str,
        order_side: str,
        qty: float,
        spec: SymbolSpec,
        reduce_only: bool = False,
        client_order_id: str | None = None,
    ) -> dict[str, Any]:
        rounded_qty = floor_to_step(qty, spec.step_size)
        if rounded_qty <= 0.0:
            raise ValueError(f"Rounded quantity is zero for {symbol} (raw={qty})")
        params: dict[str, Any] = {
            "symbol": symbol,
            "side": order_side.upper(),
            "type": "MARKET",
            "quantity": f"{rounded_qty:.{spec.qty_precision}f}",
        }
        if reduce_only:
            params["reduceOnly"] = "true"
        if client_order_id:
            params["newClientOrderId"] = client_order_id
        return self._place_order_idempotent(symbol, params)

    def place_post_only_limit_order(
        self,
        symbol: str,
        order_side: str,
        qty: float,
        price: float,
        spec: SymbolSpec,
        reduce_only: bool = False,
    ) -> dict[str, Any]:
        rounded_qty = floor_to_step(qty, spec.step_size)
        rounded_px = round_price_to_tick(price, spec.tick_size)
        if rounded_qty <= 0.0:
            raise ValueError(f"Rounded quantity is zero for {symbol} (raw={qty})")
        params: dict[str, Any] = {
            "symbol": symbol,
            "side": order_side.upper(),
            "type": "LIMIT",
            "timeInForce": "GTX",
            "quantity": f"{rounded_qty:.{spec.qty_precision}f}",
            "price": f"{rounded_px:.{spec.price_precision}f}",
        }
        if reduce_only:
            params["reduceOnly"] = "true"
        return self._place_order_idempotent(symbol, params)

    def get_order(self, symbol: str, order_id: str | int) -> dict[str, Any]:
        return self._signed_request(
            "GET",
            "/fapi/v1/order",
            {"symbol": symbol, "orderId": int(order_id)},
        )

    def cancel_order(self, symbol: str, order_id: str | int) -> dict[str, Any]:
        return self._signed_request(
            "DELETE",
            "/fapi/v1/order",
            {"symbol": symbol, "orderId": int(order_id)},
        )

    def place_protective_stop_order(
        self,
        symbol: str,
        position_side: Side,
        stop_price: float,
        spec: SymbolSpec,
    ) -> dict[str, Any]:
        close_order_side = "SELL" if position_side == "LONG" else "BUY"
        rounded_stop = round_price_to_tick(stop_price, spec.tick_size)
        params = {
            "algoType": "CONDITIONAL",
            "symbol": symbol,
            "side": close_order_side,
            "type": "STOP_MARKET",
            "triggerPrice": f"{rounded_stop:.{spec.price_precision}f}",
            "closePosition": "true",
            "workingType": "MARK_PRICE",
            "clientAlgoId": f"qba_{uuid.uuid4().hex[:20]}",
        }
        return self._signed_request("POST", "/fapi/v1/algoOrder", params)

    def cancel_all_open_orders(self, symbol: str) -> Any:
        res_std = self._signed_request("DELETE", "/fapi/v1/allOpenOrders", {"symbol": symbol})
        try:
            self._signed_request("DELETE", "/fapi/v1/algoOpenOrders", {"symbol": symbol})
        except BinanceAPIError:
            pass
        return res_std

    def get_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        params = {"symbol": symbol} if symbol else {}
        std_orders = self._signed_request("GET", "/fapi/v1/openOrders", params)
        algo = self._signed_request("GET", "/fapi/v1/openAlgoOrders", params)
        if isinstance(algo, dict):
            algo = algo.get("orders")
        if not isinstance(std_orders, list) or not isinstance(algo, list):
            raise ValueError("Incomplete Binance order book")
        return [*std_orders, *algo]


class BinanceGateway:
    """Unified gateway adapter for Binance USDT-M Perpetual Futures (Testnet & Live)."""

    venue_name = "binance"

    def __init__(self, market: BinanceMarketData, client: BinanceFuturesClient) -> None:
        self.market = market
        self.client = client

    def fetch_specs(self, symbols: list[str]) -> dict[str, SymbolSpec]:
        return self.market.fetch_exchange_specs(symbols)

    def fetch_mark_prices(self, symbols: list[str]) -> dict[str, float]:
        return self.market.fetch_mark_prices(symbols)

    def fetch_top_of_book(self, symbol: str) -> tuple[float, float]:
        return self.market.fetch_book_ticker(symbol)

    def fetch_closed_klines(self, symbol: str, timeframe: str, limit: int = 260) -> pd.DataFrame:
        return self.market.fetch_latest_closed_klines(symbol, timeframe, limit=limit)

    def fetch_recent_funding(self, symbol: str, limit: int = 30) -> pd.DataFrame:
        return self.market.fetch_recent_funding(symbol, limit=limit)

    def get_balances(self) -> tuple[float, float]:
        wallet, avail = self.client.get_usdt_wallet_light()
        positions = self.client.get_open_positions()
        total_unrl = sum(float(p.get("unrealized_pnl", 0.0)) for p in positions.values())
        return wallet + total_unrl, avail

    def get_open_positions(self) -> dict[str, dict[str, Any]]:
        return self.client.get_open_positions()

    def get_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        rows = self.client.get_open_orders(symbol)
        normalized = []
        for r in rows:
            otype = str(r.get("orderType") or r.get("type") or "").upper()
            oid = str(r.get("algoId") or r.get("orderId") or "")
            trig_px = float(r.get("triggerPrice") or r.get("stopPrice") or 0.0)
            normalized.append(
                {
                    "order_id": oid,
                    "symbol": r.get("symbol", ""),
                    "side": r.get("side", ""),
                    "type": otype,
                    "stop_price": trig_px,
                    "is_stop": otype == "STOP_MARKET"
                    and (r.get("algoStatus") or r.get("status")) in ("NEW", "PARTIALLY_FILLED"),
                    "position_side": r.get("positionSide", "BOTH"),
                    "close_position": str(r.get("closePosition")).lower() == "true",
                    "reduce_only": str(r.get("reduceOnly")).lower() == "true",
                    "remaining_qty": float(r.get("quantity") or r.get("origQty") or 0)
                    - float(r.get("executedQty") or 0),
                }
            )
        return normalized

    def ensure_leverage(self, symbol: str, leverage: int, margin_type: str = "ISOLATED") -> None:
        self.client.ensure_margin_and_leverage(symbol, margin_type=margin_type, leverage=leverage)

    def place_post_only_limit(
        self,
        symbol: str,
        order_side: str,
        qty: float,
        price: float,
        spec: SymbolSpec,
        reduce_only: bool = False,
    ) -> str:
        try:
            res = self.client.place_post_only_limit_order(
                symbol=symbol,
                order_side=order_side,
                qty=qty,
                price=price,
                spec=spec,
                reduce_only=reduce_only,
            )
            return str(res["orderId"])
        except BinanceAPIError as exc:
            if exc.code == -5022:
                raise PostOnlyRejectedError(str(exc)) from exc
            raise

    def get_order_status(self, symbol: str, order_id: str) -> OrderStatusSnapshot:
        raw = self.client.get_order(symbol, order_id)
        return OrderStatusSnapshot(
            order_id=str(raw["orderId"]),
            status=str(raw.get("status", "NEW")).upper(),
            filled_qty=float(raw.get("executedQty", 0.0) or 0.0),
            avg_price=float(raw.get("avgPrice", 0.0) or raw.get("price", 0.0) or 0.0),
        )

    def cancel_order(self, symbol: str, order_id: str) -> None:
        try:
            self.client.cancel_order(symbol, order_id)
        except BinanceAPIError as exc:
            if exc.code != -2011:
                raise

    def cancel_all_orders(self, symbol: str) -> None:
        self.client.cancel_all_open_orders(symbol)

    def place_market_order(
        self,
        symbol: str,
        order_side: str,
        qty: float,
        spec: SymbolSpec,
        reduce_only: bool = False,
    ) -> OrderStatusSnapshot:
        raw = self.client.place_market_order(
            symbol=symbol,
            order_side=order_side,
            qty=qty,
            spec=spec,
            reduce_only=reduce_only,
        )
        oid = str(raw["orderId"])
        filled = float(raw.get("executedQty", 0.0) or 0.0)
        avg_px = float(raw.get("avgPrice", 0.0) or 0.0)
        status = str(raw.get("status", "FILLED")).upper()
        if filled <= 0.0:
            return self.get_order_status(symbol, oid)
        return OrderStatusSnapshot(
            order_id=oid,
            status=status,
            filled_qty=filled,
            avg_price=avg_px,
        )

    def place_protective_stop(
        self,
        symbol: str,
        position_side: Side,
        qty: float,
        stop_price: float,
        spec: SymbolSpec,
    ) -> str:
        _ = qty
        res = self.client.place_protective_stop_order(
            symbol=symbol,
            position_side=position_side,
            stop_price=stop_price,
            spec=spec,
        )
        return str(res.get("algoId") or res.get("orderId") or "")

    def close(self) -> None:
        self.market.close()
        self.client.close()
