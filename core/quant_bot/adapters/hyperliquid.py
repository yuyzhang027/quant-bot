from __future__ import annotations

import math
import time
from typing import TYPE_CHECKING, Any

import httpx

from quant_bot.adapters.base import OrderStatusSnapshot, PostOnlyRejectedError
from quant_bot.adapters.market_data import TIMEFRAME_MS
from quant_bot.core.models import Side, SymbolSpec
from quant_bot.portfolio.risk_manager import floor_to_step

if TYPE_CHECKING:
    import pandas as pd

HL_MAINNET_URL = "https://api.hyperliquid.xyz"
HL_TESTNET_URL = "https://api.hyperliquid-testnet.xyz"


def to_hl_coin(symbol: str) -> str:
    """Converts unified symbol like 'SOLUSDT' or 'SOL-PERP' to Hyperliquid coin 'SOL'."""
    s = symbol.upper().strip()
    for suffix in ("USDT", "USDC", "-PERP", "_PERP"):
        if s.endswith(suffix) and len(s) > len(suffix):
            return s[: -len(suffix)]
    return s


def format_hl_price(price: float, sz_decimals: int) -> float:
    """
    Formats a perpetual order price according to Hyperliquid L1 matching engine rules:
      1. At most 5 significant figures (unless integer).
      2. At most `6 - sz_decimals` decimal places (`MAX_DECIMALS = 6` for perps).
    """
    if price <= 0.0:
        raise ValueError(f"Invalid Hyperliquid price: {price}")
    max_dec = max(0, 6 - int(sz_decimals))
    if price >= 100_000.0:
        return float(round(price))
    sig_5 = float(f"{price:.5g}")
    return round(sig_5, max_dec)


