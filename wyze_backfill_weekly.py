#!/usr/bin/env python3
"""Backfill Wyze clips in weekly windows with pause between runs."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional


DEFAULT_ENV_FILE = ".env"
DEFAULT_STATE_FILE = "data/backfill_weekly_state.json"
DEFAULT_MIN_DATE = "2010-01-01T00:00:00"
FETCH_RE = re.compile(r"Fetched\s+(\d+)\s+events\.")
DONE_RE = re.compile(r"Done\.\s+processed=(\d+)\s+skipped=(\d+)\s+failed=(\d+)")
KVS_DOWNLOAD_RE = re.compile(r"Downloading event .+ via KVS replay")
DIRECT_DOWNLOAD_RE = re.compile(r"Downloading event .+ \(url \d+/\d+")
ROUTE_SUMMARY_RE = re.compile(r"Route summary:\s+(.+)")


@dataclass
class SyncResult:
    returncode: int
    fetched: Optional[int]
    processed: Optional[int]
    skipped: Optional[int]
    failed: Optional[int]
    duration_seconds: float
    output_lines: int
    kvs_downloads: int
    direct_downloads: int
    kvs_failures: int
    route_summary: Optional[str]


def parse_iso_datetime(value: str, *, field_name: str) -> datetime:
    text = (value or "").strip()
    if not text:
        raise RuntimeError(f"{field_name} must not be empty.")
    normalized = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise RuntimeError(f"{field_name} must be ISO-8601 datetime: {value}") from exc
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def fmt_iso(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def resolve_path(base_dir: Path, raw_path: str) -> Path:
    path = Path(raw_path).expanduser()
    if path.is_absolute():
        return path
    return base_dir / path


def parse_state_int(value: object, *, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    text = str(value).strip()
    if not text:
        return default
    try:
        return int(float(text))
    except ValueError:
        return default


def load_state(path: Path) -> dict:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise RuntimeError(f"State file must contain a JSON object: {path}")
    return data


def save_state(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.chmod(path, 0o600)


def run_sync_window(
    *,
    project_dir: Path,
    python_bin: str,
    env_file: str,
    begin: datetime,
    end: datetime,
    log_level: str,
    no_adb: bool,
    dry_run: bool,
) -> SyncResult:
    started = time.monotonic()
    command = [
        python_bin,
        "-u",
        "wyze_pixel_sync.py",
        "--env-file",
        env_file,
        "--log-level",
        log_level,
        "--force-begin",
        fmt_iso(begin),
        "--force-end",
        fmt_iso(end),
    ]
    if no_adb:
        command.append("--no-adb")
    if dry_run:
        command.append("--dry-run")

    logging.info("Running weekly window: %s -> %s", fmt_iso(begin), fmt_iso(end))
    logging.info("Child command: %s", " ".join(command))
    process = subprocess.Popen(
        command,
        cwd=project_dir,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    fetched = None
    processed = None
    skipped = None
    failed = None
    output_lines = 0
    kvs_downloads = 0
    direct_downloads = 0
    kvs_failures = 0
    route_summary: Optional[str] = None
    try:
        if process.stdout is not None:
            for line in process.stdout:
                print(line, end="")
                output_lines += 1
                match_fetched = FETCH_RE.search(line)
                if match_fetched:
                    fetched = int(match_fetched.group(1))
                match_done = DONE_RE.search(line)
                if match_done:
                    processed = int(match_done.group(1))
                    skipped = int(match_done.group(2))
                    failed = int(match_done.group(3))
                if KVS_DOWNLOAD_RE.search(line):
                    kvs_downloads += 1
                if DIRECT_DOWNLOAD_RE.search(line):
                    direct_downloads += 1
                if "KVS replay path failed for event" in line:
                    kvs_failures += 1
                match_route = ROUTE_SUMMARY_RE.search(line)
                if match_route:
                    route_summary = match_route.group(1).strip()
        returncode = process.wait()
    except KeyboardInterrupt:
        logging.warning("Interrupted. Stopping child sync process...")
        try:
            process.terminate()
            process.wait(timeout=5)
        except Exception:  # noqa: BLE001
            process.kill()
        raise

    duration_seconds = time.monotonic() - started
    logging.info(
        "Child sync exited rc=%s duration=%.1fs output_lines=%s kvs_downloads=%s direct_downloads=%s kvs_failures=%s",
        returncode,
        duration_seconds,
        output_lines,
        kvs_downloads,
        direct_downloads,
        kvs_failures,
    )

    return SyncResult(
        returncode=returncode,
        fetched=fetched,
        processed=processed,
        skipped=skipped,
        failed=failed,
        duration_seconds=duration_seconds,
        output_lines=output_lines,
        kvs_downloads=kvs_downloads,
        direct_downloads=direct_downloads,
        kvs_failures=kvs_failures,
        route_summary=route_summary,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", default=DEFAULT_ENV_FILE, help="Path to .env file.")
    parser.add_argument("--state-file", default=DEFAULT_STATE_FILE, help="Backfill state JSON path.")
    parser.add_argument("--window-days", type=int, default=7, help="Days per window (default: 7).")
    parser.add_argument("--sleep-seconds", type=int, default=0, help="Pause between windows (default: 0).")
    parser.add_argument("--min-date", default=DEFAULT_MIN_DATE, help="Stop when begin reaches this datetime.")
    parser.add_argument("--start-end", default=None, help="Override start end-time for first window (ISO-8601).")
    parser.add_argument(
        "--max-empty-windows",
        type=int,
        default=8,
        help="Stop after N consecutive windows with zero fetched events (0 disables).",
    )
    parser.add_argument("--max-windows", type=int, default=0, help="Run at most N windows (0 = unlimited).")
    parser.add_argument(
        "--python-bin",
        default=None,
        help="Python binary to invoke sync script (default: .venv/bin/python if present).",
    )
    parser.add_argument("--log-level", default="INFO", help="DEBUG, INFO, WARNING, ERROR")
    parser.add_argument("--no-adb", action="store_true", help="Disable ADB push in child runs.")
    parser.add_argument("--dry-run", action="store_true", help="Pass --dry-run to child runs.")
    parser.add_argument("--reset-state", action="store_true", help="Delete previous state before starting.")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    run_started = time.monotonic()
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    if args.window_days < 1:
        raise RuntimeError("--window-days must be >= 1")
    if args.sleep_seconds < 0:
        raise RuntimeError("--sleep-seconds must be >= 0")
    if args.max_empty_windows < 0:
        raise RuntimeError("--max-empty-windows must be >= 0")
    if args.max_windows < 0:
        raise RuntimeError("--max-windows must be >= 0")

    project_dir = Path(__file__).resolve().parent
    state_path = resolve_path(project_dir, args.state_file)
    min_date = parse_iso_datetime(args.min_date, field_name="--min-date")
    if args.python_bin:
        python_bin = args.python_bin
    else:
        venv_python = project_dir / ".venv" / "bin" / "python"
        python_bin = str(venv_python) if venv_python.exists() else sys.executable

    logging.info(
        "Backfill config: env_file=%s state_file=%s python_bin=%s window_days=%s sleep_seconds=%s "
        "min_date=%s start_end=%s max_empty_windows=%s max_windows=%s no_adb=%s dry_run=%s",
        args.env_file,
        state_path,
        python_bin,
        args.window_days,
        args.sleep_seconds,
        args.min_date,
        args.start_end,
        args.max_empty_windows,
        args.max_windows,
        args.no_adb,
        args.dry_run,
    )

    if args.reset_state and state_path.exists():
        state_path.unlink()
        logging.info("Reset state file: %s", state_path)

    state = load_state(state_path)
    if state:
        logging.info(
            "Loaded state: next_end=%s windows_done=%s empty_streak=%s status=%s updated_at=%s",
            state.get("next_end"),
            state.get("windows_done"),
            state.get("empty_streak"),
            state.get("status"),
            state.get("updated_at"),
        )
    else:
        logging.info("No previous state found. Starting fresh.")

    if args.start_end:
        next_end = parse_iso_datetime(args.start_end, field_name="--start-end")
        windows_done = 0
        empty_streak = 0
    else:
        raw_next_end = state.get("next_end")
        if isinstance(raw_next_end, str) and raw_next_end.strip():
            next_end = parse_iso_datetime(raw_next_end, field_name="state.next_end")
        else:
            next_end = datetime.now()
        windows_done = parse_state_int(state.get("windows_done"), default=0)
        empty_streak = parse_state_int(state.get("empty_streak"), default=0)

    total_fetched = parse_state_int(state.get("total_fetched"), default=0)
    total_processed = parse_state_int(state.get("total_processed"), default=0)
    total_skipped = parse_state_int(state.get("total_skipped"), default=0)
    total_failed = parse_state_int(state.get("total_failed"), default=0)
    total_output_lines = parse_state_int(state.get("total_output_lines"), default=0)
    total_kvs_downloads = parse_state_int(state.get("total_kvs_downloads"), default=0)
    total_direct_downloads = parse_state_int(state.get("total_direct_downloads"), default=0)
    total_kvs_failures = parse_state_int(state.get("total_kvs_failures"), default=0)
    total_duration_seconds = float(state.get("total_duration_seconds", 0.0) or 0.0)

    logging.info("Backfill starting from end=%s (min-date=%s)", fmt_iso(next_end), fmt_iso(min_date))

    while True:
        if args.max_windows > 0 and windows_done >= args.max_windows:
            logging.info("Reached --max-windows=%s. Stopping.", args.max_windows)
            break
        if next_end <= min_date:
            logging.info("Reached min-date boundary. Stopping.")
            break

        window_end = next_end
        begin = window_end - timedelta(days=args.window_days)
        if begin < min_date:
            begin = min_date
        window_index = windows_done + 1
        logging.info("Window #%s planning: %s -> %s", window_index, fmt_iso(begin), fmt_iso(window_end))

        # Persist the active window before running so Ctrl+C/crash can resume from this window.
        in_progress_state = {
            "next_end": fmt_iso(window_end),
            "windows_done": windows_done,
            "empty_streak": empty_streak,
            "last_window_begin": fmt_iso(begin),
            "last_window_end": fmt_iso(window_end),
            "status": "in_progress",
            "updated_at": fmt_iso(datetime.now()),
            "total_fetched": total_fetched,
            "total_processed": total_processed,
            "total_skipped": total_skipped,
            "total_failed": total_failed,
            "total_output_lines": total_output_lines,
            "total_kvs_downloads": total_kvs_downloads,
            "total_direct_downloads": total_direct_downloads,
            "total_kvs_failures": total_kvs_failures,
            "total_duration_seconds": total_duration_seconds,
        }
        save_state(state_path, in_progress_state)
        logging.debug("Saved in-progress state: %s", state_path)

        try:
            result = run_sync_window(
                project_dir=project_dir,
                python_bin=python_bin,
                env_file=args.env_file,
                begin=begin,
                end=window_end,
                log_level=args.log_level,
                no_adb=args.no_adb,
                dry_run=args.dry_run,
            )
        except KeyboardInterrupt:
            interrupted_state = {
                "next_end": fmt_iso(window_end),
                "windows_done": windows_done,
                "empty_streak": empty_streak,
                "last_window_begin": fmt_iso(begin),
                "last_window_end": fmt_iso(window_end),
                "status": "interrupted",
                "updated_at": fmt_iso(datetime.now()),
                "total_fetched": total_fetched,
                "total_processed": total_processed,
                "total_skipped": total_skipped,
                "total_failed": total_failed,
                "total_output_lines": total_output_lines,
                "total_kvs_downloads": total_kvs_downloads,
                "total_direct_downloads": total_direct_downloads,
                "total_kvs_failures": total_kvs_failures,
                "total_duration_seconds": total_duration_seconds,
            }
            save_state(state_path, interrupted_state)
            logging.warning("Backfill interrupted. Progress saved to %s", state_path)
            return 130

        if result.returncode != 0:
            failure_state = {
                "next_end": fmt_iso(window_end),
                "windows_done": windows_done,
                "empty_streak": empty_streak,
                "last_window_begin": fmt_iso(begin),
                "last_window_end": fmt_iso(window_end),
                "last_returncode": result.returncode,
                "last_fetched": result.fetched,
                "last_processed": result.processed,
                "last_skipped": result.skipped,
                "last_failed": result.failed,
                "last_duration_seconds": result.duration_seconds,
                "last_output_lines": result.output_lines,
                "last_kvs_downloads": result.kvs_downloads,
                "last_direct_downloads": result.direct_downloads,
                "last_kvs_failures": result.kvs_failures,
                "last_route_summary": result.route_summary,
                "status": "failed",
                "updated_at": fmt_iso(datetime.now()),
                "total_fetched": total_fetched,
                "total_processed": total_processed,
                "total_skipped": total_skipped,
                "total_failed": total_failed,
                "total_output_lines": total_output_lines,
                "total_kvs_downloads": total_kvs_downloads,
                "total_direct_downloads": total_direct_downloads,
                "total_kvs_failures": total_kvs_failures,
                "total_duration_seconds": total_duration_seconds,
            }
            save_state(state_path, failure_state)
            logging.error("Weekly window failed (rc=%s). State saved to %s", result.returncode, state_path)
            return result.returncode

        window_fetched = result.fetched if result.fetched is not None else 0
        window_processed = result.processed if result.processed is not None else 0
        window_skipped = result.skipped if result.skipped is not None else 0
        window_failed = result.failed if result.failed is not None else 0

        window_empty = False
        if result.fetched is not None:
            window_empty = result.fetched == 0
        else:
            window_empty = (window_processed + window_skipped + window_failed) == 0

        if window_empty:
            empty_streak += 1
        else:
            empty_streak = 0

        total_fetched += window_fetched
        total_processed += window_processed
        total_skipped += window_skipped
        total_failed += window_failed
        total_output_lines += result.output_lines
        total_kvs_downloads += result.kvs_downloads
        total_direct_downloads += result.direct_downloads
        total_kvs_failures += result.kvs_failures
        total_duration_seconds += result.duration_seconds

        windows_done += 1
        next_end = begin

        updated_state = {
            "next_end": fmt_iso(next_end),
            "windows_done": windows_done,
            "empty_streak": empty_streak,
            "last_window_begin": fmt_iso(begin),
            "last_window_end": fmt_iso(window_end),
            "last_returncode": result.returncode,
            "last_fetched": result.fetched,
            "last_processed": result.processed,
            "last_skipped": result.skipped,
            "last_failed": result.failed,
            "last_duration_seconds": result.duration_seconds,
            "last_output_lines": result.output_lines,
            "last_kvs_downloads": result.kvs_downloads,
            "last_direct_downloads": result.direct_downloads,
            "last_kvs_failures": result.kvs_failures,
            "last_route_summary": result.route_summary,
            "total_fetched": total_fetched,
            "total_processed": total_processed,
            "total_skipped": total_skipped,
            "total_failed": total_failed,
            "total_output_lines": total_output_lines,
            "total_kvs_downloads": total_kvs_downloads,
            "total_direct_downloads": total_direct_downloads,
            "total_kvs_failures": total_kvs_failures,
            "total_duration_seconds": total_duration_seconds,
            "status": "ok",
            "updated_at": fmt_iso(datetime.now()),
        }
        save_state(state_path, updated_state)

        logging.info(
            "Window #%s done. fetched=%s processed=%s skipped=%s failed=%s duration=%.1fs "
            "kvs_downloads=%s direct_downloads=%s kvs_failures=%s output_lines=%s empty_streak=%s next_end=%s",
            windows_done,
            result.fetched,
            result.processed,
            result.skipped,
            result.failed,
            result.duration_seconds,
            result.kvs_downloads,
            result.direct_downloads,
            result.kvs_failures,
            result.output_lines,
            empty_streak,
            fmt_iso(next_end),
        )
        if result.route_summary:
            logging.info("Window #%s child route summary: %s", windows_done, result.route_summary)
        logging.info(
            "Backfill cumulative: windows=%s fetched=%s processed=%s skipped=%s failed=%s "
            "kvs_downloads=%s direct_downloads=%s kvs_failures=%s runtime=%.1fs",
            windows_done,
            total_fetched,
            total_processed,
            total_skipped,
            total_failed,
            total_kvs_downloads,
            total_direct_downloads,
            total_kvs_failures,
            total_duration_seconds,
        )

        if next_end <= min_date:
            logging.info("Reached min-date boundary after update. Stopping.")
            break
        if args.max_empty_windows > 0 and empty_streak >= args.max_empty_windows:
            logging.info("Reached max empty streak (%s). Stopping.", args.max_empty_windows)
            break
        if args.max_windows > 0 and windows_done >= args.max_windows:
            logging.info("Reached --max-windows=%s. Stopping.", args.max_windows)
            break
        if args.sleep_seconds > 0:
            logging.info("Sleeping %s seconds before next window...", args.sleep_seconds)
            time.sleep(args.sleep_seconds)

    total_elapsed = time.monotonic() - run_started
    logging.info(
        "Backfill finished. windows=%s fetched=%s processed=%s skipped=%s failed=%s "
        "kvs_downloads=%s direct_downloads=%s kvs_failures=%s child_runtime=%.1fs wall_time=%.1fs state_file=%s",
        windows_done,
        total_fetched,
        total_processed,
        total_skipped,
        total_failed,
        total_kvs_downloads,
        total_direct_downloads,
        total_kvs_failures,
        total_duration_seconds,
        total_elapsed,
        state_path,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
