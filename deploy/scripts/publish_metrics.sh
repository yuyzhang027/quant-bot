#!/usr/bin/env bash
set -euo pipefail

# Push-only sanitized dashboard metrics export helper.
# Uses QUANT_BOT_ROOT (or repo root) and exports allowlisted JSON via `quant-bot export-metrics`.

ROOT_DIR="${QUANT_BOT_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
cd "$ROOT_DIR"

exec quant-bot export-metrics "$@"