class HyperliquidGateway:
    """
    Web3 On-Chain Perpetual Futures Gateway for Hyperliquid L1 (Mainnet & Testnet).

    Uses `account_address` (master wallet holding USDC) + `agent_private_key`
    (non-withdrawable API/Agent wallet key).
    """

    venue_name = "hyperliquid"

    def __init__(
        self,
        account_address: str = "",
        agent_private_key: str = "",
        base_url: str = HL_TESTNET_URL,
        timeout: float = 15.0,
    ) -> None:
        self.account_address = account_address.strip()
        self.agent_private_key = agent_private_key.strip()
        self.base_url = base_url.rstrip("/")
        self._http = httpx.Client(base_url=self.base_url, timeout=timeout)
        self._sz_decimals: dict[str, int] = {}
        self._exchange: Any = None

        if self.agent_private_key:
            try:
                from eth_account import Account
                from hyperliquid.exchange import Exchange
            except ImportError as exc:
                raise RuntimeError(
                    "Hyperliquid trading requires `hyperliquid-python-sdk` and `eth-account`. "
                    "Install with: pip install -e '.[hyperliquid]'"
                ) from exc

            wallet = Account.from_key(self.agent_private_key)
            master = self.account_address or wallet.address
            self.account_address = master
            self._exchange = Exchange(
                wallet=wallet,
                base_url=self.base_url,
                account_address=master,
            )

    def close(self) -> None:
        self._http.close()

    def _info(self, payload: dict[str, Any]) -> Any:
        for attempt in range(3):
            try:
                resp = self._http.post("/info", json=payload)
                if resp.status_code in (408, 429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                resp.raise_for_status()
                return resp.json()
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(0.6 * (attempt + 1))
        raise RuntimeError("Unreachable")

    def fetch_specs(self, symbols: list[str]) -> dict[str, SymbolSpec]:
        meta, ctxs = self._info({"type": "metaAndAssetCtxs"})
        by_coin = {
            asset["name"]: (asset, ctx)
            for asset, ctx in zip(meta.get("universe", []), ctxs)
        }
        specs: dict[str, SymbolSpec] = {}
        for sym in symbols:
            coin = to_hl_coin(sym)
            pair = by_coin.get(coin)
            if pair is None:
                continue
            asset, ctx = pair
            sz_dec = int(asset["szDecimals"])
            self._sz_decimals[coin] = sz_dec
            step_size = 10.0 ** (-sz_dec)
            mark_px = float(ctx.get("markPx", 100.0) or 100.0)
            max_px_dec = max(0, 6 - sz_dec)
            mag_tick = 10.0 ** (math.floor(math.log10(max(mark_px, 1e-8))) - 4)
            tick_size = max(10.0 ** (-max_px_dec), mag_tick)
            specs[sym] = SymbolSpec(
                symbol=sym,
                tick_size=tick_size,
                step_size=step_size,
                min_qty=step_size,
                min_notional=10.0,
                price_precision=max_px_dec,
                qty_precision=sz_dec,
            )
        return specs

    def _get_sz_dec(self, symbol: str, spec: SymbolSpec | None = None) -> int:
        coin = to_hl_coin(symbol)
        if coin in self._sz_decimals:
            return self._sz_decimals[coin]
        return spec.qty_precision if spec is not None else 2

    def fetch_mark_prices(self, symbols: list[str]) -> dict[str, float]:
        meta, ctxs = self._info({"type": "metaAndAssetCtxs"})
        by_coin = {
            asset["name"]: float(ctx["markPx"])
            for asset, ctx in zip(meta.get("universe", []), ctxs)
            if ctx.get("markPx") is not None
        }
        return {
            sym: by_coin[to_hl_coin(sym)]
            for sym in symbols
            if to_hl_coin(sym) in by_coin
        }

    def fetch_top_of_book(self, symbol: str) -> tuple[float, float]:
        coin = to_hl_coin(symbol)
        book = self._info({"type": "l2Book", "coin": coin})
        levels = book.get("levels", [[], []])
        bids, asks = levels[0], levels[1]
        if not bids or not asks:
            raise RuntimeError(f"Empty Hyperliquid L2 orderbook for {coin}")
        return float(bids[0]["px"]), float(asks[0]["px"])

    def fetch_closed_klines(self, symbol: str, timeframe: str, limit: int = 260) -> pd.DataFrame:
        import pandas as pd

        if timeframe not in TIMEFRAME_MS:
            raise ValueError(f"Unsupported timeframe: {timeframe}")
        coin = to_hl_coin(symbol)
        now_ms = int(time.time() * 1000)
        step_ms = TIMEFRAME_MS[timeframe]
        start_ms = now_ms - (limit + 5) * step_ms
        rows = self._info(
            {
                "type": "candleSnapshot",
                "req": {
                    "coin": coin,
                    "interval": timeframe,
                    "startTime": start_ms,
                    "endTime": now_ms,
                },
            }
        )
        cols = ["open_time", "open", "high", "low", "close", "volume", "close_time"]
        if not rows:
            return pd.DataFrame(columns=cols)
        parsed = [
            (
                int(r["t"]),
                float(r["o"]),
                float(r["h"]),
                float(r["l"]),
                float(r["c"]),
                float(r["v"]),
                int(r["T"]),
            )
            for r in rows
            if int(r["T"]) < now_ms
        ]
        if not parsed:
            return pd.DataFrame(columns=cols)
        df = pd.DataFrame(parsed, columns=cols)
        df = df.drop_duplicates(subset=["open_time"]).sort_values("open_time").reset_index(drop=True)
        return df.iloc[-limit:].reset_index(drop=True) if len(df) > limit else df

    def fetch_recent_funding(self, symbol: str, limit: int = 30) -> pd.DataFrame:
        import pandas as pd

        coin = to_hl_coin(symbol)
        now_ms = int(time.time() * 1000)
        start_ms = now_ms - max(limit, 24) * 3600 * 1000 * 3
        rows = self._info({"type": "fundingHistory", "coin": coin, "startTime": start_ms})
        if not rows:
            return pd.DataFrame(columns=["funding_time", "funding_rate"])
        df = pd.DataFrame(
            [(int(r["time"]), float(r["fundingRate"]) * 8.0) for r in rows],
            columns=["funding_time", "funding_rate"],
        )
        df = df.drop_duplicates(subset=["funding_time"]).sort_values("funding_time")
        return df.tail(limit).reset_index(drop=True)

    def _require_auth(self) -> Any:
        if self._exchange is None or not self.account_address:
            raise ValueError(
                "Hyperliquid authenticated operations require HYPERLIQUID_ACCOUNT_ADDRESS "
                "and HYPERLIQUID_AGENT_PRIVATE_KEY."
            )
        return self._exchange

    def get_balances(self) -> tuple[float, float]:
        if not self.account_address:
            raise ValueError("HYPERLIQUID_ACCOUNT_ADDRESS is required.")
        state = self._info({"type": "clearinghouseState", "user": self.account_address})
        margin_summary = state.get("marginSummary", {})
        account_val = float(margin_summary.get("accountValue", 0.0) or 0.0)
        total_margin_used = float(margin_summary.get("totalMarginUsed", 0.0) or 0.0)
        withdrawable = float(
            state.get("withdrawable", max(0.0, account_val - total_margin_used)) or 0.0
        )
        return account_val, withdrawable

    def get_open_positions(self) -> dict[str, dict[str, Any]]:
        if not self.account_address:
            raise ValueError("HYPERLIQUID_ACCOUNT_ADDRESS is required.")
        state = self._info({"type": "clearinghouseState", "user": self.account_address})
        active: dict[str, dict[str, Any]] = {}
        for item in state.get("assetPositions", []):
            pos = item.get("position", {})
            szi = float(pos.get("szi", 0.0) or 0.0)
            if abs(szi) <= 0.0:
                continue
            coin = pos["coin"]
            sym = f"{coin}USDT"
            entry_px = float(pos.get("entryPx", 0.0) or 0.0)
            pos_val = float(pos.get("positionValue", abs(szi) * entry_px) or 0.0)
            mark_px = (pos_val / abs(szi)) if abs(szi) > 0 else entry_px
            lev_info = pos.get("leverage", {})
            active[sym] = {
                "symbol": sym,
                "side": "LONG" if szi > 0 else "SHORT",
                "qty": abs(szi),
                "entry_price": entry_px,
                "mark_price": mark_px,
                "unrealized_pnl": float(pos.get("unrealizedPnl", 0.0) or 0.0),
                "liquidation_price": float(pos.get("liquidationPx", 0.0) or 0.0),
                "leverage": float(lev_info.get("value", 1.0) or 1.0),
                "margin_type": str(lev_info.get("type", "isolated")).upper(),
            }
        return active

    def get_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        if not self.account_address:
            raise ValueError("HYPERLIQUID_ACCOUNT_ADDRESS is required.")
        rows = self._info({"type": "frontendOpenOrders", "user": self.account_address})
        wanted_coin = to_hl_coin(symbol) if symbol else None
        out = []
        for r in rows:
            coin = r.get("coin", "")
            if wanted_coin and coin != wanted_coin:
                continue
            is_trig = bool(r.get("isTrigger", False))
            out.append(
                {
                    "order_id": str(r.get("oid", "")),
                    "symbol": f"{coin}USDT",
                    "side": "BUY" if r.get("side") == "B" else "SELL",
                    "type": "STOP_MARKET" if is_trig else "LIMIT",
                    "stop_price": float(r.get("triggerPx", 0.0) or 0.0),
                    "is_stop": is_trig,
                }
            )
        return out

    def ensure_leverage(self, symbol: str, leverage: int, margin_type: str = "ISOLATED") -> None:
        ex = self._require_auth()
        coin = to_hl_coin(symbol)
        ex.update_leverage(int(leverage), coin, is_cross=(margin_type.upper() != "ISOLATED"))

    @staticmethod
    def _parse_hl_order_resp(resp: dict[str, Any]) -> tuple[str, str, float, float]:
        if resp.get("status") != "ok":
            raise RuntimeError(f"Hyperliquid order failed: {resp}")
        statuses = resp.get("response", {}).get("data", {}).get("statuses", [])
        if not statuses:
            raise RuntimeError(f"Empty Hyperliquid order status: {resp}")
        st = statuses[0]
        if "error" in st:
            err_msg = str(st["error"])
            if "Post only" in err_msg or "Alo" in err_msg or "cross" in err_msg.lower():
                raise PostOnlyRejectedError(err_msg)
            raise RuntimeError(f"Hyperliquid order error: {err_msg}")
        if "resting" in st:
            return str(st["resting"]["oid"]), "NEW", 0.0, 0.0
        if "filled" in st:
            f = st["filled"]
            return str(f.get("oid", "hl_filled")), "FILLED", float(f.get("totalSz", 0.0)), float(f.get("avgPx", 0.0))
        return "hl_unknown", "NEW", 0.0, 0.0

    def place_post_only_limit(
        self,
        symbol: str,
        order_side: str,
        qty: float,
        price: float,
        spec: SymbolSpec,
        reduce_only: bool = False,
    ) -> str:
        ex = self._require_auth()
        coin = to_hl_coin(symbol)
        sz_dec = self._get_sz_dec(symbol, spec)
        rounded_qty = floor_to_step(qty, spec.step_size)
        fmt_px = format_hl_price(price, sz_dec)
        resp = ex.order(
            coin,
            order_side.upper() == "BUY",
            rounded_qty,
            fmt_px,
            {"limit": {"tif": "Alo"}},
            reduce_only=reduce_only,
        )
        oid, status, filled, avg_px = self._parse_hl_order_resp(resp)
        self._recent_fills: dict[str, OrderStatusSnapshot] = getattr(self, "_recent_fills", {})
        if status == "FILLED":
            self._recent_fills[oid] = OrderStatusSnapshot(oid, "FILLED", filled, avg_px)
        return oid

    def get_order_status(self, symbol: str, order_id: str) -> OrderStatusSnapshot:
        _ = symbol
        recent = getattr(self, "_recent_fills", {}).get(order_id)
        if recent is not None:
            return recent
        info = self._info({"type": "orderStatus", "user": self.account_address, "oid": int(order_id)})
        order_wrap = info.get("order", {})
        st_raw = str(order_wrap.get("status", "open")).lower()
        ord_data = order_wrap.get("order", {})
        orig_sz = float(ord_data.get("origSz", ord_data.get("sz", 0.0)) or 0.0)
        rem_sz = float(ord_data.get("sz", 0.0) or 0.0)
        filled_qty = max(0.0, orig_sz - rem_sz)
        px = float(ord_data.get("limitPx", 0.0) or 0.0)

        if st_raw == "filled":
            status = "FILLED"
            filled_qty = orig_sz if filled_qty == 0.0 else filled_qty
        elif "canceled" in st_raw or "rejected" in st_raw:
            status = "CANCELED"
        elif filled_qty > 0.0:
            status = "PARTIALLY_FILLED"
        else:
            status = "NEW"
        return OrderStatusSnapshot(order_id, status, filled_qty, px)

    def cancel_order(self, symbol: str, order_id: str) -> None:
        ex = self._require_auth()
        ex.cancel(to_hl_coin(symbol), int(order_id))

    def cancel_all_orders(self, symbol: str) -> None:
        for o in self.get_open_orders(symbol):
            if o.get("order_id"):
                try:
                    self.cancel_order(symbol, str(o["order_id"]))
                except Exception:
                    pass

    def place_market_order(
        self,
        symbol: str,
        order_side: str,
        qty: float,
        spec: SymbolSpec,
        reduce_only: bool = False,
    ) -> OrderStatusSnapshot:
        ex = self._require_auth()
        coin = to_hl_coin(symbol)
        sz_dec = self._get_sz_dec(symbol, spec)
        rounded_qty = floor_to_step(qty, spec.step_size)
        is_buy = order_side.upper() == "BUY"
        bid, ask = self.fetch_top_of_book(symbol)
        slip_px = format_hl_price(ask * 1.005 if is_buy else bid * 0.995, sz_dec)
        resp = ex.order(
            coin,
            is_buy,
            rounded_qty,
            slip_px,
            {"limit": {"tif": "Ioc"}},
            reduce_only=reduce_only,
        )
        oid, status, filled, avg_px = self._parse_hl_order_resp(resp)
        return OrderStatusSnapshot(oid, status, filled, avg_px)

    def place_protective_stop(
        self,
        symbol: str,
        position_side: Side,
        qty: float,
        stop_price: float,
        spec: SymbolSpec,
    ) -> str:
        ex = self._require_auth()
        coin = to_hl_coin(symbol)
        sz_dec = self._get_sz_dec(symbol, spec)
        rounded_qty = floor_to_step(qty, spec.step_size)
        trig_px = format_hl_price(stop_price, sz_dec)
        is_buy_close = position_side == "SHORT"
        limit_px = format_hl_price(trig_px * 1.01 if is_buy_close else trig_px * 0.99, sz_dec)
        resp = ex.order(
            coin,
            is_buy_close,
            rounded_qty,
            limit_px,
            {"trigger": {"triggerPx": trig_px, "isMarket": True, "tpsl": "sl"}},
            reduce_only=True,
        )
        oid, _, _, _ = self._parse_hl_order_resp(resp)
        return oid
