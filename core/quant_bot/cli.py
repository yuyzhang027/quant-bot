from __future__ import annotations

import argparse
import json
from pathlib import Path

from quant_bot import __version__
from quant_bot.core.config import load_bot_config, load_env_settings, project_root


def _load_cached_dataset(root: Path, symbols: list[str], timeframe: str):
    from quant_bot.adapters.market_data import (
        load_local_funding,
        load_local_klines,
        load_symbol_specs,
    )

    data_dir = root / "data"
    specs = load_symbol_specs(data_dir)
    klines = {}
    funding = {}
    all_ts: list[int] = []
    for sym in symbols:
        df = load_local_klines(sym, timeframe, data_dir)
        klines[sym] = df
        funding[sym] = load_local_funding(sym, data_dir)
        if not df.empty:
            all_ts.extend(df["open_time"].astype(int).tolist())
    if not all_ts:
        raise RuntimeError("No historical candles loaded. Run `quant-bot fetch-data` first.")
    return specs, klines, funding


def _cmd_fetch_data(args: argparse.Namespace) -> None:
    from quant_bot.adapters.market_data import BinanceMarketData

    root = project_root()
    cfg = load_bot_config(args.config)
    data_dir = root / "data"
    print(f"Downloading {args.days} days of Binance USDT-M {cfg.timeframe} data for {cfg.symbols}...")
    with BinanceMarketData() as market:
        summary = market.download_dataset(
            symbols=cfg.symbols,
            timeframe=cfg.timeframe,
            days=args.days,
            data_dir=data_dir,
        )
    print(json.dumps(summary, indent=2))
    print(f"Saved dataset to {data_dir}")


def _cmd_backtest(args: argparse.Namespace) -> None:
    from quant_bot.backtest.all_weather import run_all_weather_4y_audit

    root = project_root()
    cfg = load_bot_config(args.config)
    specs, klines, funding = _load_cached_dataset(root, cfg.symbols, cfg.timeframe)
    audit = run_all_weather_4y_audit(cfg, specs, klines, funding, use_maker_fees=not args.taker)

    print(f"=== Quant Bot v{__version__} All-Weather 4Y Audit ({audit.fee_model}) ===")
    print("Correlation Matrix (Daily):", json.dumps(audit.correlation_matrix))
    print("BTC Yearly Reference (%)  :", json.dumps(audit.btc_yearly_returns))
    print()
    for name, sm in audit.sleeve_metrics.items():
        print(
            f"  Sleeve [{name:20s}]: 100 -> {sm['final_equity']:6.2f}U "
            f"({sm['total_return_pct']:+6.1f}%, CAGR {sm['cagr_pct']:+5.1f}%, "
            f"DD {sm['max_drawdown_pct']:4.1f}%, Sharpe {sm['sharpe_ratio']:+.2f})"
        )
    print("-" * 105)
    for key in ("SMALL", "MEDIUM", "LARGE", "ADAPTIVE_100U"):
        tsum = audit.tier_summaries[key]
        m = tsum.metrics
        print(
            f"{tsum.tier_label:36s} | {m['total_return_pct']:+6.1f}% "
            f"(CAGR {m['cagr_pct']:+5.1f}%, DD {m['max_drawdown_pct']:4.1f}%, "
            f"Sharpe {m['sharpe_ratio']:+.2f}, Sortino {m['sortino_ratio']:+.2f}, Calmar {m['calmar_ratio']:.2f})"
        )
        yr_parts = [
            f"{yr}:{info['return_pct']:+5.1f}%(DD{info['max_drawdown_pct']:4.1f}%)"
            for yr, info in sorted(tsum.yearly_breakdown.items())
        ]
        print("    " + " | ".join(yr_parts))

    if args.save_summary:
        reports_dir = root / "reports"
        reports_dir.mkdir(parents=True, exist_ok=True)
        out_path = reports_dir / "backtest_summary.json"
        with out_path.open("w", encoding="utf-8") as f:
            json.dump(
                {
                    "version": __version__,
                    "fee_model": audit.fee_model,
                    "correlation_matrix": audit.correlation_matrix,
                    "btc_yearly_returns": audit.btc_yearly_returns,
                    "sleeve_metrics": audit.sleeve_metrics,
                    "tiers": {
                        k: {
                            "label": v.tier_label,
                            "metrics": v.metrics,
                            "yearly": v.yearly_breakdown,
                        }
                        for k, v in audit.tier_summaries.items()
                    },
                },
                f,
                indent=2,
            )
        print(f"\nSaved backtest summary to {out_path}")


def _cmd_run(args: argparse.Namespace) -> None:
    from quant_bot.engine.runner import PortfolioRunner

    root = project_root()
    cfg = load_bot_config(args.config)
    env = load_env_settings()
    venue = args.venue or env.bot_venue
    mode = args.mode or env.bot_mode
    runner = PortfolioRunner(
        config=cfg,
        env=env,
        venue=venue,
        mode=mode,
        root_dir=root,
        confirm_live=args.confirm_live,
    )
    result = runner.run_loop(once=args.once)
    if args.once:
        print(json.dumps(result, indent=2))


