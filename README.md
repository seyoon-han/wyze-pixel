# Wyze to Pixel Sync

This project pulls recent Wyze event clips, archives them on Mac, and pushes them to a connected Android phone over ADB so Google Photos can auto-backup them.

## What it does

- Authenticates with Wyze using API key + account credentials.
- Polls Wyze events in the window (default: all event types).
- Optional category filter is available with `SYNC_ALL_EVENTS=false` + `SYNC_CATEGORIES`.
- Downloads event video clips to local archive storage.
- Default poll window is the last 7 days on every run (`INITIAL_LOOKBACK_MINUTES=10080`, `ALWAYS_LOOKBACK_WINDOW=true`).
- Skips clips already present in local archive folder (event ID based).
- If an existing archived clip looks like low-FPS preview (for example 3s/1fps), it is auto re-downloaded.
- If a clip is already in local archive but missing on phone, it is pushed to phone without re-downloading.
- Deletes local archive clips older than 7 days (`ARCHIVE_RETENTION_DAYS=7`).
- Uses local archive files as dedupe source of truth; DB keeps run history/status.
- Pushes clips to phone folder with `adb push`.
- Prunes old clips from phone folder by age/size limits.
- Optional: restarts Google Photos app after successful push run to trigger faster media pickup.

## Requirements

- macOS with Python 3.10+
- Node.js/npm (`npx`) for Playwright CLI token capture helper
- `ffmpeg` in `PATH` (required for full-quality event clip download)
- Wyze API Key (`WYZE_KEY_ID`, `WYZE_API_KEY`)
- Pixel phone connected by USB with:
- USB debugging enabled
- ADB authorization accepted
- Google Photos backup enabled on phone
- `adb` installed and in `PATH`

Install Android platform-tools on macOS if needed:

```bash
brew install android-platform-tools ffmpeg
```

## Setup

1. Create virtualenv and install dependencies:

```bash
cd /Users/shan/G1-wyze
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

2. Create env file:

```bash
cp .env.example .env
```

3. Fill `.env` with your Wyze credentials and key values.

If you do not want to store password/API key in `.env`, you can leave them empty and use `--interactive-login` to type them at runtime.
After a successful run, credentials are cached to `/Users/shan/G1-wyze/data/credentials.json` and reused automatically.

4. (Optional) Capture `WEB_APP_TOKEN` from a real my.wyze.com login (fallback path only):

```bash
python wyze_web_token_capture.py --env-file .env
```

This opens a headed browser window. Log in normally, then the script stores:
- `data/web_session.json` (web cookies + token, mode `600`)
- `WEB_APP_TOKEN` and `WEB_SESSION_PATH` in `.env`

5. Confirm ADB sees your phone:

```bash
adb devices
```

## Run once

```bash
cd /Users/shan/G1-wyze
source .venv/bin/activate
python wyze_pixel_sync.py --env-file .env
```

Download-only test without phone/ADB:

```bash
python wyze_pixel_sync.py --env-file .env --no-adb --interactive-login --log-level INFO
```

If this returns `Fetched 0 events`, force a wider first query window:

```bash
python wyze_pixel_sync.py --env-file .env --no-adb --interactive-login --log-level INFO --force-lookback-minutes 10080
```

`10080` means 7 days.

If you prefer incremental polling instead of always scanning 7 days:
- set `ALWAYS_LOOKBACK_WINDOW=false`
- then the app uses DB cursor (`last_poll_end`) + `OVERLAP_MINUTES`
- you can still force full lookback with `--ignore-state` or `--force-lookback-minutes`

If needed, use a custom credential cache path:

```bash
python wyze_pixel_sync.py --env-file .env --credentials-file /custom/path/credentials.json
```

If event downloads fail with HTTP `401` from `prod-sight-safe-auth.wyze.com`, run token capture again (fallback direct-file path):

```bash
python wyze_web_token_capture.py --env-file .env
```

Dry run mode:

```bash
python wyze_pixel_sync.py --env-file .env --dry-run --log-level DEBUG
```

Run continuous loop (simple one-command runner):

```bash
cd /Users/shan/G1-wyze
./run_sync_loop.sh --no-adb
```

Default loop timing:
- successful run: next run after `10 minutes + 1 minute`
- failed run: retry after `10 minutes`

You can override timing with env vars:

```bash
CHECK_INTERVAL_SECONDS=600 SUCCESS_DELAY_SECONDS=60 ./run_sync_loop.sh --no-adb
```

Weekly account backfill (all clips, 7-day windows, no delay between windows):

```bash
cd /Users/shan/G1-wyze
./run_backfill_weekly.sh
```

Notes:
- Resume cursor is saved in `data/backfill_weekly_state.json`.
- Reset and restart from "now":

```bash
./run_backfill_weekly.sh --reset-state
```

Optional: restore 10-minute gap

```bash
BACKFILL_SLEEP_SECONDS=600 ./run_backfill_weekly.sh
```

## Move to another Mac (portable package)

Create a transfer package from this Mac:

```bash
cd /Users/shan/G1-wyze
./package_for_transfer.sh
```

Default package behavior:
- Includes local settings and runtime state (`.env`, `data/credentials.json`, `data/session.json`, `data/web_session.json`, DB state).
- Excludes `data/archive` clips to keep package size small.

Optional flags:

```bash
# Include archived clips too (large file)
./package_for_transfer.sh --include-archive

