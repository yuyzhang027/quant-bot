from __future__ import annotations

import gc
import json
import logging
import os
import signal
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pandas as pd

from integrations.publisher.static_site import StaticMetricsPublisher
from integrations.telegram.bot import TelegramBot
from quant_bot import __version__
from quant_bot.adapters.base import ExchangeGateway, protects_position
from quant_bot.adapters.factory import RunMode, VenueType, build_gateway
from quant_bot.adapters.market_data import TIMEFRAME_MS
from quant_bot.backtest.drift import LiveDriftMonitor, SleeveBaseline, TradeObservation
from quant_bot.core.config import BotConfig, EnvSettings
from quant_bot.core.models import Side, SymbolSpec
from quant_bot.engine.flatten import reconcile_exits
from quant_bot.engine.smart_order import SmartOrderExecutor
from quant_bot.portfolio.allocator import PositionNetter, SleeveTargetPosition
from quant_bot.portfolio.capital_tiers import (
    CapitalTierConfig,
    CapitalTierManager,
    CapitalTierProfile,
)
from quant_bot.portfolio.risk_manager import floor_to_step, round_price_to_tick
from quant_bot.reporting.public_metrics import (
    PublicMetricsRecorder,
    build_public_metrics_payload,
    load_changelog,
)
from quant_bot.reporting.review import generate_review_report
from quant_bot.strategy.cta_tsmom import CtaTsmomConfig, CtaTsmomStrategy
from quant_bot.strategy.funding_carry import FundingCarryConfig, FundingCarryStrategy
from quant_bot.strategy.momentum_rotation import (
    CrossSectionalMomentumStrategy,
    MomentumRotationConfig,
)


