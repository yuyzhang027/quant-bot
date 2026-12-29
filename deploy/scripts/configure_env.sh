#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_FILE="$ROOT_DIR/.env"

echo "=== Quant Bot v0.1.0 Local .env Setup ==="
read -rp "Venue [binance/hyperliquid] (default: binance): " VENUE
VENUE="${VENUE:-binance}"

read -rp "Mode [paper/testnet/live] (default: paper): " MODE
MODE="${MODE:-paper}"

read -rp "Binance Testnet API Key (optional): " TEST_KEY
read -rsp "Binance Testnet API Secret (optional): " TEST_SECRET
echo
read -rp "Telegram Bot Token (optional): " TG_TOKEN
read -rp "Telegram Chat ID (optional): " TG_CHAT

cat > "$ENV_FILE" <<EOF
BOT_VENUE=$VENUE
BOT_MODE=$MODE
MARKET_DATA_BASE_URL=
BINANCE_TESTNET_API_KEY=$TEST_KEY
BINANCE_TESTNET_API_SECRET=$TEST_SECRET
BINANCE_TESTNET_BASE_URL=https://testnet.binancefuture.com
BINANCE_LIVE_API_KEY=
BINANCE_LIVE_API_SECRET=
BINANCE_LIVE_BASE_URL=https://fapi.binance.com
HYPERLIQUID_ACCOUNT_ADDRESS=
HYPERLIQUID_AGENT_PRIVATE_KEY=
HYPERLIQUID_TESTNET_URL=https://api.hyperliquid-testnet.xyz
HYPERLIQUID_LIVE_URL=https://api.hyperliquid.xyz
ALLOW_LIVE_TRADING=false
TELEGRAM_BOT_TOKEN=$TG_TOKEN
TELEGRAM_CHAT_ID=$TG_CHAT
TELEGRAM_ENABLE_COMMANDS=true
PUBLIC_METRICS_OUTPUT_PATH=
PUBLIC_METRICS_REPO_DIR=
PUBLIC_METRICS_GIT_BRANCH=main
EOF

chmod 600 "$ENV_FILE"
echo "Wrote $ENV_FILE with permissions 600."