# Remove secrets for safer sharing
./package_for_transfer.sh --without-secrets
```

On target Mac:

```bash
tar -xzf g1-wyze-mac-portable-*.tar.gz
cd g1-wyze-mac-portable-*
./setup_mac.sh
```

## Run every 5 minutes with launchd

1. Create log directory:

```bash
mkdir -p /Users/shan/G1-wyze/logs
```

2. Copy plist and load it:

```bash
cp /Users/shan/G1-wyze/com.shan.wyze-pixel-sync.plist.example ~/Library/LaunchAgents/com.shan.wyze-pixel-sync.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.shan.wyze-pixel-sync.plist
launchctl enable gui/$(id -u)/com.shan.wyze-pixel-sync
launchctl kickstart -k gui/$(id -u)/com.shan.wyze-pixel-sync
```

3. Check logs:

```bash
tail -f /Users/shan/G1-wyze/logs/sync.out.log /Users/shan/G1-wyze/logs/sync.err.log
```

Unload if needed:

```bash
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.shan.wyze-pixel-sync.plist
```

## Notes

- This script stores event processing history/status in `data/state.sqlite3`.
- Credential cache is stored in `data/credentials.json` (permission `600`).
- Web session cache is stored in `data/web_session.json` (permission `600`).
- Event pagination is controlled by `MAX_PAGES_PER_RUN` and `MAX_EVENTS_PER_RUN` (`0` means unlimited).
- Full-quality clips are downloaded via KVS replay API + `ffmpeg` when `ENABLE_KVS_REPLAY=true`.
- `ALLOW_PREVIEW_FALLBACK=false` (default) blocks direct `_13_3_0` preview URL fallback to prevent low-quality clips.
- `API_MIN_INTERVAL_SECONDS=1.0` enforces a minimum delay between outbound Wyze API/file requests to reduce rate-limit risk.
- MP4 metadata tags (`title`, `artist`, `comment`, etc.) are embedded when `EMBED_VIDEO_METADATA=true`.
- Phone pruning applies only to files named with prefix `wyze_`.
- On each run, `AUTO_REFRESH_WEB_TOKEN=true` attempts to refresh web token from saved web cookies.
- Set `RESTART_PHOTOS_AFTER_PUSH=true` to force-stop and relaunch Photos (`PHOTOS_APP_PACKAGE`) after a successful push run.
