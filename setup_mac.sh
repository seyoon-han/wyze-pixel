#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

PYTHON_BIN="${PYTHON_BIN:-python3}"
VENV_DIR="${VENV_DIR:-.venv}"
INSTALL_HOMEBREW_DEPS=0

usage() {
  cat <<'EOF'
Usage: ./setup_mac.sh [--install-homebrew-deps]

Options:
  --install-homebrew-deps  Install missing ffmpeg/adb using Homebrew.
  -h, --help               Show this help.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --install-homebrew-deps)
      INSTALL_HOMEBREW_DEPS=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      usage
      exit 2
      ;;
  esac
done

if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "Missing Python: $PYTHON_BIN" >&2
  exit 1
fi

if [[ ! -d "$VENV_DIR" ]]; then
  "$PYTHON_BIN" -m venv "$VENV_DIR"
fi

# shellcheck disable=SC1091
source "$VENV_DIR/bin/activate"

python -m pip install --upgrade pip
python -m pip install -r requirements.txt

mkdir -p data data/archive logs output tmp

for path in .env data/credentials.json data/session.json data/web_session.json data/backfill_weekly_state.json; do
  if [[ -f "$path" ]]; then
    chmod 600 "$path" || true
  fi
done

chmod +x run_sync_loop.sh run_backfill_weekly.sh || true

if [[ "$INSTALL_HOMEBREW_DEPS" -eq 1 ]]; then
  if ! command -v brew >/dev/null 2>&1; then
    echo "Homebrew is not installed; cannot auto-install ffmpeg/adb." >&2
    exit 1
  fi

  missing_formulae=()
  if ! command -v ffmpeg >/dev/null 2>&1; then
    missing_formulae+=("ffmpeg")
  fi
  if ! command -v adb >/dev/null 2>&1; then
    missing_formulae+=("android-platform-tools")
  fi
  if [[ ${#missing_formulae[@]} -gt 0 ]]; then
    brew install "${missing_formulae[@]}"
  fi
fi

python -m py_compile wyze_pixel_sync.py wyze_backfill_weekly.py wyze_web_token_capture.py

echo "Setup complete."
echo "Quick start:"
echo "  source .venv/bin/activate"
echo "  python wyze_pixel_sync.py --env-file .env"
