#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

OUTPUT_DIR="${OUTPUT_DIR:-dist}"
PACKAGE_NAME=""
INCLUDE_ARCHIVE=0
INCLUDE_SECRETS=1

usage() {
  cat <<'EOF'
Usage: ./package_for_transfer.sh [options]

Options:
  --name <name>        Package folder/archive name.
  --output-dir <dir>   Output directory (default: dist).
  --include-archive    Include data/archive clips (can be large).
  --without-secrets    Exclude .env and credential/session files.
  -h, --help           Show this help.

Default behavior:
  - Includes local runtime settings (.env + data/session files + DB state)
  - Excludes data/archive clips
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --name)
      PACKAGE_NAME="${2:-}"
      shift 2
      ;;
    --output-dir)
      OUTPUT_DIR="${2:-}"
      shift 2
      ;;
    --include-archive)
      INCLUDE_ARCHIVE=1
      shift
      ;;
    --without-secrets)
      INCLUDE_SECRETS=0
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

timestamp="$(date '+%Y%m%d-%H%M%S')"
if [[ -z "$PACKAGE_NAME" ]]; then
  PACKAGE_NAME="g1-wyze-mac-portable-${timestamp}"
fi

STAGING_BASE="$(mktemp -d "${TMPDIR:-/tmp}/g1wyze_pkg.XXXXXX")"
PKG_ROOT="${STAGING_BASE}/${PACKAGE_NAME}"

cleanup() {
  rm -rf "$STAGING_BASE"
}
trap cleanup EXIT

mkdir -p "$PKG_ROOT"

copy_path() {
  local src="$1"
  local dst="$PKG_ROOT/$1"
  if [[ ! -e "$src" ]]; then
    return 0
  fi
  mkdir -p "$(dirname "$dst")"
  cp -R "$src" "$dst"
}

base_paths=(
  "README.md"
  ".env.example"
  "requirements.txt"
  "wyze_pixel_sync.py"
  "wyze_backfill_weekly.py"
  "wyze_web_token_capture.py"
  "run_sync_loop.sh"
  "run_backfill_weekly.sh"
  "setup_mac.sh"
  "package_for_transfer.sh"
  "com.shan.wyze-pixel-sync.plist.example"
)

for path in "${base_paths[@]}"; do
  copy_path "$path"
done

mkdir -p "$PKG_ROOT/data" "$PKG_ROOT/logs" "$PKG_ROOT/output" "$PKG_ROOT/tmp"

state_paths=(
  "data/state.sqlite3"
  "data/backfill_weekly_state.json"
)

for path in "${state_paths[@]}"; do
  copy_path "$path"
done

if [[ "$INCLUDE_SECRETS" -eq 1 ]]; then
  secret_paths=(
    ".env"
    "data/credentials.json"
    "data/session.json"
    "data/web_session.json"
  )
  for path in "${secret_paths[@]}"; do
    copy_path "$path"
  done
fi

if [[ "$INCLUDE_ARCHIVE" -eq 1 ]]; then
  copy_path "data/archive"
fi

if [[ -f "$PKG_ROOT/setup_mac.sh" ]]; then
  chmod +x "$PKG_ROOT/setup_mac.sh"
fi
if [[ -f "$PKG_ROOT/run_sync_loop.sh" ]]; then
  chmod +x "$PKG_ROOT/run_sync_loop.sh"
fi
if [[ -f "$PKG_ROOT/run_backfill_weekly.sh" ]]; then
  chmod +x "$PKG_ROOT/run_backfill_weekly.sh"
fi

for path in "$PKG_ROOT/.env" "$PKG_ROOT/data/credentials.json" "$PKG_ROOT/data/session.json" "$PKG_ROOT/data/web_session.json"; do
  if [[ -f "$path" ]]; then
    chmod 600 "$path" || true
  fi
done

cat > "$PKG_ROOT/PACKAGE_INFO.txt" <<EOF
Package: $PACKAGE_NAME
Created: $(date '+%Y-%m-%d %H:%M:%S %z')
Includes secrets: $([[ "$INCLUDE_SECRETS" -eq 1 ]] && echo "yes" || echo "no")
Includes archive clips: $([[ "$INCLUDE_ARCHIVE" -eq 1 ]] && echo "yes" || echo "no")

Setup on target Mac:
  cd $PACKAGE_NAME
  ./setup_mac.sh

Run once:
  source .venv/bin/activate
  python wyze_pixel_sync.py --env-file .env
EOF

mkdir -p "$OUTPUT_DIR"
if [[ "$OUTPUT_DIR" = /* ]]; then
  output_dir_abs="$OUTPUT_DIR"
else
  output_dir_abs="$SCRIPT_DIR/$OUTPUT_DIR"
fi
mkdir -p "$output_dir_abs"
tar_path="$output_dir_abs/${PACKAGE_NAME}.tar.gz"
(cd "$STAGING_BASE" && tar -czf "$tar_path" "$PACKAGE_NAME")

echo "Created package: $tar_path"
echo "Next step on target Mac:"
echo "  tar -xzf $(basename "$tar_path")"
echo "  cd $PACKAGE_NAME"
echo "  ./setup_mac.sh"
