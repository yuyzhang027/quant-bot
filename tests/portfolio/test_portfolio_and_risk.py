from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

from quant_bot.backtest.drift import LiveDriftMonitor, TradeObservation
from quant_bot.core.config import ExecutionConfig, RiskConfig
from quant_bot.core.models import SymbolSpec
from quant_bot.portfolio.allocator import (
    PositionNetter,
    RiskParityAllocator,
    RiskParityConfig,
    SleeveTargetPosition,
)
from quant_bot.portfolio.capital_tiers import CapitalTierConfig, CapitalTierManager
from quant_bot.portfolio.risk_manager import RiskManager, floor_to_step, round_price_to_tick


def test_decimal_rounding_precision() -> None:
    assert floor_to_step(1.2399, 0.01) == 1.23
    assert floor_to_step(0.0019, 0.001) == 0.001
    assert round_price_to_tick(61.414, 0.01) == 61.41
    assert round_price_to_tick(61.416, 0.01) == 61.42


def test_capital_tier_manager_scales_risk_down_as_equity_grows() -> None:
    mgr = CapitalTierManager(CapitalTierConfig())
    p_small = mgr.profile_for_equity(100.0)
    p_med = mgr.profile_for_equity(1000.0)
    p_large = mgr.profile_for_equity(10000.0)

    assert p_small.tier == "SMALL"
    assert p_med.tier == "MEDIUM"
    assert p_large.tier == "LARGE"
    assert p_small.directional_scale > p_med.directional_scale > p_large.directional_scale
    assert p_small.max_drawdown_kill_switch > p_med.max_drawdown_kill_switch > p_large.max_drawdown_kill_switch
    assert p_small.target_sleeve_weights["carry"] < p_med.target_sleeve_weights["carry"] < p_large.target_sleeve_weights["carry"]
    assert p_small.allow_btc_on_binance is False
    assert p_med.allow_btc_on_binance is True

    p_throttled = mgr.profile_for_equity(10000.0, current_drawdown_pct=0.09)
    assert p_throttled.drawdown_throttle_active is True
    assert p_throttled.directional_scale < p_large.directional_scale


def test_risk_parity_allocator_and_drift_scaling() -> None:
    rng = np.random.default_rng(99)
    s_low = pd.Series(rng.normal(0.001, 0.008, size=40))
    s_high = pd.Series(rng.normal(0.001, 0.032, size=40))
    s_mid = pd.Series(rng.normal(0.001, 0.016, size=40))

    alloc = RiskParityAllocator(RiskParityConfig(min_sleeve_weight=0.10, max_sleeve_weight=0.65))
    w = alloc.compute_weights({"tsmom": s_high, "xsmom": s_mid, "carry": s_low})
    assert abs(sum(w.values()) - 1.0) < 1e-5
    assert w["carry"] > w["xsmom"] > w["tsmom"]

    w_susp = alloc.compute_weights(
        {"tsmom": s_high, "xsmom": s_mid, "carry": s_low},
        drift_multipliers={"tsmom": 0.0, "xsmom": 1.0, "carry": 1.0},
    )
    assert w_susp["tsmom"] == 0.0
    assert abs(w_susp["xsmom"] + w_susp["carry"] - 1.0) < 1e-5


def test_position_netter_cancels_opposing_legs_and_computes_deltas() -> None:
    specs = {"SOLUSDT": SymbolSpec("SOLUSDT", 0.01, 0.01, 0.01, 5.0)}
    prices = {"SOLUSDT": 60.0}
    netter = PositionNetter(min_rebalance_notional_usd=10.0)

    targets = netter.net_targets(
        [
            SleeveTargetPosition("tsmom", "SOLUSDT", "LONG", 1.00, stop_price=55.0),
            SleeveTargetPosition("xsmom", "SOLUSDT", "SHORT", 0.40, stop_price=69.0),
        ],
        specs,
        prices,
    )
    nt = targets["SOLUSDT"]
    assert nt.side == "LONG"
    assert abs(nt.net_qty - 0.60) < 1e-9
    assert abs(nt.saved_crossed_qty - 0.80) < 1e-9
    assert nt.protective_stop == 55.0

    deltas = netter.compute_order_deltas(
        targets,
        {"SOLUSDT": {"side": "SHORT", "qty": 0.30}},
        specs,
        prices,
    )
    assert len(deltas) == 2
    assert deltas[0].action == "CLOSE" and deltas[0].order_side == "BUY" and deltas[0].reduce_only
    assert deltas[1].action == "OPEN" and deltas[1].order_side == "BUY" and deltas[1].delta_qty == 0.60


def test_size_position_and_circuit_breakers() -> None:
    rm = RiskManager(
        RiskConfig(
            initial_equity=100.0,
            risk_per_trade_pct=0.03,
            max_leverage_per_position=3.0,
            max_total_leverage=4.0,
            max_daily_loss_pct=0.08,
            max_drawdown_pct=0.35,
            min_equity_floor=20.0,
        ),
        ExecutionConfig(default_leverage_setting=3, taker_fee_rate=0.0005),
    )
    sol_spec = SymbolSpec("SOLUSDT", 0.01, 0.01, 0.01, 5.0)
    res = rm.size_position(
        equity=100.0,
        available_cash=100.0,
        current_total_notional=0.0,
        open_positions_count=0,
        side="LONG",
        entry_price=100.0,
        stop_price=95.0,
        spec=sol_spec,
    )
    assert res.accepted
    assert res.qty == 0.6
    assert rm.check_account_halt(95.0, 100.0, 100.0) == (False, None)
    assert rm.check_account_halt(91.0, 100.0, 100.0) == (True, "MAX_DAILY_LOSS_PAUSE")
    assert rm.check_account_halt(64.0, 100.0, 66.0) == (True, "MAX_DRAWDOWN_KILL_SWITCH")
    assert rm.check_account_halt(19.0, 100.0, 20.0) == (True, "MIN_EQUITY_FLOOR")


def test_live_drift_monitor_degrades_and_suspends(tmp_path: Path) -> None:
    state_file = tmp_path / "drift.json"
    mon = LiveDriftMonitor(state_file)
    assert mon.evaluate_sleeve("trend").status == "HEALTHY"

    for i in range(12):
        mon.record_trade(
            TradeObservation(
                sleeve="trend",
                symbol="ETHUSDT",
                timestamp_ms=1_700_000_000_000 + i * 1000,
                net_pnl=-1.5,
                r_multiple=-0.45,
                slippage_bps=3.0,
            ),
            reference_equity=100.0,
        )

    reloaded = LiveDriftMonitor(state_file)
    rep = reloaded.evaluate_sleeve("trend")
    assert rep.status == "SUSPENDED"
    assert rep.weight_multiplier == 0.0