def _cmd_watchdog(args: argparse.Namespace) -> None:
    # Strictly zero-pandas lightweight import path
    from quant_bot.engine.watchdog import WatchdogDaemon

    root = project_root()
    cfg = load_bot_config(args.config)
    env = load_env_settings()
    venue = args.venue or env.bot_venue
    mode = args.mode or env.bot_mode
    wd = WatchdogDaemon(config=cfg, env=env, venue=venue, mode=mode, root_dir=root)
    result = wd.run_loop(once=args.once)
    if args.once:
        print(json.dumps(result, indent=2))


def _cmd_review(args: argparse.Namespace) -> None:
    from quant_bot.reporting.review import generate_review_report

    root = project_root()
    env = load_env_settings()
    venue = args.venue or env.bot_venue
    mode = args.mode or env.bot_mode
    tag = f"{venue}_{mode}" if mode != "paper" else "paper"

    summary = generate_review_report(
        jsonl_path=root / "state" / f"public_metrics_{tag}.jsonl",
        heartbeat_path=root / "state" / f"heartbeat_{tag}.json",
        days=args.days,
    )
    if args.format == "json":
        print(json.dumps(summary.to_dict(), indent=2))
    else:
        md = summary.to_markdown()
        print(md)
        if args.save:
            reports_dir = root / "reports"
            reports_dir.mkdir(parents=True, exist_ok=True)
            out_path = reports_dir / f"review_{tag}_{args.days}d.md"
            out_path.write_text(md + "\n", encoding="utf-8")
            print(f"\nSaved review report to {out_path}")


def _cmd_export_metrics(args: argparse.Namespace) -> None:
    from integrations.publisher.static_site import StaticMetricsPublisher

    root = project_root()
    env = load_env_settings()
    venue = args.venue or env.bot_venue
    mode = args.mode or env.bot_mode
    tag = f"{venue}_{mode}" if mode != "paper" else "paper"

    src_json = root / "state" / f"public_metrics_{tag}.json"
    if not src_json.exists():
        raise FileNotFoundError(
            f"No local snapshot found at {src_json}. Check the source mode and state directory."
        )
    with src_json.open("r", encoding="utf-8") as f:
        payload = json.load(f)

    out_path = Path(
        args.output
        or env.public_metrics_output_path
        or (root / "state" / f"export_{tag}.json")
    )
    repo_dir = Path(env.public_metrics_repo_dir) if env.public_metrics_repo_dir else None
    pub = StaticMetricsPublisher(
        output_path=out_path,
        git_repo_dir=repo_dir,
        git_branch=env.public_metrics_git_branch,
    )
    written = pub.publish(payload, push_git=args.push)
    print(f"Exported sanitized public metrics to {written}")


def _cmd_telegram_test(_args: argparse.Namespace) -> None:
    from integrations.telegram.bot import TelegramBot

    env = load_env_settings()
    bot = TelegramBot(
        bot_token=env.telegram_bot_token,
        chat_id=env.telegram_chat_id,
        prefix=f"QB-{env.bot_venue}-{env.bot_mode}",
    )
    if not bot.enabled:
        raise ValueError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set in .env.")
    if not bot.send(f"Quant Bot v{__version__} Telegram test succeeded."):
        raise RuntimeError("Failed to deliver Telegram message.")
    print("Telegram test message sent successfully.")


