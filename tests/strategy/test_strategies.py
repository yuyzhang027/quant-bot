from __future__ import annotations

import numpy as np
import pandas as pd

from quant_bot.backtest.all_weather import (
    CtaTsmomBacktester,
    MomentumRotationBacktester,
    run_all_weather_4y_audit,
)
from quant_bot.core.config import BotConfig, RiskConfig
from quant_bot.core.models import SymbolSpec
from quant_bot.strategy.cta_tsmom import CtaTsmomConfig, CtaTsmomStrategy
from quant_bot.strategy.funding_carry import (
    FundingCarryBacktester,
    FundingCarryConfig,
    FundingCarryStrategy,
)
from quant_bot.strategy.indicators import adx, atr, donchian_channels, ema
from quant_bot.strategy.momentum_rotation import (
    CrossSectionalMomentumStrategy,
    MomentumRotationConfig,
)


def _make_ohlcv(n: int = 420, drift: float = 0.002, seed: int = 13, vol: float = 0.015) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    ts = np.arange(n, dtype=np.int64) * 4 * 3600 * 1000
    rets = rng.normal(drift, vol, size=n)
    close = 100.0 * np.exp(np.cumsum(rets))
    open_ = np.roll(close, 1)
    open_[0] = 100.0
    high = np.maximum(open_, close) * 1.006
    low = np.minimum(open_, close) * 0.994
    return pd.DataFrame(
        {
            "open_time": ts,
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": np.full(n, 5000.0),
            "close_time": ts + 4 * 3600 * 1000 - 1,
        }
    )


def test_indicators_are_strictly_causal() -> None:
    df = _make_ohlcv(120, drift=0.001, seed=3)
    df_mut = df.copy()
    df_mut.loc[81:, ["open", "high", "low", "close"]] *= 4.0

    pd.testing.assert_series_equal(ema(df["close"], 20).iloc[:80], ema(df_mut["close"], 20).iloc[:80])
    pd.testing.assert_series_equal(atr(df, 14).iloc[:80], atr(df_mut, 14).iloc[:80])
    pd.testing.assert_series_equal(adx(df, 14).iloc[:80], adx(df_mut, 14).iloc[:80])
    u1, l1 = donchian_channels(df, 20)
    u2, l2 = donchian_channels(df_mut, 20)
    pd.testing.assert_series_equal(u1.iloc[:80], u2.iloc[:80])
    pd.testing.assert_series_equal(l1.iloc[:80], l2.iloc[:80])


def test_cta_tsmom_strictly_causal_and_profitable_in_trend() -> None:
    df = _make_ohlcv(420, drift=0.003, seed=5)
    strat = CtaTsmomStrategy(CtaTsmomConfig(horizons=(20, 40, 80), vol_lookback_bars=30))
    ind1 = strat.prepare(df)
    df_mut = df.copy()
    df_mut.loc[251:, ["open", "high", "low", "close"]] *= 5.0
    ind2 = strat.prepare(df_mut)

    for col in ("tsmom_sig", "tsmom_ann_vol", "atr"):
        pd.testing.assert_series_equal(
            ind1.loc[:250, col],
            ind2.loc[:250, col],
            check_exact=False,
            rtol=1e-12,
            atol=1e-12,
        )

    bt = CtaTsmomBacktester(["SOLUSDT"], CtaTsmomConfig(horizons=(20, 40, 80), vol_lookback_bars=30))
    res = bt.run({"SOLUSDT": df})
    assert res.final_equity > 100.0


def test_xsmom_rotation_backtester_runs_and_ranks_causally() -> None:
    df_up = _make_ohlcv(260, drift=0.005, seed=1, vol=0.003)
    df_mid = _make_ohlcv(260, drift=0.000, seed=2, vol=0.003)
    df_dn = _make_ohlcv(260, drift=-0.005, seed=3, vol=0.003)
    klines = {"ETHUSDT": df_up, "SOLUSDT": df_mid, "XRPUSDT": df_dn}

    mom_cfg = MomentumRotationConfig(lookback_windows=(12, 24, 36), vol_lookback_bars=24, rebalance_bars=18)
    strat = CrossSectionalMomentumStrategy(mom_cfg)
    prep = {s: strat.prepare(d) for s, d in klines.items()}
    rmaps = {s: {int(t): i for i, t in enumerate(d["open_time"])} for s, d in prep.items()}
    ranked = strat.rank_at_timestamp(prep, rmaps, int(df_up["open_time"].iloc[-1]))
    assert ranked is not None
    assert ranked[0] == "ETHUSDT"
    assert ranked[1] == "XRPUSDT"

    bot_cfg = BotConfig(symbols=list(klines.keys()), risk=RiskConfig(initial_equity=100.0))
    specs = {s: SymbolSpec(s, 0.01, 0.01, 0.01, 5.0) for s in klines}
    res = MomentumRotationBacktester(bot_cfg, mom_cfg, specs, initial_equity=100.0).run(klines)
    assert res.final_equity > 100.0


def test_funding_carry_strategy_and_backtester() -> None:
    strat = FundingCarryStrategy(FundingCarryConfig(enter_funding_bp=0.7, exit_funding_bp=0.1, max_slots=2))
    active = strat.select_active_symbols({"ETHUSDT": 1.2, "SOLUSDT": 0.9, "DOGEUSDT": 0.8}, set())
    assert active == {"ETHUSDT", "SOLUSDT"}
    next_active = strat.select_active_symbols({"ETHUSDT": -0.2, "SOLUSDT": 0.4, "DOGEUSDT": 0.9}, active)
    assert next_active == {"SOLUSDT", "DOGEUSDT"}

    df = _make_ohlcv(120, drift=0.0, seed=9)
    f_df = pd.DataFrame(
        {"funding_time": df["open_time"].iloc[::2].values, "funding_rate": np.full(60, 0.00012)}
    )
    res = FundingCarryBacktester(["ETHUSDT"], FundingCarryConfig(), 100.0).run(
        {"ETHUSDT": df}, {"ETHUSDT": f_df}
    )
    assert res.final_equity > 100.0
    assert float(res.metrics["max_drawdown_pct"]) < 1.0


def test_all_weather_audit_end_to_end() -> None:
    klines = {
        "BTCUSDT": _make_ohlcv(420, drift=0.002, seed=10),
        "ETHUSDT": _make_ohlcv(420, drift=0.003, seed=11),
        "SOLUSDT": _make_ohlcv(420, drift=0.001, seed=12),
        "XRPUSDT": _make_ohlcv(420, drift=-0.001, seed=13),
    }
    funding = {
        s: pd.DataFrame(
            {"funding_time": d["open_time"].iloc[::2].values, "funding_rate": np.full(210, 0.0001)}
        )
        for s, d in klines.items()
    }
    cfg = BotConfig(symbols=list(klines.keys()))
    specs = {s: SymbolSpec(s, 0.01, 0.01, 0.01, 5.0) for s in klines}
    audit = run_all_weather_4y_audit(cfg, specs, klines, funding, use_maker_fees=True)
    assert set(audit.tier_summaries.keys()) == {"SMALL", "MEDIUM", "LARGE", "ADAPTIVE_100U"}
    assert len(audit.btc_benchmark_curve) > 100
