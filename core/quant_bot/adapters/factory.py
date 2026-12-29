from __future__ import annotations

from pathlib import Path
from typing import Literal

from quant_bot.adapters.base import ExchangeGateway
from quant_bot.adapters.binance import BinanceFuturesClient, BinanceGateway
from quant_bot.adapters.hyperliquid import HyperliquidGateway
from quant_bot.adapters.market_data import BinanceMarketData
from quant_bot.adapters.paper import PaperBroker, PaperGateway
from quant_bot.core.config import BotConfig, EnvSettings

VenueType = Literal["binance", "hyperliquid"]
RunMode = Literal["paper", "testnet", "live"]


def build_gateway(
    config: BotConfig,
    env: EnvSettings,
    venue: VenueType,
    mode: RunMode,
    root_dir: Path,
    confirm_live: bool = False,
) -> ExchangeGateway:
    if mode == "live":
        if not confirm_live or not env.allow_live_trading:
            raise PermissionError(
                "Live trading is locked. Set ALLOW_LIVE_TRADING=true in .env "
                "AND pass --confirm-live explicitly."
            )

    if mode == "paper":
        market_url = env.market_data_base_url or env.live_base_url
        market = BinanceMarketData(base_url=market_url)
        broker = PaperBroker(
            config=config,
            state_path=root_dir / "state" / "paper_state.json",
            trades_csv_path=root_dir / "logs" / "paper_trades.csv",
        )
        return PaperGateway(market=market, broker=broker)

    if venue == "binance":
        if mode == "testnet":
            if not env.testnet_api_key or not env.testnet_api_secret:
                raise ValueError("BINANCE_TESTNET_API_KEY and BINANCE_TESTNET_API_SECRET required.")
            if "fapi.binance.com" in env.testnet_base_url and "demo" not in env.testnet_base_url:
                raise ValueError("Refusing to run testnet mode against mainnet fapi.binance.com.")
            m_url = env.market_data_base_url or env.testnet_base_url
            return BinanceGateway(
                market=BinanceMarketData(base_url=m_url),
                client=BinanceFuturesClient(
                    api_key=env.testnet_api_key,
                    api_secret=env.testnet_api_secret,
                    base_url=env.testnet_base_url,
                ),
            )
        if not env.live_api_key or not env.live_api_secret:
            raise ValueError("BINANCE_LIVE_API_KEY and BINANCE_LIVE_API_SECRET required.")
        m_url = env.market_data_base_url or env.live_base_url
        return BinanceGateway(
            market=BinanceMarketData(base_url=m_url),
            client=BinanceFuturesClient(
                api_key=env.live_api_key,
                api_secret=env.live_api_secret,
                base_url=env.live_base_url,
            ),
        )

    if venue == "hyperliquid":
        if not env.hyperliquid_account_address or not env.hyperliquid_agent_private_key:
            raise ValueError(
                "HYPERLIQUID_ACCOUNT_ADDRESS and HYPERLIQUID_AGENT_PRIVATE_KEY are required."
            )
        hl_url = env.hyperliquid_testnet_url if mode == "testnet" else env.hyperliquid_live_url
        return HyperliquidGateway(
            account_address=env.hyperliquid_account_address,
            agent_private_key=env.hyperliquid_agent_private_key,
            base_url=hl_url,
        )

    raise ValueError(f"Unsupported venue: {venue}")