def _cmd_status(args: argparse.Namespace) -> None:
    from quant_bot.adapters.binance import BinanceFuturesClient
    from quant_bot.adapters.hyperliquid import HyperliquidGateway
    from quant_bot.adapters.market_data import BinanceMarketData
    from quant_bot.adapters.paper import PaperBroker

    root = project_root()
    cfg = load_bot_config(args.config)
    env = load_env_settings()
    venue = args.venue or env.bot_venue
    mode = args.mode or env.bot_mode
    tag = f"{venue}_{mode}" if mode != "paper" else "paper"
    hb_path = root / "state" / f"heartbeat_{tag}.json"
    hb_info = json.loads(hb_path.read_text(encoding="utf-8")) if hb_path.exists() else None

    if mode != "paper" and venue == "hyperliquid":
        hl_url = env.hyperliquid_testnet_url if mode == "testnet" else env.hyperliquid_live_url
        with HyperliquidGateway(account_address=env.hyperliquid_account_address, base_url=hl_url) as gw:
            eq, avail = gw.get_balances()
            positions = gw.get_open_positions()
        print(
            json.dumps(
                {
                    "version": __version__,
                    "venue": "hyperliquid",
                    "mode": mode,
                    "total_equity_usdc": round(eq, 4),
                    "available_usdc": round(avail, 4),
                    "open_positions": positions,
                    "heartbeat": hb_info,
                },
                indent=2,
            )
        )
        return

    if mode == "testnet" and venue == "binance":
        if not env.testnet_api_key or not env.testnet_api_secret:
            raise ValueError("BINANCE_TESTNET_API_KEY and BINANCE_TESTNET_API_SECRET required in .env.")
        with BinanceFuturesClient(
            api_key=env.testnet_api_key,
            api_secret=env.testnet_api_secret,
            base_url=env.testnet_base_url,
        ) as client:
            wallet, avail = client.get_usdt_wallet_light()
            positions = client.get_open_positions()
            total_eq = wallet + sum(float(p.get("unrealized_pnl", 0.0)) for p in positions.values())
        print(
            json.dumps(
                {
                    "version": __version__,
                    "venue": "binance",
                    "mode": "testnet",
                    "total_margin_balance_usdt": round(total_eq, 4),
                    "available_balance_usdt": round(avail, 4),
                    "open_positions": positions,
                    "heartbeat": hb_info,
                },
                indent=2,
            )
        )
        return

    broker = PaperBroker(
        config=cfg,
        state_path=root / "state" / "paper_state.json",
        trades_csv_path=root / "logs" / "paper_trades.csv",
    )
    market_url = env.market_data_base_url or env.live_base_url
    prices: dict[str, float] = {}
    try:
        with BinanceMarketData(base_url=market_url) as market:
            prices = market.fetch_mark_prices(cfg.symbols)
    except Exception:
        pass
    out = broker.summary(prices)
    out["version"] = __version__
    if hb_info:
        out["heartbeat"] = hb_info
    print(json.dumps(out, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="quant-bot",
        description=f"Quant Bot v{__version__} — All-Weather Capital-Tiered Perpetual Futures System",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Path to strategy JSON config (default: config/strategy.json)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_fetch = sub.add_parser("fetch-data", help="Download historical Binance klines & funding rates")
    p_fetch.add_argument("--days", type=int, default=1460, help="Lookback days (default: 1460 = 4y)")
    p_fetch.set_defaults(func=_cmd_fetch_data)

    p_bt = sub.add_parser("backtest", help="Run 4-year All-Weather Capital-Tiered Audit")
    p_bt.add_argument(
        "--taker",
        action="store_true",
        help="Use conservative Taker (5bp fee + 5bp slip) model instead of Maker-First (2bp)",
    )
    p_bt.add_argument(
        "--save-summary",
        action="store_true",
        help="Write reports/backtest_summary.json",
    )
    p_bt.set_defaults(func=_cmd_backtest)

    p_run = sub.add_parser("run", help="Run All-Weather Capital-Tiered Portfolio Engine")
    p_run.add_argument("--venue", choices=["binance", "hyperliquid"], default=None)
    p_run.add_argument("--mode", choices=["paper", "testnet", "live"], default=None)
    p_run.add_argument("--once", action="store_true")
    p_run.add_argument("--confirm-live", action="store_true")
    p_run.set_defaults(func=_cmd_run)

    p_wd = sub.add_parser("watchdog", help="Run zero-pandas independent Risk & Heartbeat Watchdog")
    p_wd.add_argument("--venue", choices=["binance", "hyperliquid"], default=None)
    p_wd.add_argument("--mode", choices=["paper", "testnet", "live"], default=None)
    p_wd.add_argument("--once", action="store_true")
    p_wd.set_defaults(func=_cmd_watchdog)

    p_rev = sub.add_parser("review", help="Generate periodic live performance review vs BTC")
    p_rev.add_argument("--venue", choices=["binance", "hyperliquid"], default=None)
    p_rev.add_argument("--mode", choices=["paper", "testnet", "live"], default=None)
    p_rev.add_argument("--days", type=int, default=7, help="Lookback window in days (default: 7)")
    p_rev.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p_rev.add_argument("--save", action="store_true", help="Write report into reports/")
    p_rev.set_defaults(func=_cmd_review)

    p_exp = sub.add_parser("export-metrics", help="Export a local, undelayed snapshot for inspection")
    p_exp.add_argument("--venue", choices=["binance", "hyperliquid"], default=None)
    p_exp.add_argument("--mode", choices=["paper", "testnet", "live"], default=None)
    p_exp.add_argument("--output", default=None, help="Target JSON path")
    p_exp.add_argument("--push", action="store_true", help="Disabled. Use integrations.publisher.delayed instead")
    p_exp.set_defaults(func=_cmd_export_metrics)

    p_tg = sub.add_parser("telegram-test", help="Send a test Telegram message using .env settings")
    p_tg.set_defaults(func=_cmd_telegram_test)

    p_status = sub.add_parser("status", help="Show account summary and latest heartbeat")
    p_status.add_argument("--venue", choices=["binance", "hyperliquid"], default=None)
    p_status.add_argument("--mode", choices=["paper", "testnet", "live"], default=None)
    p_status.set_defaults(func=_cmd_status)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
