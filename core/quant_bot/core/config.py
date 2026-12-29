from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field


class CtaTsmomConfigModel(BaseModel):
    enabled: bool = True
    horizons: tuple[int, ...] = (42, 84, 180, 360)
    vol_lookback_bars: int = Field(default=60, ge=20, le=240)
    min_ann_vol: float = Field(default=0.25, gt=0.05, le=2.0)
    target_annual_vol: float = Field(default=0.24, gt=0.05, le=1.0)
    max_weight_per_symbol: float = Field(default=0.60, gt=0.1, le=2.0)
    max_gross_leverage: float = Field(default=2.0, gt=0.2, le=5.0)
    rebalance_bars: int = Field(default=6, ge=1, le=60)
    rebalance_deadband: float = Field(default=0.25, ge=0.0, le=0.8)
    emergency_stop_atr: float = Field(default=4.5, gt=1.0, le=12.0)


class MomentumConfigModel(BaseModel):
    enabled: bool = True
    lookback_windows: tuple[int, ...] = (42, 84, 126)
    vol_lookback_bars: int = Field(default=42, ge=10, le=200)
    rebalance_bars: int = Field(default=30, ge=6, le=180)
    leg_notional_ratio: float = Field(default=0.50, gt=0.1, le=2.0)
    leg_leverage: float = Field(default=2.0, ge=1.0, le=5.0)
    leg_stop_loss_pct: float = Field(default=0.15, gt=0.02, le=0.40)


class CapitalTierConfigModel(BaseModel):
    small_upper_usd: float = Field(default=500.0, gt=10.0)
    large_lower_usd: float = Field(default=3000.0, gt=100.0)
    btc_unlock_equity_usd: float = Field(default=450.0, gt=50.0)
    tier_override: Literal["AUTO", "SMALL", "MEDIUM", "LARGE"] = "AUTO"
    enable_smooth_transition: bool = True
    enable_drawdown_throttle: bool = True


class PortfolioAllocationConfig(BaseModel):
    enable_multi_strategy: bool = True
    vol_lookback_days: int = Field(default=30, ge=7, le=180)
    min_sleeve_weight: float = Field(default=0.15, ge=0.0, le=0.5)
    max_sleeve_weight: float = Field(default=0.65, ge=0.2, le=1.0)
    min_rebalance_notional_usd: float = Field(default=10.0, ge=5.0, le=500.0)


class RiskConfig(BaseModel):
    initial_equity: float = Field(default=100.0, gt=0.0)
    risk_per_trade_pct: float = Field(default=0.02, gt=0.001, le=0.20)
    max_leverage_per_position: float = Field(default=3.0, ge=1.0, le=10.0)
    max_total_leverage: float = Field(default=4.0, ge=1.0, le=15.0)
    max_concurrent_positions: int = Field(default=6, ge=1, le=20)
    max_margin_utilization: float = Field(default=0.85, gt=0.1, le=0.95)
    max_daily_loss_pct: float = Field(default=0.08, gt=0.01, le=0.50)
    max_drawdown_pct: float = Field(default=0.35, gt=0.05, le=0.90)
    min_equity_floor: float = Field(default=20.0, ge=0.0)


class ExecutionConfig(BaseModel):
    taker_fee_rate: float = Field(default=0.0005, ge=0.0, le=0.01)
    maker_fee_rate: float = Field(default=0.0002, ge=0.0, le=0.01)
    slippage_rate: float = Field(default=0.0005, ge=0.0, le=0.02)
    maintenance_margin_rate: float = Field(default=0.005, ge=0.001, le=0.1)
    default_leverage_setting: int = Field(default=3, ge=1, le=10)
    margin_type: Literal["ISOLATED", "CROSSED"] = "ISOLATED"
    poll_interval_seconds: int = Field(default=30, ge=5, le=300)
    use_maker_chase: bool = True
    maker_chase_attempts: int = Field(default=3, ge=0, le=10)
    maker_chase_wait_seconds: float = Field(default=1.5, ge=0.0, le=15.0)


class WatchdogConfig(BaseModel):
    max_heartbeat_age_seconds: int = Field(default=180, ge=30, le=3600)
    emergency_stop_loss_pct: float = Field(default=0.08, gt=0.01, le=0.25)
    poll_interval_seconds: int = Field(default=60, ge=10, le=600)
    auto_restart_systemd_unit: str = ""


class ReportingConfig(BaseModel):
    snapshot_interval_seconds: int = Field(default=3600, ge=60, le=86400)
    project_name: str = "Quant Bot 100U Live"
    expose_position_symbols: bool = True
    max_series_points: int = Field(default=2000, ge=100, le=50000)


class BotConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    exchange: str = "binance_usdm"
    symbols: list[str] = Field(min_length=1)
    timeframe: Literal["15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d"] = "4h"
    tsmom: CtaTsmomConfigModel = Field(default_factory=CtaTsmomConfigModel)
    momentum: MomentumConfigModel = Field(default_factory=MomentumConfigModel)
    capital_tiers: CapitalTierConfigModel = Field(default_factory=CapitalTierConfigModel)
    portfolio: PortfolioAllocationConfig = Field(default_factory=PortfolioAllocationConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    watchdog: WatchdogConfig = Field(default_factory=WatchdogConfig)
    reporting: ReportingConfig = Field(default_factory=ReportingConfig)


class EnvSettings(BaseModel):
    bot_venue: Literal["binance", "hyperliquid"] = "binance"
    bot_mode: Literal["paper", "testnet", "live"] = "paper"
    market_data_base_url: str = ""
    testnet_api_key: str = ""
    testnet_api_secret: str = ""
    testnet_base_url: str = "https://testnet.binancefuture.com"
    live_api_key: str = ""
    live_api_secret: str = ""
    live_base_url: str = "https://fapi.binance.com"
    hyperliquid_account_address: str = ""
    hyperliquid_agent_private_key: str = ""
    hyperliquid_testnet_url: str = "https://api.hyperliquid-testnet.xyz"
    hyperliquid_live_url: str = "https://api.hyperliquid.xyz"
    allow_live_trading: bool = False
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_enable_commands: bool = True
    public_metrics_output_path: str = ""
    public_metrics_repo_dir: str = ""
    public_metrics_git_branch: str = "main"


def project_root() -> Path:
    env_root = os.getenv("QUANT_BOT_ROOT", "").strip()
    if env_root:
        return Path(env_root).resolve()

    cwd = Path.cwd().resolve()
    for cand in (cwd, *cwd.parents):
        if (cand / "config" / "strategy.json").exists():
            return cand

    # Editable source layout: <root>/core/quant_bot/core/config.py -> parents[3] == <root>
    return Path(__file__).resolve().parents[3]


def load_bot_config(config_path: str | Path | None = None) -> BotConfig:
    path = Path(config_path) if config_path else project_root() / "config" / "strategy.json"
    with path.open("r", encoding="utf-8") as f:
        raw = json.load(f)
    return BotConfig.model_validate(raw)


def load_env_settings(env_path: str | Path | None = None) -> EnvSettings:
    if env_path:
        load_dotenv(env_path)
    else:
        default_env = project_root() / ".env"
        if default_env.exists():
            load_dotenv(default_env)

    return EnvSettings(
        bot_venue=os.getenv("BOT_VENUE", "binance").strip().lower(),  # type: ignore[arg-type]
        bot_mode=os.getenv("BOT_MODE", "paper").strip().lower(),  # type: ignore[arg-type]
        market_data_base_url=os.getenv("MARKET_DATA_BASE_URL", "").strip(),
        testnet_api_key=os.getenv("BINANCE_TESTNET_API_KEY", "").strip(),
        testnet_api_secret=os.getenv("BINANCE_TESTNET_API_SECRET", "").strip(),
        testnet_base_url=os.getenv(
            "BINANCE_TESTNET_BASE_URL", "https://testnet.binancefuture.com"
        ).strip(),
        live_api_key=os.getenv("BINANCE_LIVE_API_KEY", "").strip(),
        live_api_secret=os.getenv("BINANCE_LIVE_API_SECRET", "").strip(),
        live_base_url=os.getenv("BINANCE_LIVE_BASE_URL", "https://fapi.binance.com").strip(),
        hyperliquid_account_address=os.getenv("HYPERLIQUID_ACCOUNT_ADDRESS", "").strip(),
        hyperliquid_agent_private_key=os.getenv("HYPERLIQUID_AGENT_PRIVATE_KEY", "").strip(),
        hyperliquid_testnet_url=os.getenv(
            "HYPERLIQUID_TESTNET_URL", "https://api.hyperliquid-testnet.xyz"
        ).strip(),
        hyperliquid_live_url=os.getenv(
            "HYPERLIQUID_LIVE_URL", "https://api.hyperliquid.xyz"
        ).strip(),
        allow_live_trading=os.getenv("ALLOW_LIVE_TRADING", "false").strip().lower() == "true",
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        telegram_enable_commands=os.getenv("TELEGRAM_ENABLE_COMMANDS", "true").strip().lower()
        == "true",
        public_metrics_output_path=os.getenv("PUBLIC_METRICS_OUTPUT_PATH", "").strip(),
        public_metrics_repo_dir=os.getenv("PUBLIC_METRICS_REPO_DIR", "").strip(),
        public_metrics_git_branch=os.getenv("PUBLIC_METRICS_GIT_BRANCH", "main").strip() or "main",
    )
