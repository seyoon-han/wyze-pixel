#!/usr/bin/env bash
set -u -o pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

ENV_FILE="${ENV_FILE:-.env}"
LOG_LEVEL="${LOG_LEVEL:-INFO}"
CHECK_INTERVAL_SECONDS="${CHECK_INTERVAL_SECONDS:-600}"   # 10 minutes
SUCCESS_DELAY_SECONDS="${SUCCESS_DELAY_SECONDS:-60}"      # +1 minute after successful run

if [[ -f ".venv/bin/python3" ]]; then
  PYTHON=".venv/bin/python3"
elif [[ -f ".venv/bin/python" ]]; then
  PYTHON=".venv/bin/python"
else
  PYTHON="python3"
fi

echo "Starting wyze sync loop (interval=${CHECK_INTERVAL_SECONDS}s, success_delay=${SUCCESS_DELAY_SECONDS}s, python=${PYTHON})"
echo "Env file: ${ENV_FILE}"

while true; do
  started_at="$(date '+%Y-%m-%d %H:%M:%S')"
  echo "[${started_at}] Running wyze sync..."

  "${PYTHON}" -u "wyze_pixel_sync.py" --env-file "${ENV_FILE}" --log-level "${LOG_LEVEL}" "$@"
  rc=$?

  ended_at="$(date '+%Y-%m-%d %H:%M:%S')"
  if [[ $rc -eq 0 ]]; then
    sleep_for=$((CHECK_INTERVAL_SECONDS + SUCCESS_DELAY_SECONDS))
    echo "[${ended_at}] Sync finished successfully. Next run in ${sleep_for}s."
  else
    sleep_for=${CHECK_INTERVAL_SECONDS}
    echo "[${ended_at}] Sync finished with rc=${rc}. Retrying in ${sleep_for}s."
  fi

  sleep "${sleep_for}"
done

