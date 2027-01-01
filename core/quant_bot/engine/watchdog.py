from __future__ import annotations

import gc
import json
import logging
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx

from integrations.telegram.bot import TelegramBot
from quant_bot.adapters.base import ExchangeGateway, protects_position
from quant_bot.adapters.binance import BinanceAPIError
from quant_bot.adapters.factory import RunMode, VenueType, build_gateway
from quant_bot.core.config import BotConfig, EnvSettings
from quant_bot.core.models import Side, SymbolSpec
from quant_bot.engine.flatten import reconcile_exits
from quant_bot.portfolio.risk_manager import round_price_to_tick


def _setup_watchdog_logger(log_path: Path) -> logging.Logger:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(f"quant_bot.watchdog.{log_path.stem}")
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


class WatchdogDaemon:
    """
    Independent zero-pandas Disaster-Recovery & Risk Audit Process.

    Runs in its own container or systemd unit isolated from the main trader:
      1. Dead-Man's Switch: monitors runner heartbeat freshness.
      2. Naked-Position Inspector: independently verifies exchange-side protective
         STOP_MARKET orders exist for every open position and auto-repairs gaps.
      3. Catastrophic Drawdown Backstop: last-resort flatten if main runner crashes
         during a flash move.
      4. Upstream Timeout Resilience: avoids restart loops when the exchange API
         itself is experiencing transient HTTP 408 / 5xx timeouts.
    """

    def __init__(
        self,
        config: BotConfig,
        env: EnvSettings,
        venue: VenueType,
        mode: RunMode,
        root_dir: Path,
        gateway: ExchangeGateway | None = None,
    ) -> None:
        self.config = config
        self.env = env
        self.venue = venue
        self.mode = mode
        self.root_dir = root_dir

        tag = f"{venue}_{mode}" if mode != "paper" else "paper"
        self.tag = tag
        self.logger = _setup_watchdog_logger(root_dir / "logs" / f"watchdog_{tag}.log")
        self.notifier = TelegramBot(
            bot_token=env.telegram_bot_token,
            chat_id=env.telegram_chat_id,
            prefix=f"WATCHDOG-{tag}",
            enable_commands=False,
            logger=self.logger,
        )
        self.heartbeat_path = root_dir / "state" / f"heartbeat_{tag}.json"
        self.wd_heartbeat_path = root_dir / "state" / f"heartbeat_watchdog_{tag}.json"
        self.wd_state_path = root_dir / "state" / f"watchdog_{tag}_state.json"

        self.gateway = gateway or build_gateway(
            config=config,
            env=env,
            venue=venue,
            mode=mode,
            root_dir=root_dir,
            confirm_live=(mode == "live" and env.allow_live_trading),
        )
        self.specs: dict[str, SymbolSpec] = {}
        self.pending_exits: dict[str, str] = {}
        self.last_digest_utc_day: int = 0
        self._consecutive_upstream_timeouts: int = 0
        self._stop_requested: bool = False
        self._load_wd_state()

    def close(self) -> None:
        self.gateway.close()

    def _load_wd_state(self) -> None:
        if not self.wd_state_path.exists():
            return
        with self.wd_state_path.open("r", encoding="utf-8") as f:
            raw = json.load(f)
        self.pending_exits = dict(raw.get("pending_exits", {}))
        self.last_digest_utc_day = int(raw.get("last_digest_utc_day", 0))

    def _save_wd_state(self) -> None:
        self.wd_state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.wd_state_path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(
                {
                    "updated_at_utc": int(time.time() * 1000),
                    "last_digest_utc_day": self.last_digest_utc_day,
                    "pending_exits": self.pending_exits,
                },
                f,
                indent=2,
            )
        os.replace(tmp, self.wd_state_path)

    def _write_wd_heartbeat(self, status: str = "ok") -> None:
        self.wd_heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.wd_heartbeat_path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(
                {
                    "timestamp_ms": int(time.time() * 1000),
                    "venue": self.venue,
                    "mode": self.mode,
                    "status": status,
                },
                f,
                indent=2,
            )
        os.replace(tmp, self.wd_heartbeat_path)

    def _alert(self, msg: str, throttle_key: str | None = None) -> None:
        self.logger.warning(msg)
        self.notifier.send(msg, throttle_key=throttle_key)

    def audit_once(self) -> dict[str, Any]:
        now_ms = int(time.time() * 1000)
        utc_day = int(time.time() // 86400)
        actions_taken: list[str] = []

        # Query exchange state first so upstream outages don't trigger false restart loops
        try:
            if not self.specs:
                self.specs = self.gateway.fetch_specs(self.config.symbols)
            equity, avail = self.gateway.get_balances()
            positions = self.gateway.get_open_positions()
            open_orders = self.gateway.get_open_orders()
            self._consecutive_upstream_timeouts = 0
        except (BinanceAPIError, httpx.TimeoutException, httpx.TransportError) as exc:
            is_upstream = isinstance(exc, (httpx.TimeoutException, httpx.TransportError)) or (
                isinstance(exc, BinanceAPIError) and exc.is_upstream_timeout
            )
            if is_upstream:
                self._consecutive_upstream_timeouts += 1
                for attr in ("client", "market"):
                    sub = getattr(self.gateway, attr, None)
                    if sub is not None and hasattr(sub, "reset_client"):
                        sub.reset_client()
                self.logger.warning(
                    "Upstream exchange timeout during watchdog audit (#%d); skipping restart checks: %s (%s)",
                    self._consecutive_upstream_timeouts,
                    type(exc).__name__,
                    exc,
                )
                actions_out = ["SKIPPED_UPSTREAM_TIMEOUT"]
                if self._consecutive_upstream_timeouts >= 3:
                    hb_note = ""
                    if self.heartbeat_path.exists():
                        try:
                            hb_ts = int(json.loads(self.heartbeat_path.read_text(encoding="utf-8")).get("timestamp_ms", 0))
                            hb_age_s = max(0.0, (now_ms - hb_ts) / 1000.0)
                            if hb_age_s > self.config.watchdog.max_heartbeat_age_seconds:
                                hb_note = f" | TRADER HEARTBEAT STALE ({hb_age_s:.0f}s)"
                        except Exception:
                            pass
                    self._alert(
                        f"UPSTREAM TIMEOUT x{self._consecutive_upstream_timeouts}: "
                        f"{type(exc).__name__} ({exc}){hb_note}",
                        throttle_key="upstream_timeout",
                    )
                    actions_out.append("ALERT_UPSTREAM_TIMEOUT")
                self._write_wd_heartbeat(status="upstream_timeout")
                return {
                    "timestamp_ms": now_ms,
                    "venue": self.venue,
                    "mode": self.mode,
                    "upstream_timeout": True,
                    "consecutive_upstream_timeouts": self._consecutive_upstream_timeouts,
                    "actions_taken": actions_out,
                }
            raise

        # 1. Dead-Man's Switch: Heartbeat check
        hb_stale = True
        hb_age_s = -1.0
        hb_data: dict[str, Any] = {}
        if self.heartbeat_path.exists():
            try:
                with self.heartbeat_path.open("r", encoding="utf-8") as f:
                    hb_data = json.load(f)
                hb_ts = int(hb_data.get("timestamp_ms", 0))
                hb_age_s = max(0.0, (now_ms - hb_ts) / 1000.0)
                hb_stale = hb_age_s > self.config.watchdog.max_heartbeat_age_seconds
            except Exception as exc:
                self.logger.warning("Failed reading heartbeat file: %s", exc)

        if hb_stale:
            msg = (
                f"HEARTBEAT STALE: age={hb_age_s:.0f}s "
                f"(limit={self.config.watchdog.max_heartbeat_age_seconds}s)."
            )
            self._alert(msg, throttle_key="hb_stale")
            actions_taken.append("ALERT_HEARTBEAT_STALE")
            unit = self.config.watchdog.auto_restart_systemd_unit.strip()
            if unit:
                try:
                    subprocess.run(["sudo", "-n", "systemctl", "restart", unit], check=True, timeout=15)
                    actions_taken.append(f"RESTARTED_UNIT:{unit}")
                    self._alert(f"Auto-restarted systemd service `{unit}`.", throttle_key="hb_restart")
                except Exception as exc:
                    self.logger.error("Systemd auto-restart failed for %s: %s", unit, exc)

        # 2. Naked-Position Protective-Stop Audit
        stop_symbols = {
            o["symbol"] for o in open_orders
            if o["symbol"] in positions and protects_position(o, positions[o["symbol"]])
        }
        repaired_stops: list[str] = []
        for sym, pinfo in positions.items():
            if sym not in stop_symbols:
                spec = self.specs.get(sym) or self.gateway.fetch_specs([sym]).get(sym)
                if spec is None:
                    continue
                side: Side = pinfo["side"]
                mark_px = float(pinfo.get("mark_price", 0.0) or pinfo.get("entry_price", 0.0))
                if mark_px <= 0.0:
                    continue
                emerg_pct = self.config.watchdog.emergency_stop_loss_pct
                raw_stop = mark_px * (1.0 - emerg_pct) if side == "LONG" else mark_px * (1.0 + emerg_pct)
                stop_px = round_price_to_tick(raw_stop, spec.tick_size)
                self.gateway.place_protective_stop(
                    symbol=sym,
                    position_side=side,
                    qty=float(pinfo["qty"]),
                    stop_price=stop_px,
                    spec=spec,
                )
                repaired_stops.append(sym)
                actions_taken.append(f"REPAIRED_NAKED_STOP:{sym}@{stop_px}")
                self._alert(
                    f"AUTO-REPAIRED NAKED POSITION: Placed emergency STOP_MARKET on "
                    f"{sym} {side} qty={pinfo['qty']} @ {stop_px}"
                )

        # 3. Last-Resort Catastrophic Drawdown Backstop
        peak_eq = max(float(hb_data.get("peak_equity_usdt", equity)), equity)
        dd_ratio = ((peak_eq - equity) / peak_eq) if peak_eq > 0 else 0.0
        tier_dd_limit = float(hb_data.get("max_drawdown_kill_switch_pct", 0.0) or 0.0) / 100.0
        base_limit = tier_dd_limit if tier_dd_limit > 0.0 else self.config.risk.max_drawdown_pct
        catastrophic_limit = base_limit + 0.03
        # Give a healthy, already halted runner ownership of its pending exits.
        runner_exiting = not hb_stale and hb_data.get("kill_switch_active")
        if self.pending_exits and not positions:
            self.pending_exits.clear()
            self._save_wd_state()
        if not runner_exiting and positions and dd_ratio >= catastrophic_limit:
            positions = reconcile_exits(
                self.gateway, self.specs, positions, self.pending_exits, self._save_wd_state, self.logger
            )
            actions_taken.append("EMERGENCY_FLATTEN_PENDING" if positions else "EMERGENCY_CATASTROPHIC_FLATTEN")
            self._alert(
                f"CATASTROPHIC BACKSTOP: DD={dd_ratio:.1%}. Remaining positions={len(positions)}."
            )

        # 4. Daily Health Digest
        if utc_day != self.last_digest_utc_day:
            self.last_digest_utc_day = utc_day
            self._save_wd_state()
            weights = hb_data.get("active_weights", {})
            saved_cross = hb_data.get("saved_crossed_notional_usd", 0.0)
            maker_usd = hb_data.get("maker_filled_usd", 0.0)
            taker_usd = hb_data.get("taker_filled_usd", 0.0)
            digest = (
                f"Daily Health Digest | Eq={equity:.2f}U Peak={peak_eq:.2f}U "
                f"DD={dd_ratio*100:.2f}% Pos={len(positions)} HB_age={hb_age_s:.0f}s "
                f"Weights={weights} Maker/Taker=${maker_usd:.0f}/${taker_usd:.0f} "
                f"NetSaved=${saved_cross:.0f}"
            )
            self.logger.info(digest)
            self.notifier.send(digest)

        self._write_wd_heartbeat(status="ok")
        report = {
            "timestamp_ms": now_ms,
            "venue": self.venue,
            "mode": self.mode,
            "heartbeat_stale": hb_stale,
            "heartbeat_age_seconds": round(hb_age_s, 1),
            "equity_usdt": round(equity, 4),
            "available_usdt": round(avail, 4),
            "drawdown_pct": round(dd_ratio * 100.0, 2),
            "open_positions_count": len(positions),
            "repaired_naked_stops": repaired_stops,
            "actions_taken": actions_taken,
        }
        self.logger.info(
            "Watchdog audit OK | Eq=%.2fU Pos=%d HB_stale=%s Actions=%s",
            equity,
            len(positions),
            hb_stale,
            actions_taken,
        )
        return report

    def _install_signal_handlers(self) -> None:
        def _handle_stop(signum: int, _frame: Any) -> None:
            self.logger.info("Watchdog received signal %s; shutting down cleanly.", signum)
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
                return self.audit_once()
            self.logger.info("Watchdog daemon started for [%s/%s]", self.venue, self.mode)
            tick_count = 0
            while not self._stop_requested:
                try:
                    self.audit_once()
                    tick_count += 1
                    if tick_count % 10 == 0:
                        gc.collect()
                except Exception as exc:
                    self.logger.exception("Watchdog audit iteration error: %s", exc)
                    self.notifier.send(
                        f"Watchdog error ({type(exc).__name__}): {exc}",
                        throttle_key="wd_err",
                    )
                for _ in range(self.config.watchdog.poll_interval_seconds):
                    if self._stop_requested:
                        break
                    time.sleep(1.0)
            return {"stopped": True}
        finally:
            self.close()
