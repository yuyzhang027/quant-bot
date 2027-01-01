from __future__ import annotations

import json
import time
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from quant_bot.core.models import SymbolSpec

if TYPE_CHECKING:
    import pandas as pd

FAPI_PUBLIC_URL = "https://fapi.binance.com"

TIMEFRAME_MS: dict[str, int] = {
    "15m": 15 * 60 * 1000,
    "30m": 30 * 60 * 1000,
    "1h": 60 * 60 * 1000,
    "2h": 2 * 60 * 60 * 1000,
    "4h": 4 * 60 * 60 * 1000,
    "6h": 6 * 60 * 60 * 1000,
    "12h": 12 * 60 * 60 * 1000,
    "1d": 24 * 60 * 60 * 1000,
}


class BinanceMarketData:
    """Public Binance USDT-M Futures market data client with local CSV/JSON caching."""

    def __init__(self, base_url: str = FAPI_PUBLIC_URL, timeout: float = 15.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._client = self._build_client()

    def _build_client(self) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            timeout=self.timeout,
            limits=httpx.Limits(
                max_connections=20,
                max_keepalive_connections=5,
                keepalive_expiry=30.0,
            ),
        )

    def reset_client(self) -> None:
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

    def __enter__(self) -> "BinanceMarketData":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _get(self, path: str, params: dict[str, Any] | None = None, retries: int = 3) -> Any:
        last_err: Exception | None = None
        for attempt in range(retries):
            try:
                resp = self._client.get(path, params=params)
                if resp.status_code in (408, 429, 500, 502, 503, 504):
                    if attempt < retries - 1:
                        time.sleep(1.0 * (2**attempt))
                        continue
                resp.raise_for_status()
                return resp.json()
            except Exception as exc:
                last_err = exc
                if isinstance(exc, (httpx.TimeoutException, httpx.TransportError)):
                    self.reset_client()
                if attempt < retries - 1:
                    time.sleep(0.8 * (attempt + 1))
        raise RuntimeError(f"GET {path} failed after {retries} retries: {last_err}")

    def fetch_exchange_specs(self, symbols: list[str] | None = None) -> dict[str, SymbolSpec]:
        payload = self._get("/fapi/v1/exchangeInfo")
        wanted = set(symbols) if symbols else None
        specs: dict[str, SymbolSpec] = {}
        for item in payload.get("symbols", []):
            sym = item["symbol"]
            if wanted is not None and sym not in wanted:
                continue
            filters = {flt["filterType"]: flt for flt in item.get("filters", [])}
            price_filter = filters.get("PRICE_FILTER", {})
            lot_filter = filters.get("LOT_SIZE", {})
            notional_filter = filters.get("MIN_NOTIONAL", {})
            specs[sym] = SymbolSpec(
                symbol=sym,
                tick_size=float(price_filter.get("tickSize", "0.0001")),
                step_size=float(lot_filter.get("stepSize", "0.001")),
                min_qty=float(lot_filter.get("minQty", "0.001")),
                min_notional=float(notional_filter.get("notional", "5.0")),
                price_precision=int(item.get("pricePrecision", 4)),
                qty_precision=int(item.get("quantityPrecision", 3)),
            )
        return specs

    def fetch_mark_prices(self, symbols: list[str]) -> dict[str, float]:
        rows = self._get("/fapi/v1/premiumIndex")
        wanted = set(symbols)
        return {
            row["symbol"]: float(row["markPrice"])
            for row in rows
            if row["symbol"] in wanted
        }

    def fetch_book_ticker(self, symbol: str) -> tuple[float, float]:
        row = self._get("/fapi/v1/ticker/bookTicker", params={"symbol": symbol})
        return float(row["bidPrice"]), float(row["askPrice"])

    def fetch_recent_funding(self, symbol: str, limit: int = 30) -> pd.DataFrame:
        import pandas as pd

        rows = self._get(
            "/fapi/v1/fundingRate",
            params={"symbol": symbol, "limit": min(max(limit, 1), 1000)},
        )
        if not rows:
            return pd.DataFrame(columns=["funding_time", "funding_rate"])
        df = pd.DataFrame(
            [(int(r["fundingTime"]), float(r["fundingRate"])) for r in rows],
            columns=["funding_time", "funding_rate"],
        )
        return df.drop_duplicates(subset=["funding_time"]).sort_values("funding_time").reset_index(drop=True)

    def fetch_klines(
        self,
        symbol: str,
        timeframe: str,
        start_ms: int,
        end_ms: int | None = None,
    ) -> pd.DataFrame:
        if timeframe not in TIMEFRAME_MS:
            raise ValueError(f"Unsupported timeframe: {timeframe}")

        now_ms = int(time.time() * 1000)
        effective_end = min(end_ms, now_ms) if end_ms is not None else now_ms
        step_ms = TIMEFRAME_MS[timeframe]
        cursor = start_ms
        all_rows: list[list[Any]] = []

        while cursor < effective_end:
            batch = self._get(
                "/fapi/v1/klines",
                params={
                    "symbol": symbol,
                    "interval": timeframe,
                    "startTime": cursor,
                    "endTime": effective_end,
                    "limit": 1500,
                },
            )
            if not batch:
                break
            all_rows.extend(batch)
            last_open = int(batch[-1][0])
            next_cursor = last_open + step_ms
            if next_cursor <= cursor:
                break
            cursor = next_cursor
            if len(batch) < 1500:
                break
            time.sleep(0.12)

        return self._klines_to_df(all_rows, now_ms=now_ms)

    def fetch_latest_closed_klines(
        self,
        symbol: str,
        timeframe: str,
        limit: int = 300,
    ) -> pd.DataFrame:
        now_ms = int(time.time() * 1000)
        batch = self._get(
            "/fapi/v1/klines",
            params={
                "symbol": symbol,
                "interval": timeframe,
                "limit": min(max(limit + 2, 10), 1500),
            },
        )
        df = self._klines_to_df(batch, now_ms=now_ms)
        if len(df) > limit:
            df = df.iloc[-limit:].reset_index(drop=True)
        return df

    @staticmethod
    def _klines_to_df(rows: list[list[Any]], now_ms: int) -> pd.DataFrame:
        import pandas as pd

        cols = ["open_time", "open", "high", "low", "close", "volume", "close_time"]
        if not rows:
            return pd.DataFrame(columns=cols)
        parsed = [
            (
                int(r[0]),
                float(r[1]),
                float(r[2]),
                float(r[3]),
                float(r[4]),
                float(r[5]),
                int(r[6]),
            )
            for r in rows
            if int(r[6]) < now_ms
        ]
        if not parsed:
            return pd.DataFrame(columns=cols)
        df = pd.DataFrame(parsed, columns=cols)
        df = df.drop_duplicates(subset=["open_time"]).sort_values("open_time").reset_index(drop=True)
        return df

    def fetch_funding_rates(
        self,
        symbol: str,
        start_ms: int,
        end_ms: int | None = None,
    ) -> pd.DataFrame:
        import pandas as pd

        now_ms = int(time.time() * 1000)
        effective_end = min(end_ms, now_ms) if end_ms is not None else now_ms
        cursor = start_ms
        all_rows: list[dict[str, Any]] = []

        while cursor < effective_end:
            batch = self._get(
                "/fapi/v1/fundingRate",
                params={
                    "symbol": symbol,
                    "startTime": cursor,
                    "endTime": effective_end,
                    "limit": 1000,
                },
            )
            if not batch:
                break
            all_rows.extend(batch)
            last_time = int(batch[-1]["fundingTime"])
            next_cursor = last_time + 1
            if next_cursor <= cursor:
                break
            cursor = next_cursor
            if len(batch) < 1000:
                break
            time.sleep(0.12)

        if not all_rows:
            return pd.DataFrame(columns=["funding_time", "funding_rate"])
        df = pd.DataFrame(
            [(int(r["fundingTime"]), float(r["fundingRate"])) for r in all_rows],
            columns=["funding_time", "funding_rate"],
        )
        return df.drop_duplicates(subset=["funding_time"]).sort_values("funding_time").reset_index(drop=True)

    def download_dataset(
        self,
        symbols: list[str],
        timeframe: str,
        days: int,
        data_dir: Path,
    ) -> dict[str, dict[str, int]]:
        klines_dir = data_dir / "klines"
        funding_dir = data_dir / "funding"
        klines_dir.mkdir(parents=True, exist_ok=True)
        funding_dir.mkdir(parents=True, exist_ok=True)

        now_ms = int(time.time() * 1000)
        start_ms = now_ms - days * 24 * 60 * 60 * 1000

        specs = self.fetch_exchange_specs(symbols)
        specs_path = data_dir / "symbol_specs.json"
        with specs_path.open("w", encoding="utf-8") as f:
            json.dump({k: asdict(v) for k, v in specs.items()}, f, indent=2)

        summary: dict[str, dict[str, int]] = {}
        for sym in symbols:
            kline_df = self.fetch_klines(sym, timeframe, start_ms=start_ms, end_ms=now_ms)
            kline_df.to_csv(klines_dir / f"{sym}_{timeframe}.csv", index=False)

            funding_df = self.fetch_funding_rates(sym, start_ms=start_ms, end_ms=now_ms)
            funding_df.to_csv(funding_dir / f"{sym}_funding.csv", index=False)

            summary[sym] = {
                "candles": len(kline_df),
                "funding_events": len(funding_df),
            }
        return summary


