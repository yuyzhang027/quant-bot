#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
export PYTHONPATH="$PWD/core:$PWD"
export GIT_TERMINAL_PROMPT=0
exec "${PYTHON:-python3}" -m integrations.publisher.pages "$@"