def _setup_runner_logger(log_path: Path) -> logging.Logger:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(f"quant_bot.engine.{log_path.stem}")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        fh = logging.FileHandler(log_path, encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(sh)
        logger.addHandler(fh)
    return logger


DEFAULT_DRIFT_BASELINES: dict[str, SleeveBaseline] = {
    "tsmom": SleeveBaseline(
        sleeve="tsmom",
        expected_win_rate=0.45,
        expected_avg_r=0.18,
        max_slippage_bps=10.0,
        soft_drawdown_pct=0.15,
        hard_drawdown_pct=0.25,
    ),
    "xsmom": SleeveBaseline(
        sleeve="xsmom",
        expected_win_rate=0.48,
        expected_avg_r=0.15,
        max_slippage_bps=10.0,
        soft_drawdown_pct=0.18,
        hard_drawdown_pct=0.28,
    ),
}


class PortfolioRunner:
    """
    All-Weather Capital-Tiered Portfolio Engine (`v0.1.0`).

    Core deterministic strategy sleeves:
      1. `tsmom`: Continuous Multi-Horizon Volatility-Targeted CTA TSMOM.
      2. `xsmom`: Multi-Horizon Dollar-Neutral Cross-Sectional Momentum.
      3. `carry`: Low-Drawdown Carry/Reserve anchor scaling up automatically by tier.

    Operational features:
      - Lazy candle fetching + explicit `gc.collect()` for low RAM footprint.
      - Cross-sleeve internal position netting + Maker-First limit chase.
      - Atomic state persistence + Watchdog heartbeat + hourly sanitized metrics export.
      - Optional two-way Telegram bot (`/status`, `/positions`, `/review`, `/pause`, `/resume`, `/health`).
    """

    def __init__(
        self,
        config: BotConfig,
        env: EnvSettings,
        venue: VenueType,
        mode: RunMode,
        root_dir: Path,
        confirm_live: bool = False,
        gateway: ExchangeGateway | None = None,
    ) -> None:
        self.config = config
        self.env = env
        self.venue = venue
        self.mode = mode
        self.root_dir = root_dir

        tag = f"{venue}_{mode}" if mode != "paper" else "paper"
        self.tag = tag
        self.logger = _setup_runner_logger(root_dir / "logs" / f"portfolio_{tag}.log")
        self.telegram = TelegramBot(
            bot_token=env.telegram_bot_token,
            chat_id=env.telegram_chat_id,
            prefix=f"QB-{tag}",
            enable_commands=env.telegram_enable_commands,
            logger=self.logger,
        )

        self.gateway = gateway or build_gateway(
            config=config,
            env=env,
            venue=venue,
            mode=mode,
            root_dir=root_dir,
            confirm_live=confirm_live,
        )

        self.tsmom_cfg = CtaTsmomConfig(
            horizons=config.tsmom.horizons,
            vol_lookback_bars=config.tsmom.vol_lookback_bars,
            min_ann_vol=config.tsmom.min_ann_vol,
            target_annual_vol=config.tsmom.target_annual_vol,
            max_weight_per_symbol=config.tsmom.max_weight_per_symbol,
            max_gross_leverage=config.tsmom.max_gross_leverage,
            rebalance_bars=config.tsmom.rebalance_bars,
            rebalance_deadband=config.tsmom.rebalance_deadband,
            emergency_stop_atr=config.tsmom.emergency_stop_atr,
        )
        self.tsmom_strategy = CtaTsmomStrategy(self.tsmom_cfg)

        self.mom_cfg = MomentumRotationConfig(
            lookback_windows=config.momentum.lookback_windows,
            vol_lookback_bars=config.momentum.vol_lookback_bars,
            rebalance_bars=config.momentum.rebalance_bars,
            leg_notional_ratio=config.momentum.leg_notional_ratio,
            leg_leverage=config.momentum.leg_leverage,
            leg_stop_loss_pct=config.momentum.leg_stop_loss_pct,
        )
        self.mom_strategy = CrossSectionalMomentumStrategy(self.mom_cfg)
        self.carry_strategy = FundingCarryStrategy(FundingCarryConfig())

        self.tier_manager = CapitalTierManager(
            CapitalTierConfig(
                small_upper_usd=config.capital_tiers.small_upper_usd,
                large_lower_usd=config.capital_tiers.large_lower_usd,
                btc_unlock_equity_usd=config.capital_tiers.btc_unlock_equity_usd,
                tier_override=config.capital_tiers.tier_override,
                enable_smooth_transition=config.capital_tiers.enable_smooth_transition,
                enable_drawdown_throttle=config.capital_tiers.enable_drawdown_throttle,
            )
        )
        self.netter = PositionNetter(
            min_rebalance_notional_usd=config.portfolio.min_rebalance_notional_usd
        )
        self.smart_exec = SmartOrderExecutor(
            max_chase_attempts=(
                config.execution.maker_chase_attempts if config.execution.use_maker_chase else 0
            ),
            chase_wait_seconds=config.execution.maker_chase_wait_seconds,
        )
        self.drift_monitor = LiveDriftMonitor(
            state_path=root_dir / "state" / f"drift_{tag}.json",
            baselines=dict(DEFAULT_DRIFT_BASELINES),
        )

        self.state_path = root_dir / "state" / f"portfolio_{tag}_state.json"
        self.heartbeat_path = root_dir / "state" / f"heartbeat_{tag}.json"
        self.metrics_jsonl_path = root_dir / "state" / f"public_metrics_{tag}.jsonl"
        self.metrics_json_path = root_dir / "state" / f"public_metrics_{tag}.json"
        self.metrics_recorder = PublicMetricsRecorder(
            jsonl_path=self.metrics_jsonl_path,
            json_output_path=self.metrics_json_path,
            interval_seconds=config.reporting.snapshot_interval_seconds,
            max_points=config.reporting.max_series_points,
        )
        self.static_publisher: StaticMetricsPublisher | None = (
            StaticMetricsPublisher(
                output_path=Path(env.public_metrics_output_path),
                git_repo_dir=Path(env.public_metrics_repo_dir) if env.public_metrics_repo_dir else None,
                git_branch=env.public_metrics_git_branch,
            )
            if env.public_metrics_output_path
            else None
        )

        self.initial_equity_anchor: float = config.risk.initial_equity
        self.peak_equity: float = config.risk.initial_equity
        self.day_start_equity: float = config.risk.initial_equity
        self.current_utc_day: int = int(time.time() // 86400)
        self.initialized: bool = False
        self.pending_exits: dict[str, str] = {}
        self.kill_switch_active: bool = False
        self.kill_switch_reason: str | None = None
        self.trading_paused: bool = False
        self.last_processed_candle_ms: dict[str, int] = {}
        self.tsmom_bars_since_rebalance: int = self.tsmom_cfg.rebalance_bars
        self.mom_bars_since_rebalance: int = self.mom_cfg.rebalance_bars
        self.tsmom_weights: dict[str, float] = {}
        self.sleeve_positions: dict[str, dict[str, dict[str, Any]]] = {"tsmom": {}, "xsmom": {}}
        self.carry_candidates: list[str] = []
        self.saved_crossed_notional_usd: float = 0.0
        self.maker_filled_usd: float = 0.0
        self.taker_filled_usd: float = 0.0
        self.specs: dict[str, SymbolSpec] = {}
        self._last_snapshot_summary: dict[str, Any] = {}
        self._last_positions_cache: dict[str, dict[str, Any]] = {}
        self._stop_requested: bool = False

        self._load_state()

    def close(self) -> None:
        self.gateway.close()

    def _notify(self, msg: str, throttle_key: str | None = None) -> None:
        self.logger.info(msg)
        self.telegram.send(msg, throttle_key=throttle_key)

    def _load_state(self) -> None:
        if not self.state_path.exists():
            return
        with self.state_path.open("r", encoding="utf-8") as f:
            raw = json.load(f)
        self.initial_equity_anchor = float(
            raw.get("initial_equity_anchor", self.config.risk.initial_equity)
        )
        self.peak_equity = float(raw.get("peak_equity", self.peak_equity))
        self.day_start_equity = float(raw.get("day_start_equity", self.day_start_equity))
        self.current_utc_day = int(raw.get("current_utc_day", self.current_utc_day))
        self.initialized = bool(raw.get("initialized", True))
        self.pending_exits = dict(raw.get("pending_exits", {}))
        self.kill_switch_active = bool(raw.get("kill_switch_active", False))
        self.kill_switch_reason = raw.get("kill_switch_reason")
        self.trading_paused = bool(raw.get("trading_paused", False))
        self.last_processed_candle_ms = {
            k: int(v) for k, v in raw.get("last_processed_candle_ms", {}).items()
        }
        self.tsmom_bars_since_rebalance = int(
            raw.get("tsmom_bars_since_rebalance", self.tsmom_cfg.rebalance_bars)
        )
        self.mom_bars_since_rebalance = int(
            raw.get("mom_bars_since_rebalance", self.mom_cfg.rebalance_bars)
        )
        self.tsmom_weights = {k: float(v) for k, v in raw.get("tsmom_weights", {}).items()}
        raw_sp = raw.get("sleeve_positions", {})
        self.sleeve_positions["tsmom"] = dict(raw_sp.get("tsmom", {}))
        self.sleeve_positions["xsmom"] = dict(raw_sp.get("xsmom", {}))
        self.carry_candidates = list(raw.get("carry_candidates", []))
        self.saved_crossed_notional_usd = float(raw.get("saved_crossed_notional_usd", 0.0))
        self.maker_filled_usd = float(raw.get("maker_filled_usd", 0.0))
        self.taker_filled_usd = float(raw.get("taker_filled_usd", 0.0))

    def _save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": __version__,
            "updated_at_utc": int(time.time() * 1000),
            "venue": self.venue,
            "mode": self.mode,
            "initialized": self.initialized,
            "initial_equity_anchor": self.initial_equity_anchor,
            "peak_equity": self.peak_equity,
            "day_start_equity": self.day_start_equity,
            "current_utc_day": self.current_utc_day,
            "kill_switch_active": self.kill_switch_active,
            "kill_switch_reason": self.kill_switch_reason,
            "pending_exits": self.pending_exits,
            "trading_paused": self.trading_paused,
            "last_processed_candle_ms": self.last_processed_candle_ms,
            "tsmom_bars_since_rebalance": self.tsmom_bars_since_rebalance,
            "mom_bars_since_rebalance": self.mom_bars_since_rebalance,
            "tsmom_weights": self.tsmom_weights,
            "sleeve_positions": self.sleeve_positions,
            "carry_candidates": self.carry_candidates,
            "saved_crossed_notional_usd": round(self.saved_crossed_notional_usd, 4),
            "maker_filled_usd": round(self.maker_filled_usd, 4),
            "taker_filled_usd": round(self.taker_filled_usd, 4),
        }
        tmp = self.state_path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp, self.state_path)

    def _write_heartbeat(
        self,
        equity: float,
        avail_cash: float,
        profile: CapitalTierProfile,
        active_symbols: list[str],
        open_positions_count: int,
    ) -> None:
        self.heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
        dd_pct = ((self.peak_equity - equity) / self.peak_equity * 100.0) if self.peak_equity > 0 else 0.0
        drift_reports = {k: asdict(v) for k, v in self.drift_monitor.evaluate_all().items()}
        hb = {
            "version": __version__,
            "timestamp_ms": int(time.time() * 1000),
            "venue": self.venue,
            "mode": self.mode,
            "capital_tier": profile.tier,
            "directional_scale": profile.directional_scale,
            "drawdown_throttle_active": profile.drawdown_throttle_active,
            "max_drawdown_kill_switch_pct": round(profile.max_drawdown_kill_switch * 100.0, 2),
            "equity_usdt": round(equity, 4),
            "available_usdt": round(avail_cash, 4),
            "peak_equity_usdt": round(self.peak_equity, 4),
            "drawdown_pct": round(dd_pct, 2),
            "kill_switch_active": self.kill_switch_active,
            "trading_paused": self.trading_paused,
            "open_positions_count": open_positions_count,
            "active_symbols": active_symbols,
            "active_weights": profile.target_sleeve_weights,
            "carry_candidates": self.carry_candidates,
            "saved_crossed_notional_usd": round(self.saved_crossed_notional_usd, 2),
            "maker_filled_usd": round(self.maker_filled_usd, 2),
            "taker_filled_usd": round(self.taker_filled_usd, 2),
            "drift": drift_reports,
        }
        tmp = self.heartbeat_path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(hb, f, indent=2)
        os.replace(tmp, self.heartbeat_path)

    def _telegram_handlers(self) -> dict[str, Any]:
        def _cmd_status() -> str:
            s = self._last_snapshot_summary
            if not s:
                return "Runner initialized; awaiting first snapshot."
            return (
                f"Status | Eq=${s['equity_usd']:.2f} ({s['total_return_pct']:+.2f}%) | "
                f"DD={s['current_drawdown_pct']:.2f}% | Tier={s['tier']} | "
                f"Pos={s['open_positions_count']} | StopCov={s['stop_loss_coverage_pct']:.0f}% | "
                f"Paused={self.trading_paused}"
            )

        def _cmd_positions() -> str:
            if not self._last_positions_cache:
                return "No open positions."
            lines = ["Open Positions:"]
            for sym, p in sorted(self._last_positions_cache.items()):
                lines.append(
                    f"- {sym} {p['side']} qty={p['qty']} unrl={float(p.get('unrealized_pnl', 0.0)):+.2f}U"
                )
            return "\n".join(lines)

        def _cmd_review() -> str:
            rep = generate_review_report(self.metrics_jsonl_path, self.heartbeat_path, days=7)
            return rep.to_compact_text()

        def _cmd_pause() -> str:
            self.trading_paused = True
            self._save_state()
            return "Trading PAUSED (no new entries; existing exchange stop orders remain active)."

        def _cmd_resume() -> str:
            self.trading_paused = False
            self._save_state()
            return "Trading RESUMED."

        def _cmd_health() -> str:
            return (
                f"Healthy | v{__version__} [{self.venue}/{self.mode}] | "
                f"KillSwitch={self.kill_switch_active} | Paused={self.trading_paused}"
            )

        return {
            "/status": _cmd_status,
            "/positions": _cmd_positions,
            "/review": _cmd_review,
            "/pause": _cmd_pause,
            "/resume": _cmd_resume,
            "/health": _cmd_health,
        }

    def _active_symbols_for_profile(self, profile: CapitalTierProfile) -> list[str]:
        syms = [s for s in self.config.symbols if s in self.specs]
        if self.venue == "binance" and not profile.allow_btc_on_binance:
            syms = [s for s in syms if s != "BTCUSDT"]
        return syms

    def _needs_candle_refresh(self, symbols: list[str], now_ms: int, tf_ms: int) -> bool:
        for sym in symbols:
            last_open = self.last_processed_candle_ms.get(sym, 0)
            if last_open <= 0:
                return True
            if now_ms >= (last_open + 2 * tf_ms + 5000):
                return True
        return False

    def _record_virtual_close(
        self,
        sleeve: str,
        symbol: str,
        vpos: dict[str, Any],
        exit_px: float,
        equity_ref: float,
    ) -> None:
        side = vpos["side"]
        qty = float(vpos["qty"])
        entry_px = float(vpos["entry_price"])
        stop_px = float(vpos.get("stop_price", entry_px * 0.90))
        gross = (exit_px - entry_px) * qty if side == "LONG" else (entry_px - exit_px) * qty
        fee_est = qty * (entry_px + exit_px) * self.config.execution.maker_fee_rate
        net = gross - fee_est
        risk_usd = max(abs(entry_px - stop_px) * qty, 1e-6)
        self.drift_monitor.record_trade(
            TradeObservation(
                sleeve=sleeve,
                symbol=symbol,
                timestamp_ms=int(time.time() * 1000),
                net_pnl=round(net, 4),
                r_multiple=round(net / risk_usd, 4),
                slippage_bps=0.0,
            ),
            reference_equity=equity_ref,
        )

    def _init_venue(self) -> None:
        self.specs = self.gateway.fetch_specs(self.config.symbols)
        for sym in self.config.symbols:
            if sym in self.specs:
                self.gateway.ensure_leverage(
                    sym,
                    leverage=self.config.execution.default_leverage_setting,
                    margin_type=self.config.execution.margin_type,
                )

    def _export_public_metrics(
        self,
        *,
        now_ms: int,
        equity: float,
        avail_cash: float,
        profile: CapitalTierProfile,
        real_positions: dict[str, dict[str, Any]],
        mark_prices: dict[str, float],
        stop_symbols: set[str],
    ) -> dict[str, Any]:
        btc_price = float(mark_prices.get("BTCUSDT", 0.0) or 0.0)
        appended = self.metrics_recorder.append_point(
            ts_ms=now_ms,
            equity_usd=equity,
            initial_capital_usd=self.initial_equity_anchor,
            peak_equity_usd=self.peak_equity,
            btc_price=btc_price,
            tier=profile.tier,
        )
        series = self.metrics_recorder.load_series()
        changelog = load_changelog(self.root_dir / "config" / "changelog.json")
        payload = build_public_metrics_payload(
            project_name=self.config.reporting.project_name,
            mode=self.mode,
            initial_capital_usd=self.initial_equity_anchor,
            equity_usd=equity,
            available_usd=avail_cash,
            peak_equity_usd=self.peak_equity,
            tier=profile.tier,
            drawdown_throttle_active=profile.drawdown_throttle_active,
            trading_paused=self.trading_paused,
            engine_weights=profile.target_sleeve_weights,
            positions=real_positions,
            mark_prices=mark_prices,
            stop_symbols=stop_symbols,
            maker_filled_usd=self.maker_filled_usd,
            taker_filled_usd=self.taker_filled_usd,
            saved_crossed_notional_usd=self.saved_crossed_notional_usd,
            series=series,
            changelog=changelog,
            expose_position_symbols=self.config.reporting.expose_position_symbols,
            small_upper_usd=self.config.capital_tiers.small_upper_usd,
            large_lower_usd=self.config.capital_tiers.large_lower_usd,
            now_ms=now_ms,
        )
        self.metrics_recorder.write_latest_json(payload)
        if appended and self.static_publisher is not None:
            try:
                self.static_publisher.publish(
                    payload, push_git=self.static_publisher.git_repo_dir is not None
                )
            except Exception as exc:
                self.logger.warning("Public metrics static publish failed: %s", exc)
        self._last_snapshot_summary = payload["summary"]
        return payload

    def step_once(self) -> dict[str, Any]:
        if not self.specs:
            self._init_venue()

        now_s = time.time()
        now_ms = int(now_s * 1000)
        utc_day = int(now_s // 86400)
        tf_ms = TIMEFRAME_MS[self.config.timeframe]

        total_eq, avail_cash = self.gateway.get_balances()
        if not self.initialized:
            self.initial_equity_anchor = max(total_eq, self.config.risk.initial_equity)
            self.peak_equity = max(total_eq, 0.0)
            self.day_start_equity = max(total_eq, 0.0)
            self.current_utc_day = utc_day
            self.initialized = True
        else:
            if utc_day != self.current_utc_day:
                self.day_start_equity = max(total_eq, 0.0)
                self.current_utc_day = utc_day
            self.peak_equity = max(self.peak_equity, total_eq)

        dd_ratio = ((self.peak_equity - total_eq) / self.peak_equity) if self.peak_equity > 0 else 0.0
        daily_loss_ratio = (
            ((self.day_start_equity - total_eq) / self.day_start_equity)
            if self.day_start_equity > 0
            else 0.0
        )

        profile = self.tier_manager.profile_for_equity(total_eq, current_drawdown_pct=dd_ratio)
        active_symbols = self._active_symbols_for_profile(profile)
        real_positions = self.gateway.get_open_positions()
        self._last_positions_cache = dict(real_positions)
        mark_prices = self.gateway.fetch_mark_prices(self.config.symbols)

        self._write_heartbeat(total_eq, avail_cash, profile, active_symbols, len(real_positions))

        # Poll optional authorized Telegram remote commands
        self.telegram.poll_commands(self._telegram_handlers())

        # 1. Reconcile positions closed on exchange (STOP_MARKET hit)
        for sym in self.config.symbols:
            has_virtual = any(sym in self.sleeve_positions[sl] for sl in ("tsmom", "xsmom"))
            if has_virtual and sym not in real_positions:
                px = mark_prices.get(sym, 0.0)
                for sl in ("tsmom", "xsmom"):
                    vpos = self.sleeve_positions[sl].pop(sym, None)
                    if vpos and px > 0.0:
                        self._record_virtual_close(sl, sym, vpos, px, total_eq)
                self.tsmom_weights[sym] = 0.0
                try:
                    self.gateway.cancel_all_orders(sym)
                except Exception:
                    pass
                self._notify(f"EXCHANGE STOP/CLOSE RECONCILED on {sym}. Equity={total_eq:.2f}U")

        # 2. Tier-Adaptive Circuit Breakers
        hard_halt_reason: str | None = None
        if total_eq <= self.config.risk.min_equity_floor:
            hard_halt_reason = "MIN_EQUITY_FLOOR"
        elif dd_ratio >= profile.max_drawdown_kill_switch:
            hard_halt_reason = f"TIER_{profile.tier}_MAX_DRAWDOWN({dd_ratio:.1%})"

        daily_paused = self.trading_paused or (daily_loss_ratio >= profile.max_daily_loss_pct)

        if self.kill_switch_active or hard_halt_reason is not None:
            if not self.kill_switch_active:
                self.kill_switch_active = True
                self.kill_switch_reason = hard_halt_reason
                self.sleeve_positions["tsmom"].clear()
                self.sleeve_positions["xsmom"].clear()
                self.tsmom_weights.clear()
                # Latch the halt on disk before the first exchange side effect.
                self._save_state()
                self._write_heartbeat(total_eq, avail_cash, profile, active_symbols, len(real_positions))
                self._notify(f"KILL SWITCH ({hard_halt_reason}): Eq={total_eq:.2f}U. Entries disabled.")
            previous_count = len(real_positions)
            real_positions = reconcile_exits(
                self.gateway, self.specs, real_positions, self.pending_exits, self._save_state, self.logger
            )
            self._last_positions_cache = dict(real_positions)
            if real_positions:
                self._notify(f"HALTED: {len(real_positions)} residual position(s).", throttle_key="residual")
            elif previous_count:
                self._notify("HALTED: verified no open positions.")
            self._write_heartbeat(total_eq, avail_cash, profile, active_symbols, len(real_positions))
            self._export_public_metrics(
                now_ms=now_ms,
                equity=total_eq,
                avail_cash=avail_cash,
                profile=profile,
                real_positions=real_positions,
                mark_prices=mark_prices,
                stop_symbols=set(),
            )
            return {
                "version": __version__,
                "tier": profile.tier,
                "equity_usdt": round(total_eq, 4),
                "halted": True,
                "reason": self.kill_switch_reason,
            }

        # 3. Lazy Candle Refresh
        needs_rebalance_sync = False
        if self._needs_candle_refresh(active_symbols, now_ms, tf_ms):
            tsmom_prepared: dict[str, pd.DataFrame] = {}
            tsmom_rmaps: dict[str, dict[int, int]] = {}
            mom_prepared: dict[str, pd.DataFrame] = {}
            mom_rmaps: dict[str, dict[int, int]] = {}
            funding_bp_map: dict[str, float] = {}
            any_new_candle = False
            latest_common_ts = 0

            for sym in active_symbols:
                df = self.gateway.fetch_closed_klines(sym, self.config.timeframe, limit=400)
                if len(df) < 120:
                    continue
                last_ts = int(df.iloc[-1]["open_time"])
                latest_common_ts = max(latest_common_ts, last_ts)
                if last_ts > self.last_processed_candle_ms.get(sym, 0):
                    self.last_processed_candle_ms[sym] = last_ts
                    any_new_candle = True

                if self.config.tsmom.enabled:
                    tdf = self.tsmom_strategy.prepare(df)
                    tsmom_prepared[sym] = tdf
                    tsmom_rmaps[sym] = {int(t): i for i, t in enumerate(tdf["open_time"])}
                if self.config.momentum.enabled and sym != "BTCUSDT":
                    mdf = self.mom_strategy.prepare(df)
                    mom_prepared[sym] = mdf
                    mom_rmaps[sym] = {int(t): i for i, t in enumerate(mdf["open_time"])}

                try:
                    f_df = self.gateway.fetch_recent_funding(sym, limit=12)
                    if not f_df.empty:
                        funding_bp_map[sym] = float(f_df["funding_rate"].tail(9).mean()) * 1e4
                except Exception:
                    pass

            if funding_bp_map:
                self.carry_candidates = sorted(
                    self.carry_strategy.select_active_symbols(
                        funding_bp_map, set(self.carry_candidates)
                    )
                )

            if any_new_candle and latest_common_ts > 0:
                needs_rebalance_sync = True
                drift_mults = self.drift_monitor.weight_multipliers()
                wts = profile.target_sleeve_weights

                # Sleeve 1: CTA TSMOM
                self.tsmom_bars_since_rebalance += 1
                ts_mult = drift_mults.get("tsmom", 1.0)
                if not self.config.tsmom.enabled or ts_mult <= 0.0 or wts.get("tsmom", 0.0) <= 0.0:
                    self.sleeve_positions["tsmom"].clear()
                    self.tsmom_weights.clear()
                elif not daily_paused and self.tsmom_bars_since_rebalance >= self.tsmom_cfg.rebalance_bars:
                    eff_scale = wts["tsmom"] * profile.directional_scale * ts_mult
                    new_w = self.tsmom_strategy.compute_target_weights(
                        tsmom_prepared,
                        tsmom_rmaps,
                        latest_common_ts,
                        self.tsmom_weights,
                        risk_scale=1.0,
                    )
                    self.tsmom_weights = new_w
                    self.sleeve_positions["tsmom"].clear()
                    for sym, raw_w in new_w.items():
                        px = mark_prices.get(sym, 0.0)
                        spec = self.specs.get(sym)
                        if px <= 0.0 or spec is None or abs(raw_w) < 0.01:
                            continue
                        notional = total_eq * abs(raw_w) * eff_scale
                        qty = floor_to_step(notional / px, spec.step_size)
                        if qty < spec.min_qty or (qty * px) < spec.min_notional:
                            continue
                        side: Side = "LONG" if raw_w > 0 else "SHORT"
                        idx = tsmom_rmaps[sym].get(latest_common_ts)
                        atr_val = float(tsmom_prepared[sym].iloc[idx]["atr"]) if idx is not None else px * 0.02
                        stop_dist = max(self.tsmom_cfg.emergency_stop_atr * atr_val, px * 0.04)
                        st_px = px - stop_dist if side == "LONG" else px + stop_dist
                        self.sleeve_positions["tsmom"][sym] = {
                            "side": side,
                            "qty": qty,
                            "entry_price": px,
                            "stop_price": round_price_to_tick(max(st_px, spec.tick_size), spec.tick_size),
                        }
                    self.tsmom_bars_since_rebalance = 0

                # Sleeve 2: Dollar-Neutral Cross-Sectional Momentum
                self.mom_bars_since_rebalance += 1
                xm_mult = drift_mults.get("xsmom", 1.0)
                if not self.config.momentum.enabled or xm_mult <= 0.0 or wts.get("xsmom", 0.0) <= 0.0:
                    self.sleeve_positions["xsmom"].clear()
                elif not daily_paused and self.mom_bars_since_rebalance >= self.mom_cfg.rebalance_bars:
                    ranked = self.mom_strategy.rank_at_timestamp(
                        mom_prepared, mom_rmaps, latest_common_ts
                    )
                    if ranked is not None:
                        long_sym, short_sym, _ = ranked
                        desired_mom: dict[str, Side] = {long_sym: "LONG", short_sym: "SHORT"}
                        for old_sym in list(self.sleeve_positions["xsmom"].keys()):
                            if desired_mom.get(old_sym) != self.sleeve_positions["xsmom"][old_sym]["side"]:
                                old_pos = self.sleeve_positions["xsmom"].pop(old_sym)
                                px_o = mark_prices.get(old_sym, float(old_pos["entry_price"]))
                                self._record_virtual_close("xsmom", old_sym, old_pos, px_o, total_eq)

                        leg_notional = (
                            total_eq
                            * wts["xsmom"]
                            * profile.directional_scale
                            * xm_mult
                            * self.mom_cfg.leg_notional_ratio
                        )
                        for m_sym, m_side in desired_mom.items():
                            px_m = mark_prices.get(m_sym, 0.0)
                            spec_m = self.specs.get(m_sym)
                            if px_m <= 0.0 or spec_m is None:
                                continue
                            qty_m = floor_to_step(leg_notional / px_m, spec_m.step_size)
                            if qty_m >= spec_m.min_qty and (qty_m * px_m) >= spec_m.min_notional:
                                st_m = (
                                    px_m * (1.0 - self.mom_cfg.leg_stop_loss_pct)
                                    if m_side == "LONG"
                                    else px_m * (1.0 + self.mom_cfg.leg_stop_loss_pct)
                                )
                                self.sleeve_positions["xsmom"][m_sym] = {
                                    "side": m_side,
                                    "qty": qty_m,
                                    "entry_price": px_m,
                                    "stop_price": round_price_to_tick(st_m, spec_m.tick_size),
                                }
                        self.mom_bars_since_rebalance = 0

            del tsmom_prepared, mom_prepared
            gc.collect()

        # 4. Position Netting & Maker-First Execution
        sleeve_targets: list[SleeveTargetPosition] = []
        for sl in ("tsmom", "xsmom"):
            for sym, vpos in self.sleeve_positions[sl].items():
                sleeve_targets.append(
                    SleeveTargetPosition(
                        sleeve=sl,
                        symbol=sym,
                        side=vpos["side"],
                        qty=float(vpos["qty"]),
                        stop_price=float(vpos["stop_price"]) if vpos.get("stop_price") else None,
                    )
                )

        net_targets = self.netter.net_targets(sleeve_targets, self.specs, mark_prices)
        if needs_rebalance_sync:
            deltas = self.netter.compute_order_deltas(net_targets, real_positions, self.specs, mark_prices)
            if deltas:
                for sym, nt in net_targets.items():
                    if nt.saved_crossed_qty > 0.0:
                        self.saved_crossed_notional_usd += nt.saved_crossed_qty * mark_prices.get(sym, 0.0)

            for delta in deltas:
                if self.trading_paused and not delta.reduce_only:
                    continue
                spec = self.specs[delta.symbol]
                px = mark_prices.get(delta.symbol, 0.0)
                if not delta.reduce_only and px > 0.0:
                    curr_gross = sum(
                        float(p["qty"]) * mark_prices.get(s, float(p["mark_price"]))
                        for s, p in real_positions.items()
                    )
                    if (curr_gross + delta.delta_qty * px) > (total_eq * profile.max_total_leverage):
                        self.logger.warning(
                            "Skipped %s %s qty=%s (tier %s leverage cap %.2fx)",
                            delta.symbol,
                            delta.action,
                            delta.delta_qty,
                            profile.tier,
                            profile.max_total_leverage,
                        )
                        continue

                urgency = "normal" if self.config.execution.use_maker_chase else "urgent"
                exec_rep = self.smart_exec.execute(
                    self.gateway,
                    symbol=delta.symbol,
                    order_side=delta.order_side,
                    qty=delta.delta_qty,
                    spec=spec,
                    reduce_only=delta.reduce_only,
                    urgency=urgency,
                )
                if exec_rep.filled_qty > 0.0:
                    self.maker_filled_usd += exec_rep.maker_qty * exec_rep.avg_fill_price
                    self.taker_filled_usd += exec_rep.taker_qty * exec_rep.avg_fill_price
                    self._notify(
                        f"NET {delta.action} {delta.symbol} {delta.order_side} "
                        f"filled={exec_rep.filled_qty} (maker={exec_rep.maker_qty}, taker={exec_rep.taker_qty}) "
                        f"@{exec_rep.avg_fill_price:.4f} slip={exec_rep.slippage_bps:+.2f}bps"
                    )
                real_positions = self.gateway.get_open_positions()
                self._last_positions_cache = dict(real_positions)

        # 5. Verify exchange-side protective STOP_MARKET orders
        stop_symbols: set[str] = set()
        if real_positions:
            open_orders = self.gateway.get_open_orders()
            stops_by_sym: dict[str, list[dict[str, Any]]] = {}
            for o in open_orders:
                if o["symbol"] in real_positions and protects_position(o, real_positions[o["symbol"]]):
                    stops_by_sym.setdefault(o["symbol"], []).append(o)

            for sym, pinfo in real_positions.items():
                spec = self.specs.get(sym)
                if spec is None:
                    continue
                nt = net_targets.get(sym)
                side: Side = pinfo["side"]
                px_mark = mark_prices.get(sym, float(pinfo["mark_price"]))
                desired_stop = (
                    nt.protective_stop
                    if (nt and nt.side == side and nt.protective_stop)
                    else round_price_to_tick(
                        px_mark * (1.0 - self.config.watchdog.emergency_stop_loss_pct)
                        if side == "LONG"
                        else px_mark * (1.0 + self.config.watchdog.emergency_stop_loss_pct),
                        spec.tick_size,
                    )
                )
                existing_stops = stops_by_sym.get(sym, [])
                needs_replace = not existing_stops
                if existing_stops and needs_rebalance_sync:
                    curr_stop_px = float(existing_stops[0].get("stop_price", 0.0) or 0.0)
                    if abs(desired_stop - curr_stop_px) > px_mark * 0.005:
                        needs_replace = True
                if needs_replace:
                    if existing_stops:
                        self.gateway.cancel_all_orders(sym)
                    self.gateway.place_protective_stop(
                        symbol=sym,
                        position_side=side,
                        qty=float(pinfo["qty"]),
                        stop_price=desired_stop,
                        spec=spec,
                    )
                    self.logger.info("Synced protective STOP on %s %s @ %s", sym, side, desired_stop)
                stop_symbols.add(sym)

        self._save_state()
        self._write_heartbeat(total_eq, avail_cash, profile, active_symbols, len(real_positions))
        self._export_public_metrics(
            now_ms=now_ms,
            equity=total_eq,
            avail_cash=avail_cash,
            profile=profile,
            real_positions=real_positions,
            mark_prices=mark_prices,
            stop_symbols=stop_symbols,
        )

        self.logger.info(
            "v%s [%s/%s|%s] | Eq=%.2fU Peak=%.2fU DD=%.2f%% Scale=%.2fx Wts=%s Pos=%d Saved=$%.1f",
            __version__,
            self.venue,
            self.mode,
            profile.tier,
            total_eq,
            self.peak_equity,
            dd_ratio * 100.0,
            profile.directional_scale,
            {k: round(v, 2) for k, v in profile.target_sleeve_weights.items()},
            len(real_positions),
            self.saved_crossed_notional_usd,
        )
        return {
            "version": __version__,
            "venue": self.venue,
            "mode": self.mode,
            "capital_tier": profile.tier,
            "directional_scale": profile.directional_scale,
            "equity_usdt": round(total_eq, 4),
            "available_usdt": round(avail_cash, 4),
            "peak_equity_usdt": round(self.peak_equity, 4),
            "drawdown_pct": round(dd_ratio * 100.0, 2),
            "weights": profile.target_sleeve_weights,
            "carry_candidates": self.carry_candidates,
            "open_positions": real_positions,
            "saved_crossed_notional_usd": round(self.saved_crossed_notional_usd, 2),
            "maker_filled_usd": round(self.maker_filled_usd, 2),
            "taker_filled_usd": round(self.taker_filled_usd, 2),
        }

    def _install_signal_handlers(self) -> None:
        def _handle_stop(signum: int, _frame: Any) -> None:
            self.logger.info("Runner received signal %s; shutting down cleanly.", signum)
            self._stop_requested = True

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, _handle_stop)
            except ValueError:
                pass

    def run_loop(self, once: bool = False) -> dict[str, Any]:
        self._install_signal_handlers()
        try:
            if once:
                return self.step_once()
            self._notify(
                f"Quant Bot v{__version__} started | venue={self.venue} mode={self.mode} "
                f"tf={self.config.timeframe} maker_chase={self.config.execution.use_maker_chase}"
            )
            while not self._stop_requested:
                try:
                    self.step_once()
                except Exception as exc:
                    self.logger.exception("PortfolioRunner iteration error: %s", exc)
                    self.telegram.send(
                        f"Portfolio loop error ({type(exc).__name__}): {exc}",
                        throttle_key="runner_err",
                    )
                for sec in range(self.config.execution.poll_interval_seconds):
                    if self._stop_requested:
                        break
                    if sec > 0 and sec % 3 == 0:
                        self.telegram.poll_commands(self._telegram_handlers())
                    time.sleep(1.0)
            return {"stopped": True}
        finally:
            self.close()
