#!/usr/bin/env bash
set -u -o pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

ENV_FILE="${ENV_FILE:-.env}"
LOG_LEVEL="${LOG_LEVEL:-INFO}"
BACKFILL_SLEEP_SECONDS="${BACKFILL_SLEEP_SECONDS:-0}"

if [[ -f ".venv/bin/activate" ]]; then
  # shellcheck disable=SC1091
  source ".venv/bin/activate"
fi

python "wyze_backfill_weekly.py" \
  --env-file "${ENV_FILE}" \
  --log-level "${LOG_LEVEL}" \
  --sleep-seconds "${BACKFILL_SLEEP_SECONDS}" \
  "$@"