def load_local_klines(symbol: str, timeframe: str, data_dir: Path) -> pd.DataFrame:
    import pandas as pd

    path = data_dir / "klines" / f"{symbol}_{timeframe}.csv"
    if not path.exists():
        raise FileNotFoundError(
            f"Missing local kline data: {path}. Run `quant-bot fetch-data` first."
        )
    df = pd.read_csv(path)
    return df.sort_values("open_time").reset_index(drop=True)


def load_local_funding(symbol: str, data_dir: Path) -> pd.DataFrame:
    import pandas as pd

    path = data_dir / "funding" / f"{symbol}_funding.csv"
    if not path.exists():
        return pd.DataFrame(columns=["funding_time", "funding_rate"])
    df = pd.read_csv(path)
    if df.empty:
        return pd.DataFrame(columns=["funding_time", "funding_rate"])
    return df.sort_values("funding_time").reset_index(drop=True)


def load_symbol_specs(data_dir: Path) -> dict[str, SymbolSpec]:
    path = data_dir / "symbol_specs.json"
    if not path.exists():
        raise FileNotFoundError(
            f"Missing local symbol specs: {path}. Run `quant-bot fetch-data` first."
        )
    with path.open("r", encoding="utf-8") as f:
        raw = json.load(f)
    return {sym: SymbolSpec(**vals) for sym, vals in raw.items()}
