# Quant Bot (`v0.1.0`)

An open-source, deterministic **All-Weather Capital-Tiered Quantitative Trading System** starting from a `$100` seed fund, with AI-assisted research & code iteration, strict execution determinism, two-way Telegram operations, and a sanitized push-only public dashboard.

> **Disclaimer**: This repository is published for quantitative engineering research and educational transparency. It is **not** financial advice. Perpetual futures carry high risk of loss.

---

## Architecture (Layered Top-Down)

```text
quant-bot/
├── core/                  # Deterministic trading kernel (Python package `quant_bot`)
│   └── quant_bot/
│       ├── core/          # Config models & core domain types
│       ├── strategy/      # Pure signal engines (CTA TSMOM, XSMOM, Funding Carry)
│       ├── portfolio/     # Capital tiers (SMALL/MEDIUM/LARGE), netting & hard risk
│       ├── adapters/      # Exchange adapters (Binance, Hyperliquid, Paper simulator)
│       ├── engine/        # Portfolio runner, Maker chase executor, zero-pandas Watchdog
│       ├── backtest/      # 4-year multi-regime backtester, metrics & drift audit
│       └── reporting/     # Allowlist-sanitized metrics exporter & periodic review report
├── dashboard/             # Zero-backend static public web dashboard (GitHub/Cloudflare Pages)
├── integrations/          # Decoupled channels (two-way Telegram bot + static site publisher)
├── config/                # Frozen strategy parameters & version iteration changelog
├── deploy/                # Production Dockerfile, dual-container Compose & systemd templates
└── tests/                 # Layered unit & security-sanitization test suite
```

### Design Principles
- **Deterministic Execution Only**: All trading signals, sizing, netting, and stops run strictly in deterministic Python code. LLMs/Agents are used solely for offline research, coding, testing, and periodic performance review.
- **Capital-Tiered Adaptive Risk**:
  - `SMALL (< $500)`: Growth/trial profile (`60% TSMOM / 40% XSMOM / 0% Carry`, `1.30x` scale, `35%` DD kill-switch).
  - `MEDIUM ($500 – $3,000)`: Balanced Risk-Parity (`55% / 30% / 15%`, `1.00x` scale, `25%` DD kill-switch).
  - `LARGE (>= $3,000)`: Wealth-preservation profile (`35% / 20% / 45%`, `0.80x` scale, `16%` DD kill-switch).
- **Fault-Isolated Watchdog**: Runs in a separate lightweight container (zero `pandas`/`numpy`) to independently audit exchange-side protective `STOP_MARKET` orders and heartbeat freshness.
- **Push-Only Public Visualization**: The public dashboard never connects to the trading host. The runner emits an allowlist-filtered JSON snapshot (`meta`, `summary`, `execution_quality`, `allocation`, `series`, `changelog`) with automated assertions rejecting secrets, host IPs, account IDs, order IDs, or liquidation prices.

---

## Quick Start

### 1. Local Development & Tests
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pytest -q
```

### 2. Run 4-Year Backtest Audit
```bash
quant-bot fetch-data --days 1460
quant-bot backtest --save-summary
```

### 3. Run in Docker (Recommended for 2GB+ Hosts)
```bash
cp .env.example .env && chmod 600 .env
# Edit .env with your mode (`paper` / `testnet` / `live`) and optional Telegram credentials
docker compose -f deploy/docker-compose.yml up -d --build
```

### 4. Periodic Review & Public Dashboard Preview
```bash
# Generate 7-day Markdown review comparing Strategy vs BTC Buy-and-Hold
quant-bot review --days 7 --save

# Export sanitized live snapshot to dashboard/data/live_metrics.json
quant-bot export-metrics

# Preview static dashboard locally
python3 -m http.server 8080 --directory dashboard
```

---

## Two-Way Telegram Commands

When `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are set in `.env`, the runner accepts commands exclusively from the allowlisted `TELEGRAM_CHAT_ID`:

- `/status` — Live equity, return %, drawdown, capital tier, stop coverage, pause state
- `/positions` — Current open positions and unrealized PnL
- `/review` — 7-day performance review vs BTC Buy-and-Hold
- `/pause` / `/resume` — Pause or resume new entries while keeping existing exchange stop orders active
- `/health` — Version, venue/mode, and kill-switch status
