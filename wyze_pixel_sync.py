#!/usr/bin/env python3
"""Download Wyze events and push them to a connected Android phone over ADB."""

from __future__ import annotations

import argparse
from collections import Counter
import getpass
import json
import logging
import os
import re
import sqlite3
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence, Set
from urllib.parse import urljoin

import requests
from dotenv import load_dotenv
from wyze_sdk import Client
from wyze_sdk.errors import WyzeApiError
from wyze_sdk.models.events import AiEventType, EventAlarmType, EventFileType


DEFAULT_ENV_FILE = ".env"
DEFAULT_DB_PATH = "data/state.sqlite3"
DEFAULT_SESSION_PATH = "data/session.json"
DEFAULT_CREDENTIALS_PATH = "data/credentials.json"
DEFAULT_WEB_SESSION_PATH = "data/web_session.json"
DEFAULT_ARCHIVE_DIR = "data/archive"
DEFAULT_PHONE_DIR = "/sdcard/DCIM/WyzeInbox"
DEFAULT_PHOTOS_PACKAGE = "com.google.android.apps.photos"
DEFAULT_LOOKBACK_MINUTES = 24 * 60
DEFAULT_OVERLAP_MINUTES = 2
DEFAULT_LOG_LEVEL = "INFO"
MAX_EVENT_PAGE_SIZE = 20
FILENAME_PREFIX = "wyze_"
KVS_REPLAY_BASE_URL = "https://kvs-service.wyzecam.com"
_LAST_API_CALL_MONOTONIC: Optional[float] = None


@dataclass(frozen=True)
class Config:
    wyze_email: str
    wyze_password: str
    wyze_key_id: str
    wyze_api_key: str
    wyze_totp_key: Optional[str]
    db_path: Path
    session_path: Path
    credentials_path: Path
    web_session_path: Path
    archive_dir: Path
    archive_retention_days: int
    device_macs: Sequence[str]
    sync_all_events: bool
    categories: Set[str]
    initial_lookback_minutes: int
    always_lookback_window: bool
    overlap_minutes: int
    max_pages_per_run: int
    max_events_per_run: int
    phone_dir: str
    enable_adb_push: bool
    adb_path: str
    adb_serial: Optional[str]
    phone_prune_enabled: bool
    phone_prune_retention_hours: int
    phone_prune_max_gb: int
    restart_photos_after_push: bool
    photos_package: str
    photos_restart_pause_seconds: int
    request_timeout_seconds: int
    api_min_interval_seconds: float
    web_app_token: Optional[str]
    auto_refresh_web_token: bool
    enable_kvs_replay: bool
    embed_video_metadata: bool
    ffmpeg_path: str
    ffprobe_path: str
    allow_preview_fallback: bool
    dry_run: bool


def parse_bool(value: str, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def split_csv(value: Optional[str]) -> list[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def normalize_event_timestamp(value: object) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    if isinstance(value, (int, float)):
        # Wyze event timestamps are usually epoch milliseconds.
        ts = float(value)
        if ts > 1_000_000_000_000:
            ts = ts / 1000.0
        return datetime.fromtimestamp(ts)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        # ISO timestamp
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            pass
        # Epoch string
        try:
            number = float(text)
        except ValueError:
            return None
        if number > 1_000_000_000_000:
            number = number / 1000.0
        return datetime.fromtimestamp(number)
    return None


def parse_optional_int(value: object) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(float(text))
    except ValueError:
        return None


def parse_nonnegative_float(value: Optional[str], *, default: float, field_name: str) -> float:
    text = (value or "").strip()
    if not text:
        return default
    try:
        parsed = float(text)
    except ValueError as exc:
        raise RuntimeError(f"{field_name} must be a number: {value}") from exc
    if parsed < 0:
        raise RuntimeError(f"{field_name} must be >= 0: {value}")
    return parsed


def throttle_api_call(min_interval_seconds: float, *, reason: str) -> None:
    interval = max(0.0, float(min_interval_seconds))
    if interval <= 0:
        return

    global _LAST_API_CALL_MONOTONIC
    now = time.monotonic()
    if _LAST_API_CALL_MONOTONIC is not None:
        wait_seconds = interval - (now - _LAST_API_CALL_MONOTONIC)
        if wait_seconds > 0:
            logging.debug("API throttle sleep %.3fs before %s", wait_seconds, reason)
            time.sleep(wait_seconds)
    _LAST_API_CALL_MONOTONIC = time.monotonic()


def http_status_from_exception(exc: Exception) -> Optional[int]:
    response = getattr(exc, "response", None)
    if response is None:
        return None
    status_code = getattr(response, "status_code", None)
    if isinstance(status_code, int):
        return status_code
    try:
        return int(status_code)
    except (TypeError, ValueError):
        return None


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


def safe_filename_token(value: Optional[str], *, fallback: str, max_len: int = 32) -> str:
    text = (value or "").strip()
    if not text:
        return fallback
    text = text.lower()
    text = re.sub(r"[^\w.-]+", "-", text, flags=re.UNICODE)
    text = re.sub(r"-{2,}", "-", text)
    text = text.strip("-_.")
    if not text:
        return fallback
    return text[:max_len]


def prompt_required(name: str, *, secret: bool = False) -> str:
    while True:
        value = getpass.getpass(f"{name}: ") if secret else input(f"{name}: ")
        value = value.strip()
        if value:
            return value
        print(f"{name} is required.")


def load_saved_credentials(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        logging.warning("Credential file is invalid JSON. Ignoring: %s", path)
        return {}
    if not isinstance(raw, dict):
        logging.warning("Credential file must be a JSON object. Ignoring: %s", path)
        return {}
    data: dict[str, str] = {}
    for key, value in raw.items():
        if value is None:
            continue
        text = str(value).strip()
        if text:
            data[key] = text
    return data


def save_credentials(path: Path, data: dict[str, str]) -> None:
    ensure_parent(path)
    payload = json.dumps(data, indent=2, sort_keys=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(payload, encoding="utf-8")
    os.chmod(temp_path, 0o600)
    temp_path.replace(path)
    os.chmod(path, 0o600)


def load_json_dict(path: Path, *, label: str) -> dict:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        logging.warning("%s file is invalid JSON. Ignoring: %s", label, path)
        return {}
    if not isinstance(raw, dict):
        logging.warning("%s file must be a JSON object. Ignoring: %s", label, path)
        return {}
    return raw


def save_json_dict(path: Path, data: dict) -> None:
    ensure_parent(path)
    payload = json.dumps(data, indent=2, sort_keys=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(payload, encoding="utf-8")
    os.chmod(temp_path, 0o600)
    temp_path.replace(path)
    os.chmod(path, 0o600)


def load_web_session(path: Path) -> dict:
    return load_json_dict(path, label="Web session")


def resolve_required_value(
    key: str,
    *,
    saved_credentials: dict[str, str],
    interactive_login: bool,
    secret: bool = False,
) -> str:
    value = (os.getenv(key) or "").strip()
    if value:
        return value
    saved = (saved_credentials.get(key) or "").strip()
    if saved:
        return saved
    if interactive_login:
        return prompt_required(key, secret=secret)
    raise RuntimeError(
        f"Missing required credential: {key}. "
        "Set it in .env, credentials file, or run with --interactive-login."
    )


def resolve_optional_value(key: str, *, saved_credentials: dict[str, str]) -> Optional[str]:
    env_value = (os.getenv(key) or "").strip()
    if env_value:
        return env_value
    saved = (saved_credentials.get(key) or "").strip()
    return saved or None


def load_config(
    env_file: str,
    dry_run: bool,
    *,
    interactive_login: bool,
    no_adb: bool,
    credentials_file: str,
) -> Config:
    load_dotenv(env_file, override=False)
    credentials_path = Path(os.getenv("CREDENTIALS_PATH", credentials_file)).expanduser()
    web_session_path = Path(os.getenv("WEB_SESSION_PATH", DEFAULT_WEB_SESSION_PATH)).expanduser()
    saved_credentials = load_saved_credentials(credentials_path)

    wyze_email = resolve_required_value("WYZE_EMAIL", saved_credentials=saved_credentials, interactive_login=interactive_login)
    wyze_password = resolve_required_value(
        "WYZE_PASSWORD",
        saved_credentials=saved_credentials,
        interactive_login=interactive_login,
        secret=True,
    )
    wyze_key_id = resolve_required_value("WYZE_KEY_ID", saved_credentials=saved_credentials, interactive_login=interactive_login)
    wyze_api_key = resolve_required_value(
        "WYZE_API_KEY",
        saved_credentials=saved_credentials,
        interactive_login=interactive_login,
        secret=True,
    )

    wyze_totp_key = resolve_optional_value("WYZE_TOTP_KEY", saved_credentials=saved_credentials)

    sync_all_events = parse_bool(os.getenv("SYNC_ALL_EVENTS"), True)
    categories = {
        safe_filename_token(item.lower(), fallback="")
        for item in split_csv(os.getenv("SYNC_CATEGORIES", "motion,person"))
    }
    categories = {item for item in categories if item}
    if not sync_all_events and not categories:
        raise RuntimeError("SYNC_CATEGORIES must include at least one category when SYNC_ALL_EVENTS=false")

    db_path = Path(os.getenv("DB_PATH", DEFAULT_DB_PATH)).expanduser()
    session_path = Path(os.getenv("SESSION_PATH", DEFAULT_SESSION_PATH)).expanduser()
    archive_dir = Path(os.getenv("ARCHIVE_DIR", DEFAULT_ARCHIVE_DIR)).expanduser()

    enable_adb_push = parse_bool(os.getenv("ENABLE_ADB_PUSH"), True)
    if no_adb:
        enable_adb_push = False

    return Config(
        wyze_email=wyze_email,
        wyze_password=wyze_password,
        wyze_key_id=wyze_key_id,
        wyze_api_key=wyze_api_key,
        wyze_totp_key=wyze_totp_key,
        db_path=db_path,
        session_path=session_path,
        credentials_path=credentials_path,
        web_session_path=web_session_path,
        archive_dir=archive_dir,
        archive_retention_days=int(os.getenv("ARCHIVE_RETENTION_DAYS", "7")),
        device_macs=split_csv(os.getenv("WYZE_DEVICE_MACS")),
        sync_all_events=sync_all_events,
        categories=categories,
        initial_lookback_minutes=int(os.getenv("INITIAL_LOOKBACK_MINUTES", str(DEFAULT_LOOKBACK_MINUTES))),
        always_lookback_window=parse_bool(os.getenv("ALWAYS_LOOKBACK_WINDOW"), True),
        overlap_minutes=int(os.getenv("OVERLAP_MINUTES", str(DEFAULT_OVERLAP_MINUTES))),
        max_pages_per_run=int(os.getenv("MAX_PAGES_PER_RUN", "0")),
        max_events_per_run=int(os.getenv("MAX_EVENTS_PER_RUN", "0")),
        phone_dir=os.getenv("PHONE_DIR", DEFAULT_PHONE_DIR),
        enable_adb_push=enable_adb_push,
        adb_path=os.getenv("ADB_PATH", "adb"),
        adb_serial=(os.getenv("ADB_SERIAL") or "").strip() or None,
        phone_prune_enabled=parse_bool(os.getenv("PHONE_PRUNE_ENABLED"), True),
        phone_prune_retention_hours=int(os.getenv("PHONE_PRUNE_RETENTION_HOURS", "48")),
        phone_prune_max_gb=int(os.getenv("PHONE_PRUNE_MAX_GB", "20")),
        restart_photos_after_push=parse_bool(os.getenv("RESTART_PHOTOS_AFTER_PUSH"), False),
        photos_package=(os.getenv("PHOTOS_APP_PACKAGE", DEFAULT_PHOTOS_PACKAGE) or DEFAULT_PHOTOS_PACKAGE).strip(),
        photos_restart_pause_seconds=max(0, int(os.getenv("PHOTOS_RESTART_PAUSE_SECONDS", "2"))),
        request_timeout_seconds=int(os.getenv("REQUEST_TIMEOUT_SECONDS", "90")),
        api_min_interval_seconds=parse_nonnegative_float(
            os.getenv("API_MIN_INTERVAL_SECONDS"),
            default=0.3,
            field_name="API_MIN_INTERVAL_SECONDS",
        ),
        web_app_token=(os.getenv("WEB_APP_TOKEN") or "").strip() or None,
        auto_refresh_web_token=parse_bool(os.getenv("AUTO_REFRESH_WEB_TOKEN"), True),
        enable_kvs_replay=parse_bool(os.getenv("ENABLE_KVS_REPLAY"), True),
        embed_video_metadata=parse_bool(os.getenv("EMBED_VIDEO_METADATA"), True),
        ffmpeg_path=os.getenv("FFMPEG_PATH", "ffmpeg"),
        ffprobe_path=os.getenv("FFPROBE_PATH", "ffprobe"),
        allow_preview_fallback=parse_bool(os.getenv("ALLOW_PREVIEW_FALLBACK"), False),
        dry_run=dry_run,
    )


def ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def init_db(db_path: Path) -> sqlite3.Connection:
    ensure_parent(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS events (
            event_id TEXT PRIMARY KEY,
            event_ts TEXT NOT NULL,
            device_mac TEXT,
            categories TEXT NOT NULL,
            status TEXT NOT NULL,
            local_path TEXT,
            phone_path TEXT,
            processed_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def get_meta(conn: sqlite3.Connection, key: str) -> Optional[str]:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        """
        INSERT INTO meta(key, value) VALUES(?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (key, value),
    )
    conn.commit()


def event_already_processed(conn: sqlite3.Connection, event_id: str) -> bool:
    row = conn.execute("SELECT 1 FROM events WHERE event_id = ?", (event_id,)).fetchone()
    return row is not None


def mark_event(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    event_ts: object,
    device_mac: Optional[str],
    categories: Sequence[str],
    status: str,
    local_path: Optional[Path],
    phone_path: Optional[str],
) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO events(
            event_id, event_ts, device_mac, categories, status, local_path, phone_path, processed_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event_id,
            (normalize_event_timestamp(event_ts) or datetime.now()).isoformat(timespec="seconds"),
            device_mac,
            ",".join(sorted(categories)),
            status,
            str(local_path) if local_path else None,
            phone_path,
            datetime.now().isoformat(timespec="seconds"),
        ),
    )
    conn.commit()


def load_session(path: Path) -> dict:
    return load_json_dict(path, label="Session")


def save_session(path: Path, client: Client) -> None:
    payload = {
        "token": getattr(client, "_token", None),
        "refresh_token": getattr(client, "_refresh_token", None),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    save_json_dict(path, payload)


def build_client(config: Config) -> Client:
    session = load_session(config.session_path)
    token = session.get("token")
    refresh_token = session.get("refresh_token")

    if refresh_token:
        client = Client(
            token=token,
            refresh_token=refresh_token,
            key_id=config.wyze_key_id,
            api_key=config.wyze_api_key,
        )
        try:
            throttle_api_call(config.api_min_interval_seconds, reason="wyze_refresh_token")
            client.refresh_token()
            logging.info("Authenticated with saved refresh token.")
            save_session(config.session_path, client)
            return client
        except Exception as exc:  # noqa: BLE001
            logging.warning("Refresh token failed. Falling back to full login: %s", exc)

    throttle_api_call(config.api_min_interval_seconds, reason="wyze_email_password_login")
    client = Client(
        email=config.wyze_email,
        password=config.wyze_password,
        key_id=config.wyze_key_id,
        api_key=config.wyze_api_key,
        totp_key=config.wyze_totp_key,
    )
    logging.info("Authenticated with Wyze email/password.")
    save_session(config.session_path, client)
    return client


def persist_credentials(config: Config) -> None:
    payload = {
        "WYZE_EMAIL": config.wyze_email,
        "WYZE_PASSWORD": config.wyze_password,
        "WYZE_KEY_ID": config.wyze_key_id,
        "WYZE_API_KEY": config.wyze_api_key,
    }
    if config.wyze_totp_key:
        payload["WYZE_TOTP_KEY"] = config.wyze_totp_key
    save_credentials(config.credentials_path, payload)
    logging.info("Saved credentials to %s", config.credentials_path)


def _create_cookie_jar(cookies: Sequence[dict]) -> requests.cookies.RequestsCookieJar:
    jar = requests.cookies.RequestsCookieJar()
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        name = cookie.get("name")
        value = cookie.get("value")
        if not name or value is None:
            continue
        kwargs = {}
        if cookie.get("domain"):
            kwargs["domain"] = cookie["domain"]
        if cookie.get("path"):
            kwargs["path"] = cookie["path"]
        jar.set(name, value, **kwargs)
    return jar


def _merge_requests_cookies(existing: Sequence[dict], session: requests.Session) -> list[dict]:
    merged: dict[tuple[str, str, str], dict] = {}

    for item in existing:
        if not isinstance(item, dict):
            continue
        key = (
            str(item.get("name") or ""),
            str(item.get("domain") or ""),
            str(item.get("path") or "/"),
        )
        if key[0]:
            merged[key] = dict(item)

    for cookie in session.cookies:
        key = (cookie.name, cookie.domain or "", cookie.path or "/")
        base = merged.get(key, {})
        base.update(
            {
                "name": cookie.name,
                "value": cookie.value,
                "domain": cookie.domain or "",
                "path": cookie.path or "/",
                "secure": bool(cookie.secure),
            }
        )
        merged[key] = base

    return sorted(merged.values(), key=lambda item: (item.get("domain", ""), item.get("path", ""), item.get("name", "")))


def refresh_web_token_from_saved_session(config: Config) -> Optional[str]:
    session_state = load_web_session(config.web_session_path)
    cookies = session_state.get("cookies")
    if not isinstance(cookies, list) or not cookies:
        return None

    session = requests.Session()
    session.cookies = _create_cookie_jar(cookies)
    refresh_url = "https://services.wyze.com/api/v2/santa/refresh?tag=webview"
    try:
        throttle_api_call(config.api_min_interval_seconds, reason="wyze_web_session_refresh")
        response = session.get(refresh_url, timeout=min(config.request_timeout_seconds, 30))
        response.raise_for_status()
        data = response.json()
    except Exception as exc:  # noqa: BLE001
        logging.warning("WEB_APP_TOKEN refresh via saved web session failed: %s", exc)
        return session_state.get("web_app_token")

    code = data.get("code")
    token = data.get("access_token")
    if code == 200 and token:
        session_state["web_app_token"] = token
        session_state["refreshed_at"] = datetime.now().isoformat(timespec="seconds")
        session_state["cookies"] = _merge_requests_cookies(cookies, session)
        save_json_dict(config.web_session_path, session_state)
        logging.info("Refreshed WEB_APP_TOKEN using saved web session cookies.")
        return token

    logging.warning("WEB_APP_TOKEN refresh response was not usable: code=%s", code)
    return session_state.get("web_app_token")


def compute_window(
    conn: sqlite3.Connection,
    config: Config,
    *,
    ignore_state: bool,
    force_lookback_minutes: Optional[int],
    force_begin: Optional[datetime],
    force_end: Optional[datetime],
) -> tuple[datetime, datetime]:
    now = datetime.now()
    if force_begin is not None:
        end = force_end or now
        if force_begin >= end:
            raise RuntimeError("--force-begin must be earlier than --force-end")
        return force_begin, end

    if force_lookback_minutes is not None:
        if force_lookback_minutes < 1:
            raise RuntimeError("--force-lookback-minutes must be >= 1")
        begin = now - timedelta(minutes=force_lookback_minutes)
        return begin, now

    if config.always_lookback_window:
        begin = now - timedelta(minutes=config.initial_lookback_minutes)
        return begin, now

    raw_last_end = None if ignore_state else get_meta(conn, "last_poll_end")
    if raw_last_end:
        last_end = datetime.fromisoformat(raw_last_end)
        begin = last_end - timedelta(minutes=config.overlap_minutes)
    else:
        begin = now - timedelta(minutes=config.initial_lookback_minutes)
    if begin >= now:
        begin = now - timedelta(minutes=max(config.overlap_minutes, 1))
    return begin, now


def build_event_values_filter(config: Config) -> Optional[list[EventAlarmType]]:
    if config.sync_all_events:
        return None
    # Person detection events are represented under motion alarms with AI tags.
    return [EventAlarmType.MOTION]


def list_events(client: Client, config: Config, begin: datetime, end: datetime) -> list:
    all_events: list = []
    seen_ids: set[str] = set()
    page_end = end
    pages = 0
    event_values_filter = build_event_values_filter(config)
    page_limited = config.max_pages_per_run > 0
    event_limited = config.max_events_per_run > 0

    while (not page_limited or pages < config.max_pages_per_run) and (
        not event_limited or len(all_events) < config.max_events_per_run
    ):
        pages += 1
        logging.info("Fetching event page %s (begin=%s, end=%s)", pages, begin, page_end)
        query: dict[str, Any] = dict(
            device_ids=config.device_macs,
            begin=begin,
            end=page_end,
            limit=MAX_EVENT_PAGE_SIZE,
            order_by=2,
        )
        if event_values_filter:
            query["event_values"] = event_values_filter
        events = None
        rate_limited = False
        for attempt in range(1, 6):
            try:
                throttle_api_call(config.api_min_interval_seconds, reason="wyze_event_list")
                events = client.events.list(**query)
                break
            except requests.HTTPError as exc:
                status_code = http_status_from_exception(exc)
                if status_code == 429:
                    if attempt < 5:
                        delay_seconds = 60 * attempt
                        logging.warning(
                            "Rate limited while fetching event page %s (attempt %s/5). Retrying in %ss.",
                            pages,
                            attempt,
                            delay_seconds,
                        )
                        time.sleep(delay_seconds)
                        continue
                    logging.warning(
                        "Rate limited while fetching event page %s after retries. "
                        "Returning partial event list (%s events).",
                        pages,
                        len(all_events),
                    )
                    rate_limited = True
                    break
                raise
        if rate_limited:
            break
        if not events:
            break

        oldest_time = None
        new_items = 0
        for event in events:
            event_id = str(event.id)
            if event_id in seen_ids:
                continue
            seen_ids.add(event_id)
            all_events.append(event)
            new_items += 1
            event_time = normalize_event_timestamp(getattr(event, "time", None)) or begin
            if oldest_time is None or event_time < oldest_time:
                oldest_time = event_time
            if event_limited and len(all_events) >= config.max_events_per_run:
                break

        if len(events) < MAX_EVENT_PAGE_SIZE:
            break
        if not oldest_time or oldest_time <= begin:
            break
        if new_items == 0:
            break
        page_end = oldest_time - timedelta(seconds=1)

    if page_limited and pages >= config.max_pages_per_run:
        logging.info("Stopped event pagination at MAX_PAGES_PER_RUN=%s.", config.max_pages_per_run)
    if event_limited and len(all_events) >= config.max_events_per_run:
        logging.info("Stopped event collection at MAX_EVENTS_PER_RUN=%s.", config.max_events_per_run)

    all_events.sort(key=lambda item: normalize_event_timestamp(getattr(item, "time", None)) or datetime.now())
    return all_events


def _extract_replay_context(raw_event: dict[str, Any]) -> Optional[dict[str, Any]]:
    device_mac = str(raw_event.get("device_mac") or "").strip()
    device_model = str(raw_event.get("device_model") or "").strip()
    if not device_mac or not device_model:
        return None

    event_params = raw_event.get("event_params")
    if not isinstance(event_params, dict):
        event_params = {}

    resources: list[dict[str, Any]] = []
    raw_resources = raw_event.get("event_resources")
    if isinstance(raw_resources, list):
        resources = [item for item in raw_resources if isinstance(item, dict)]
    elif isinstance(raw_resources, dict):
        resources = [raw_resources]

    replay_resource = None
    for item in resources:
        resource_type = str(item.get("resource_type") or "").lower()
        if resource_type in {"kvs", "wvs"}:
            replay_resource = item
            break
    if replay_resource is None:
        return None

    start_time = parse_optional_int(event_params.get("beginTime"))
    end_time = parse_optional_int(event_params.get("endTime"))
    if replay_resource:
        if start_time is None:
            start_time = parse_optional_int(replay_resource.get("begin_time"))
        if start_time is None:
            start_time = parse_optional_int(replay_resource.get("beginTime"))
        if end_time is None:
            end_time = parse_optional_int(replay_resource.get("end_time"))
        if end_time is None:
            end_time = parse_optional_int(replay_resource.get("endTime"))

    # Some cameras report KVS replay with end_time=0, which is still valid.
    if start_time is None:
        return None
    if end_time is None:
        end_time = parse_optional_int(raw_event.get("event_ts"))
    if end_time is None:
        end_time = start_time

    resource_type = str((replay_resource or {}).get("resource_type") or "kvs").strip() or "kvs"
    resource_version = parse_optional_int((replay_resource or {}).get("resource_version")) or 0
    return {
        "device_id": device_mac,
        "product_model": device_model,
        "start_time": start_time,
        "end_time": end_time,
        "resource_type": resource_type,
        "resource_version": resource_version,
        "is_live": "false",
    }


def list_event_contexts(client: Client, config: Config, begin: datetime, end: datetime) -> dict[str, dict[str, Any]]:
    contexts: dict[str, dict[str, Any]] = {}
    seen_ids: set[str] = set()
    page_end = end
    pages = 0
    event_values_filter = build_event_values_filter(config)
    page_limited = config.max_pages_per_run > 0
    event_limited = config.max_events_per_run > 0

    while (not page_limited or pages < config.max_pages_per_run) and (
        not event_limited or len(seen_ids) < config.max_events_per_run
    ):
        pages += 1
        query: dict[str, Any] = dict(
            device_ids=config.device_macs,
            begin=begin,
            end=page_end,
            limit=MAX_EVENT_PAGE_SIZE,
            order_by=2,
        )
        if event_values_filter:
            query["event_values"] = event_values_filter
        raw_response = None
        rate_limited = False
        for attempt in range(1, 6):
            try:
                throttle_api_call(config.api_min_interval_seconds, reason="wyze_event_context_list")
                raw_response = client.events._api_client().get_event_list(**query)
                break
            except requests.HTTPError as exc:
                status_code = http_status_from_exception(exc)
                if status_code == 429:
                    if attempt < 5:
                        delay_seconds = 60 * attempt
                        logging.warning(
                            "Rate limited while fetching KVS context page %s (attempt %s/5). "
                            "Retrying in %ss.",
                            pages,
                            attempt,
                            delay_seconds,
                        )
                        time.sleep(delay_seconds)
                        continue
                    logging.warning(
                        "Rate limited while fetching KVS context page %s after retries. "
                        "Using partial context coverage gathered so far: %s events.",
                        pages,
                        len(contexts),
                    )
                    rate_limited = True
                    break
                raise
        if rate_limited:
            break
        if raw_response is None:
            break
        raw_data = raw_response.data.get("data") if isinstance(raw_response.data, dict) else {}
        raw_events = raw_data.get("event_list") if isinstance(raw_data, dict) else None
        if not isinstance(raw_events, list) or not raw_events:
            break

        oldest_ts_ms: Optional[int] = None
        new_items = 0
        for raw_event in raw_events:
            if not isinstance(raw_event, dict):
                continue
            event_id = str(raw_event.get("event_id") or "").strip()
            if not event_id or event_id in seen_ids:
                continue
            seen_ids.add(event_id)
            new_items += 1

            ctx = _extract_replay_context(raw_event)
            if ctx:
                contexts[event_id] = ctx

            event_ts_ms = parse_optional_int(raw_event.get("event_ts"))
            if event_ts_ms is not None:
                oldest_ts_ms = event_ts_ms if oldest_ts_ms is None else min(oldest_ts_ms, event_ts_ms)
            if event_limited and len(seen_ids) >= config.max_events_per_run:
                break

        if len(raw_events) < MAX_EVENT_PAGE_SIZE:
            break
        if oldest_ts_ms is None:
            break
        oldest_time = normalize_event_timestamp(oldest_ts_ms)
        if not oldest_time or oldest_time <= begin:
            break
        if new_items == 0:
            break
        page_end = oldest_time - timedelta(seconds=1)

    if page_limited and pages >= config.max_pages_per_run:
        logging.info("Stopped context pagination at MAX_PAGES_PER_RUN=%s.", config.max_pages_per_run)
    if event_limited and len(seen_ids) >= config.max_events_per_run:
        logging.info("Stopped context collection at MAX_EVENTS_PER_RUN=%s.", config.max_events_per_run)

    return contexts


def get_replay_manifest_url(
    context: dict[str, Any],
    *,
    access_token: Optional[str],
    timeout: int,
) -> str:
    params = {
        "device_id": context["device_id"],
        "product_model": context["product_model"],
        "end_time": context["end_time"],
        "start_time": context["start_time"],
        "resource_version": context["resource_version"],
        "resource_type": context["resource_type"],
        "is_live": context.get("is_live", "false"),
    }
    headers: dict[str, str] = {}
    if access_token:
        headers["access_token"] = access_token

    endpoints = (
        f"{KVS_REPLAY_BASE_URL}/app/v4/replay_url",
        f"{KVS_REPLAY_BASE_URL}/app/archive/replay_url",
    )
    for endpoint in endpoints:
        response = requests.get(endpoint, params=params, headers=headers, timeout=min(timeout, 30))
        response.raise_for_status()
        try:
            payload = response.json()
        except ValueError:
            continue
        data = payload.get("data")
        code = payload.get("code")
        if str(code) == "1" and isinstance(data, str) and data.strip():
            return data.strip()
    raise RuntimeError("No replay manifest URL returned from KVS replay endpoint.")


def _parse_dash_segment_urls(mpd_content: str, manifest_url: str) -> list[str]:
    """Parse a DASH MPD manifest and return ordered segment URLs (init + media)."""
    root = ET.fromstring(mpd_content)

    def _find_all(parent: ET.Element, local_name: str) -> list[ET.Element]:
        """Find elements by local name, ignoring namespace."""
        results: list[ET.Element] = []
        for el in parent.iter():
            tag = el.tag
            if "}" in tag:
                tag = tag.split("}", 1)[1]
            if tag == local_name:
                results.append(el)
        return results

    def _find(parent: ET.Element, local_name: str) -> Optional[ET.Element]:
        matches = _find_all(parent, local_name)
        return matches[0] if matches else None

    segment_urls: list[str] = []

    # Try SegmentList approach first.
    for seg_list in _find_all(root, "SegmentList"):
        init_el = _find(seg_list, "Initialization")
        if init_el is not None:
            src = init_el.get("sourceURL", "").strip()
            if src:
                segment_urls.append(urljoin(manifest_url, src))
        for seg_el in _find_all(seg_list, "SegmentURL"):
            media = seg_el.get("media", "").strip()
            if media:
                segment_urls.append(urljoin(manifest_url, media))

    if segment_urls:
        return segment_urls

    # SegmentTemplate with SegmentTimeline (used by Wyze WVS cameras).
    for adaptation in _find_all(root, "AdaptationSet"):
        mime = (adaptation.get("mimeType") or "").lower()
        if "video" not in mime:
            continue
        tmpl = _find(adaptation, "SegmentTemplate")
        if tmpl is None:
            continue
        init_tmpl = tmpl.get("initialization", "").strip()
        media_tmpl = tmpl.get("media", "").strip()
        if not media_tmpl:
            continue
        rep = _find(adaptation, "Representation")
        rep_id = rep.get("id", "1") if rep is not None else "1"
        if init_tmpl:
            init_resolved = init_tmpl.replace("$RepresentationID$", rep_id)
            segment_urls.append(urljoin(manifest_url, init_resolved))
        timeline = _find(tmpl, "SegmentTimeline")
        if timeline is not None:
            number = int(tmpl.get("startNumber", "1"))
            for s_el in _find_all(timeline, "S"):
                repeat = int(s_el.get("r", "0"))
                for _ in range(1 + repeat):
                    url = media_tmpl.replace("$Number$", str(number)).replace("$RepresentationID$", rep_id)
                    segment_urls.append(urljoin(manifest_url, url))
                    number += 1
        if segment_urls:
            break

    return segment_urls


def _download_dash_segments(manifest_url: str, dest: Path, *, timeout: int) -> None:
    """Fetch DASH manifest, download all segments, concatenate into fMP4."""
    response = requests.get(manifest_url, timeout=min(timeout, 30))
    response.raise_for_status()
    mpd_content = response.text

    segment_urls = _parse_dash_segment_urls(mpd_content, manifest_url)
    if not segment_urls:
        logging.debug("DASH manifest content (no segments found):\n%s", mpd_content[:3000])
        raise RuntimeError(
            f"No segments found in DASH manifest ({len(mpd_content)} bytes). "
            f"URL: {manifest_url[:120]}"
        )

    logging.debug("DASH manifest parsed: %s segments from %s", len(segment_urls), manifest_url[:80])
    dest.parent.mkdir(parents=True, exist_ok=True)
    temp_path = dest.with_name(dest.name + ".dash.tmp")
    try:
        with temp_path.open("wb") as handle:
            for seg_url in segment_urls:
                seg_resp = requests.get(seg_url, timeout=timeout, stream=True)
                seg_resp.raise_for_status()
                for chunk in seg_resp.iter_content(chunk_size=256 * 1024):
                    if chunk:
                        handle.write(chunk)
        temp_path.replace(dest)
    except Exception:
        if temp_path.exists():
            temp_path.unlink()
        raise


def download_replay_with_ffmpeg(
    manifest_url: str,
    dest: Path,
    *,
    ffmpeg_path: str,
    timeout: int,
    metadata: Optional[dict[str, str]],
    dry_run: bool,
) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dry_run:
        logging.info("[dry-run] ffmpeg replay download %s -> %s", manifest_url, dest)
        return

    # Download DASH segments via Python (no ffmpeg DASH demuxer needed).
    raw_fmp4 = dest.with_name(dest.name + ".raw.tmp.mp4")
    try:
        _download_dash_segments(manifest_url, raw_fmp4, timeout=timeout)
    except Exception:
        if raw_fmp4.exists():
            raw_fmp4.unlink()
        raise

    # Remux the concatenated fMP4 into a proper MP4 with metadata using ffmpeg.
    temp_path = dest.with_name(dest.name + ".tmp.mp4")
    success = False
    ffmpeg_timeout = max(timeout, 300)

    def build_command(*, include_audio: bool) -> list[str]:
        command = [
            ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(raw_fmp4),
            "-map",
            "0:v:0",
            "-sn",
            "-dn",
            "-c:v",
            "copy",
        ]
        if include_audio:
            command.extend(
                [
                    "-map",
                    "0:a:0?",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "96k",
                ]
            )
        else:
            command.append("-an")
        command.extend(["-movflags", "use_metadata_tags"])
        if metadata:
            for key, value in metadata.items():
                if value:
                    command.extend(["-metadata", f"{key}={value}"])
        command.append(str(temp_path))
        return command

    commands = [
        build_command(include_audio=True),
        build_command(include_audio=False),
    ]
    try:
        last_error: Optional[Exception] = None
        for attempt, command in enumerate(commands, start=1):
            try:
                subprocess.run(
                    command,
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=ffmpeg_timeout,
                )
                success = True
                break
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                last_error = exc
                if attempt == 1:
                    stderr = (getattr(exc, "stderr", None) or "").strip()
                    logging.warning("ffmpeg remux audio failed; retrying without audio: %s", stderr or exc)
                    continue
                raise
        if not success:
            raise last_error or RuntimeError("ffmpeg remux failed")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        stderr = (getattr(exc, "stderr", None) or "").strip()
        raise RuntimeError(f"ffmpeg remux failed: {stderr or exc}") from exc
    finally:
        if not success and temp_path.exists():
            temp_path.unlink()
        if raw_fmp4.exists():
            raw_fmp4.unlink()
    temp_path.replace(dest)


def event_time_or_now(event) -> datetime:
    return normalize_event_timestamp(getattr(event, "time", None)) or datetime.now()


def to_utc_creation_time(value: datetime) -> str:
    dt = value
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def to_local_naive_time(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone().replace(tzinfo=None)


def get_event_categories(event) -> set[str]:
    categories: set[str] = set()
    alarm_type = getattr(event, "alarm_type", None)
    if alarm_type is not None:
        if alarm_type == EventAlarmType.MOTION:
            categories.add("motion")
        else:
            raw_alarm = ""
            if hasattr(alarm_type, "name"):
                raw_alarm = str(getattr(alarm_type, "name") or "")
            elif hasattr(alarm_type, "value"):
                raw_alarm = str(getattr(alarm_type, "value") or "")
            else:
                raw_alarm = str(alarm_type)
            raw_alarm = raw_alarm.lower().replace("eventalarmtype.", "").strip()
            token = safe_filename_token(raw_alarm, fallback="")
            if token:
                categories.add(token)
    if any(tag == AiEventType.PERSON for tag in (event.tags or [])):
        categories.add("person")
    if not categories:
        categories.add("event")
    return categories


def get_event_ai_tokens(event) -> list[str]:
    tokens: list[str] = []
    tag_map = {
        AiEventType.PERSON: "person",
        AiEventType.FACE: "face",
        AiEventType.VEHICLE: "vehicle",
        AiEventType.PET: "pet",
        AiEventType.PACKAGE: "package",
        AiEventType.CRYING: "crying",
        AiEventType.BARKING: "barking",
        AiEventType.MEOWING: "meowing",
    }
    for tag in event.tags or []:
        label = tag_map.get(tag)
        if not label and hasattr(tag, "name"):
            label = str(tag.name).lower()
        if not label:
            continue
        token = safe_filename_token(label, fallback="")
        if token and token not in tokens:
            tokens.append(token)
    return tokens


def enum_label(value: object) -> str:
    if value is None:
        return ""
    if hasattr(value, "name"):
        raw = str(getattr(value, "name") or "").strip()
        if raw:
            return raw.lower()
    if hasattr(value, "value"):
        raw = str(getattr(value, "value") or "").strip()
        if raw:
            return raw.lower()
    return str(value).strip().lower()


def get_event_alarm_label(event) -> str:
    alarm_type = getattr(event, "alarm_type", None)
    return enum_label(alarm_type) or "unknown"


def get_event_tag_labels(event) -> list[str]:
    labels: list[str] = []
    for tag in event.tags or []:
        token = safe_filename_token(enum_label(tag), fallback="")
        if token and token not in labels:
            labels.append(token)
    return labels


def classify_video_url(url: str) -> str:
    text = (url or "").strip().lower()
    if not text:
        return "empty"
    if "_13_3_0/" in text:
        return "preview_13_3_0"
    if "_2_2_0/" in text:
        return "clip_2_2_0"
    if ".mp4" in text:
        return "mp4_other"
    return "non_mp4"


def parse_fraction_number(value: object) -> Optional[float]:
    text = str(value or "").strip()
    if not text:
        return None
    if "/" in text:
        left, _, right = text.partition("/")
        try:
            numerator = float(left)
            denominator = float(right)
        except ValueError:
            return None
        if denominator == 0:
            return None
        return numerator / denominator
    try:
        return float(text)
    except ValueError:
        return None


def probe_video_quality(path: Path, *, ffprobe_path: str, timeout: int) -> Optional[dict[str, float]]:
    command = [
        ffprobe_path,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=avg_frame_rate,nb_frames",
        "-show_entries",
        "format=duration",
        "-of",
        "json",
        str(path),
    ]
    try:
        result = subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            timeout=max(10, min(timeout, 60)),
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
        return None

    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError:
        return None

    streams = payload.get("streams")
    first_stream = streams[0] if isinstance(streams, list) and streams else {}
    if not isinstance(first_stream, dict):
        first_stream = {}
    format_data = payload.get("format")
    if not isinstance(format_data, dict):
        format_data = {}

    duration = parse_fraction_number(format_data.get("duration"))
    fps = parse_fraction_number(first_stream.get("avg_frame_rate"))
    frames = parse_optional_int(first_stream.get("nb_frames"))

    quality: dict[str, float] = {}
    if duration is not None:
        quality["duration"] = duration
    if fps is not None:
        quality["fps"] = fps
    if frames is not None:
        quality["frames"] = float(frames)
    return quality or None


def is_preview_like_video(path: Path, *, ffprobe_path: str, timeout: int) -> bool:
    if not path.exists() or not path.is_file():
        return False

    # Quick pre-check: large files are not the low-FPS 3s preview artifacts.
    try:
        size_bytes = path.stat().st_size
    except OSError:
        return False
    if size_bytes > 2_000_000:
        return False

    quality = probe_video_quality(path, ffprobe_path=ffprobe_path, timeout=timeout)
    if not quality:
        return False

    duration = quality.get("duration")
    fps = quality.get("fps")
    frames = quality.get("frames")
    if duration is None:
        return False
    if duration > 5.5:
        return False
    if fps is not None and fps <= 3.0:
        return True
    if frames is not None and frames <= 12.0:
        return True
    return False


def format_counter(counter: Counter[str], *, top: int = 12) -> str:
    if not counter:
        return "none"
    parts: list[str] = []
    for key, value in counter.most_common(top):
        parts.append(f"{key}:{value}")
    return ", ".join(parts)


def build_camera_name_map(client: Client, *, api_min_interval_seconds: float) -> dict[str, str]:
    mapping: dict[str, str] = {}
    try:
        throttle_api_call(api_min_interval_seconds, reason="wyze_camera_list")
        cameras = client.cameras.list()
    except Exception as exc:  # noqa: BLE001
        logging.warning("Could not fetch camera list for nickname mapping: %s", exc)
        return mapping

    for camera in cameras:
        mac = str(getattr(camera, "mac", "") or "").strip().upper()
        if not mac:
            continue
        nickname = str(getattr(camera, "nickname", "") or "").strip()
        if nickname:
            mapping[mac] = nickname
    return mapping


def choose_video_urls(event) -> list[str]:
    primary: list[str] = []
    secondary: list[str] = []
    preview: list[str] = []
    seen: set[str] = set()

    for file_obj in event.files or []:
        url = (file_obj.url or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)

        lower = url.lower()
        is_mp4 = ".mp4" in lower
        if not is_mp4:
            continue

        if "_13_3_0/" in lower:
            # Treat 13_3_0 as preview-only fallback. Full clips are typically 13_2_0.
            preview.append(url)
            continue

        if file_obj.type == EventFileType.VIDEO:
            # Canonical full clip URL from API response.
            primary.append(url)
            continue
        secondary.append(url)

    return primary + secondary + preview


def extract_event_id_from_filename(filename: str) -> Optional[str]:
    if not filename.startswith(FILENAME_PREFIX) or not filename.endswith(".mp4"):
        return None
    parts = filename.split("_")
    if len(parts) < 3:
        return None
    event_id = parts[2].strip()
    return event_id or None


def build_archive_event_map(archive_dir: Path) -> dict[str, Path]:
    event_map: dict[str, Path] = {}
    if not archive_dir.exists():
        return event_map

    for path in archive_dir.rglob(f"{FILENAME_PREFIX}*.mp4"):
        if not path.is_file():
            continue
        event_id = extract_event_id_from_filename(path.name)
        if not event_id:
            continue
        current = event_map.get(event_id)
        if current is None:
            event_map[event_id] = path
            continue
        try:
            if path.stat().st_mtime > current.stat().st_mtime:
                event_map[event_id] = path
        except OSError:
            continue
    return event_map


def event_filename(
    event,
    categories: Iterable[str],
    *,
    camera_label: Optional[str],
    ai_labels: Sequence[str],
) -> str:
    ts = event_time_or_now(event).strftime("%Y%m%dT%H%M%S")
    cats = "-".join(sorted(categories))
    camera_token = safe_filename_token(camera_label, fallback=str(event.mac)[-4:].lower())
    ai_token = "-".join(ai_labels) if ai_labels else "none"
    return f"{FILENAME_PREFIX}{ts}_{event.id}_{cats}_cam-{camera_token}_ai-{ai_token}.mp4"


def build_event_media_metadata(
    event,
    *,
    camera_label: Optional[str],
    categories: Sequence[str],
    ai_labels: Sequence[str],
) -> dict[str, str]:
    event_time = event_time_or_now(event)
    event_time_local = event_time.isoformat(timespec="seconds")
    event_time_utc = to_utc_creation_time(event_time)
    camera_text = (camera_label or "").strip() or str(event.mac)
    motion_text = ",".join(categories) if categories else "motion"
    ai_text = ",".join(ai_labels) if ai_labels else "none"
    return {
        "title": f"Wyze Event {event.id}",
        "artist": camera_text,
        "album": "Wyze Events",
        "date": event_time_local,
        "creation_time": event_time_utc,
        "com.apple.quicktime.creationdate": event_time_local,
        "genre": "security",
        "comment": (
            f"event_id={event.id};device_mac={event.mac};device_model={getattr(event, 'model', '')};"
            f"categories={motion_text};ai_tags={ai_text};camera={camera_text}"
        ),
    }


def download_file(
    url: str,
    dest: Path,
    timeout: int,
    dry_run: bool,
    web_app_token: Optional[str],
) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dry_run:
        logging.info("[dry-run] Download %s -> %s", url, dest)
        return

    headers_to_try: list[dict[str, str]] = [{}]
    if web_app_token:
        headers_to_try.extend(
            [
                {"Wyze-Authorization": web_app_token},
                {"access_token": web_app_token},
                {"Authorization": f"Bearer {web_app_token}"},
                {"Cookie": f"web_app_token={web_app_token}"},
                {"token": web_app_token},
            ]
        )

    last_error: Optional[Exception] = None
    for headers in headers_to_try:
        try:
            with requests.get(url, timeout=timeout, stream=True, headers=headers) as response:
                response.raise_for_status()
                with dest.open("wb") as handle:
                    for chunk in response.iter_content(chunk_size=1024 * 256):
                        if chunk:
                            handle.write(chunk)
            return
        except requests.HTTPError as exc:
            last_error = exc
            status = exc.response.status_code if exc.response is not None else "unknown"
            # Most common issue for event URLs is auth mismatch. Keep trying alternate headers.
            logging.debug("Download attempt failed (status=%s, headers=%s): %s", status, bool(headers), exc)
            continue

    if last_error:
        raise last_error
    raise RuntimeError("Download failed with no specific error.")


def embed_video_metadata_inplace(
    path: Path,
    *,
    metadata: dict[str, str],
    ffmpeg_path: str,
    timeout: int,
    dry_run: bool,
) -> bool:
    if not metadata:
        return False
    if dry_run:
        logging.info("[dry-run] ffmpeg metadata embed %s", path)
        return True
    if not path.exists():
        return False

    temp_path = path.with_name(path.name + ".meta.tmp.mp4")
    success = False

    def build_command(*, mode: str) -> list[str]:
        command = [
            ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(path),
            "-sn",
            "-dn",
        ]
        if mode == "copy":
            command.extend(["-map", "0", "-c", "copy"])
        elif mode == "transcode_audio":
            command.extend(
                [
                    "-map",
                    "0:v:0",
                    "-map",
                    "0:a:0?",
                    "-c:v",
                    "copy",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "96k",
                ]
            )
        elif mode == "video_only":
            command.extend(["-map", "0:v:0", "-c:v", "copy", "-an"])
        else:
            raise ValueError(f"Unknown ffmpeg metadata mode: {mode}")
        command.extend(["-movflags", "use_metadata_tags"])
        for key, value in metadata.items():
            if value:
                command.extend(["-metadata", f"{key}={value}"])
        command.append(str(temp_path))
        return command

    commands = [
        ("copy", build_command(mode="copy")),
        ("transcode_audio", build_command(mode="transcode_audio")),
        ("video_only", build_command(mode="video_only")),
    ]

    try:
        last_error: Optional[subprocess.CalledProcessError] = None
        for mode, command in commands:
            try:
                subprocess.run(
                    command,
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=max(timeout, 30),
                )
                success = True
                break
            except subprocess.CalledProcessError as exc:
                last_error = exc
                stderr = (exc.stderr or "").strip()
                logging.warning(
                    "ffmpeg metadata embed failed in mode=%s for %s; trying next mode: %s",
                    mode,
                    path,
                    stderr or exc,
                )
                continue
        if not success:
            logging.warning(
                "Metadata embed skipped for %s after ffmpeg retries: %s",
                path,
                (last_error.stderr or "").strip() if last_error else "unknown error",
            )
            return False
    finally:
        if not success and temp_path.exists():
            temp_path.unlink()
    temp_path.replace(path)
    return True


def adb_base_cmd(config: Config) -> list[str]:
    base = [config.adb_path]
    if config.adb_serial:
        base.extend(["-s", config.adb_serial])
    return base


def run_adb(config: Config, args: Sequence[str], check: bool = True) -> subprocess.CompletedProcess:
    command = adb_base_cmd(config) + list(args)
    return subprocess.run(command, check=check, capture_output=True, text=True)


def ensure_adb_device(config: Config) -> None:
    result = run_adb(config, ["devices"], check=True)
    lines = [line.strip() for line in result.stdout.splitlines()]
    devices = [line for line in lines[1:] if line.endswith("\tdevice")]
    if config.adb_serial:
        for line in devices:
            if line.startswith(f"{config.adb_serial}\t"):
                return
        raise RuntimeError(f"ADB device not found for serial '{config.adb_serial}'.")
    if not devices:
        raise RuntimeError("No ADB device in 'device' state. Check USB connection and debugging authorization.")


def restart_phone_app(config: Config, package: str, *, pause_seconds: int) -> None:
    target_package = (package or "").strip()
    if not target_package:
        raise RuntimeError("App package for restart must not be empty.")

    if config.dry_run:
        logging.info("[dry-run] adb shell am force-stop %s", target_package)
        if pause_seconds > 0:
            logging.info("[dry-run] sleep %ss before relaunch", pause_seconds)
        logging.info(
            "[dry-run] adb shell monkey -p %s -c android.intent.category.LAUNCHER 1",
            target_package,
        )
        return

    ensure_adb_device(config)
    stop_result = run_adb(config, ["shell", "am", "force-stop", target_package], check=False)
    if stop_result.returncode != 0:
        stderr = (stop_result.stderr or "").strip()
        stdout = (stop_result.stdout or "").strip()
        logging.warning(
            "force-stop returned rc=%s for package %s: %s",
            stop_result.returncode,
            target_package,
            stderr or stdout or "no output",
        )

    if pause_seconds > 0:
        time.sleep(pause_seconds)

    start_result = run_adb(
        config,
        ["shell", "monkey", "-p", target_package, "-c", "android.intent.category.LAUNCHER", "1"],
        check=False,
    )
    if start_result.returncode != 0:
        stderr = (start_result.stderr or "").strip()
        stdout = (start_result.stdout or "").strip()
        raise RuntimeError(
            f"Failed to relaunch app {target_package} (rc={start_result.returncode}): {stderr or stdout or 'no output'}"
        )


def set_local_file_times(path: Path, *, event_time: datetime, dry_run: bool) -> None:
    if dry_run:
        logging.info("[dry-run] set local mtime %s -> %s", path, event_time.isoformat(timespec="seconds"))
        return
    if not path.exists():
        return

    try:
        ts = event_time.timestamp()
        os.utime(path, (ts, ts))
    except OSError as exc:
        logging.warning("Failed to set local file mtime for %s: %s", path, exc)


def set_phone_file_time(config: Config, remote_path: str, *, event_time: datetime) -> None:
    local_time = to_local_naive_time(event_time)
    touch_time = local_time.strftime("%Y%m%d%H%M.%S")
    result = run_adb(config, ["shell", "touch", "-t", touch_time, remote_path], check=False)
    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        stdout = (result.stdout or "").strip()
        logging.warning(
            "Failed to set phone file time for %s (touch -t %s): %s",
            remote_path,
            touch_time,
            stderr or stdout or f"exit={result.returncode}",
        )


def adb_push(config: Config, local_path: Path, *, event_time: Optional[datetime] = None) -> str:
    remote_dir = config.phone_dir.rstrip("/")
    remote_path = f"{remote_dir}/{local_path.name}"

    if config.dry_run:
        logging.info("[dry-run] adb push %s -> %s", local_path, remote_path)
        if event_time is not None:
            logging.info(
                "[dry-run] adb shell touch -t %s %s",
                to_local_naive_time(event_time).strftime("%Y%m%d%H%M.%S"),
                remote_path,
            )
        return remote_path

    run_adb(config, ["shell", "mkdir", "-p", remote_dir], check=True)
    run_adb(config, ["push", str(local_path), remote_path], check=True)
    if event_time is not None:
        set_phone_file_time(config, remote_path, event_time=event_time)
    return remote_path


def list_managed_phone_files(config: Config) -> list[str]:
    result = run_adb(config, ["shell", "ls", "-1", config.phone_dir], check=False)
    if result.returncode != 0:
        stderr = (result.stderr or "").lower()
        if "no such file" in stderr:
            return []
        raise RuntimeError(f"Failed to list phone files: {result.stderr.strip()}")

    names = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    return sorted(name for name in names if name.startswith(FILENAME_PREFIX))


def parse_filename_time(filename: str) -> Optional[datetime]:
    # Name shape: wyze_YYYYMMDDTHHMMSS_eventId_motion-person.mp4
    parts = filename.split("_")
    if len(parts) < 3:
        return None
    try:
        return datetime.strptime(parts[1], "%Y%m%dT%H%M%S")
    except ValueError:
        return None


def prune_local_archive(config: Config) -> None:
    if config.archive_retention_days < 1:
        return
    if not config.archive_dir.exists():
        return

    cutoff = datetime.now() - timedelta(days=config.archive_retention_days)
    deleted = 0
    for file_path in config.archive_dir.rglob(f"{FILENAME_PREFIX}*.mp4"):
        if not file_path.is_file():
            continue
        file_time = parse_filename_time(file_path.name)
        if file_time is None:
            try:
                file_time = datetime.fromtimestamp(file_path.stat().st_mtime)
            except OSError:
                continue
        if file_time >= cutoff:
            continue

        logging.info("Deleting old local archive file: %s", file_path)
        if config.dry_run:
            deleted += 1
            continue
        try:
            file_path.unlink()
            deleted += 1
        except OSError as exc:
            logging.warning("Failed deleting %s: %s", file_path, exc)

    if deleted:
        logging.info("Pruned %s local archive file(s) older than %s days.", deleted, config.archive_retention_days)


def delete_phone_file(config: Config, filename: str) -> None:
    remote = f"{config.phone_dir.rstrip('/')}/{filename}"
    if config.dry_run:
        logging.info("[dry-run] adb shell rm -f %s", remote)
        return
    run_adb(config, ["shell", "rm", "-f", remote], check=True)


def phone_dir_size_kib(config: Config) -> Optional[int]:
    result = run_adb(config, ["shell", "du", "-s", config.phone_dir], check=False)
    if result.returncode != 0:
        logging.warning("Could not get phone dir size: %s", result.stderr.strip())
        return None
    first = (result.stdout or "").split(maxsplit=1)
    if not first:
        return None
    try:
        return int(first[0])
    except ValueError:
        return None


def prune_phone_storage(config: Config) -> None:
    if not config.enable_adb_push or not config.phone_prune_enabled:
        return

    managed_files = list_managed_phone_files(config)
    if not managed_files:
        return

    cutoff = datetime.now() - timedelta(hours=config.phone_prune_retention_hours)
    for filename in managed_files:
        file_time = parse_filename_time(filename)
        if file_time and file_time < cutoff:
            logging.info("Deleting old phone file: %s", filename)
            delete_phone_file(config, filename)

    max_kib = config.phone_prune_max_gb * 1024 * 1024
    size_kib = phone_dir_size_kib(config)
    while size_kib is not None and size_kib > max_kib:
        managed_files = list_managed_phone_files(config)
        if not managed_files:
            break
        oldest = managed_files[0]
        logging.info(
            "Phone folder above cap (%s KiB > %s KiB). Deleting %s",
            size_kib,
            max_kib,
            oldest,
        )
        delete_phone_file(config, oldest)
        size_kib = phone_dir_size_kib(config)


def process_events(client: Client, conn: sqlite3.Connection, config: Config, begin: datetime, end: datetime) -> tuple[int, int, int]:
    window_started = time.monotonic()
    route_counts: Counter[str] = Counter()
    alarm_counter: Counter[str] = Counter()
    category_counter: Counter[str] = Counter()
    url_kind_counter: Counter[str] = Counter()
    failure_counter: Counter[str] = Counter()

    events = list_events(client, config, begin, end)
    route_counts["events_fetched"] = len(events)
    logging.info("Fetched %s events.", len(events))
    if not events:
        suggested_lookback = max(config.initial_lookback_minutes, 1440)
        logging.info(
            "No matching events found in this window. "
            "Try a wider lookback using --force-lookback-minutes %s.",
            suggested_lookback,
        )

    event_contexts: dict[str, dict[str, Any]] = {}
    if config.enable_kvs_replay:
        try:
            event_contexts = list_event_contexts(client, config, begin, end)
            logging.info("Prepared KVS replay context for %s events.", len(event_contexts))
        except Exception as exc:  # noqa: BLE001
            logging.warning("Failed to prepare KVS replay context. Will use direct event URLs only: %s", exc)
            failure_counter["context_fetch_failed"] += 1

    context_hits = sum(1 for event in events if str(event.id) in event_contexts)
    if config.enable_kvs_replay and events:
        logging.info(
            "KVS context coverage: %s/%s events (%.1f%%).",
            context_hits,
            len(events),
            (context_hits / len(events)) * 100.0,
        )

    app_access_token = getattr(client, "_token", None)
    camera_name_map = build_camera_name_map(client, api_min_interval_seconds=config.api_min_interval_seconds)
    if camera_name_map:
        logging.info("Loaded %s camera nicknames for filename metadata.", len(camera_name_map))
    archive_event_map = build_archive_event_map(config.archive_dir)
    if archive_event_map:
        logging.info("Indexed %s existing archived events.", len(archive_event_map))
    processed = 0
    skipped = 0
    failed = 0
    kvs_runtime_disabled = False
    phone_existing_files: Optional[set[str]] = None

    if config.enable_adb_push:
        ensure_adb_device(config)
        try:
            phone_existing_files = set(list_managed_phone_files(config))
            logging.info("Indexed %s existing managed files on phone.", len(phone_existing_files))
        except Exception as exc:  # noqa: BLE001
            logging.warning("Could not index existing phone files. Will still attempt pushes: %s", exc)
            failure_counter["phone_index_failed"] += 1

    for event in events:
        route_counts["events_seen"] += 1
        event_id = str(event.id)
        event_time = event_time_or_now(event)
        alarm_label = get_event_alarm_label(event)
        alarm_counter[alarm_label] += 1

        event_categories = get_event_categories(event)
        if config.sync_all_events:
            categories = sorted(event_categories)
        else:
            categories = sorted(event_categories & config.categories)
        if not categories:
            route_counts["skipped_by_category"] += 1
            skipped += 1
            logging.debug(
                "Skip event %s: category filter mismatch (event_categories=%s allowed=%s).",
                event_id,
                ",".join(sorted(event_categories)),
                ",".join(sorted(config.categories)),
            )
            continue
        for category in categories:
            category_counter[category] += 1

        existing_archive_path = archive_event_map.get(event_id)
        force_redownload_existing_archive = False
        if existing_archive_path and existing_archive_path.exists():
            if is_preview_like_video(
                existing_archive_path,
                ffprobe_path=config.ffprobe_path,
                timeout=config.request_timeout_seconds,
            ):
                force_redownload_existing_archive = True
                route_counts["archive_preview_reprocess"] += 1
                logging.warning(
                    "Existing archive for event %s looks like preview clip (low FPS/frames). Re-downloading: %s",
                    event_id,
                    existing_archive_path,
                )
            else:
                route_counts["archive_hit"] += 1
                status = "already_archived"
                phone_path = None
                if config.enable_adb_push:
                    phone_name = existing_archive_path.name
                    already_on_phone = phone_existing_files is not None and phone_name in phone_existing_files
                    if already_on_phone:
                        route_counts["archive_hit_already_on_phone"] += 1
                        phone_path = f"{config.phone_dir.rstrip('/')}/{phone_name}"
                    else:
                        try:
                            route_counts["archive_push_attempt"] += 1
                            logging.info(
                                "Event %s already archived locally. Pushing existing file to phone.",
                                event_id,
                            )
                            phone_path = adb_push(config, existing_archive_path, event_time=event_time)
                            status = "pushed_from_archive"
                            route_counts["archive_push_success"] += 1
                            if phone_existing_files is not None:
                                phone_existing_files.add(phone_name)
                        except Exception as exc:  # noqa: BLE001
                            route_counts["archive_push_failed"] += 1
                            failure_counter["archive_push_failed"] += 1
                            failed += 1
                            logging.exception("Failed pushing already-archived event %s to phone: %s", event_id, exc)
                            mark_event(
                                conn,
                                event_id=event_id,
                                event_ts=event_time,
                                device_mac=event.mac,
                                categories=categories,
                                status="archive_push_failed",
                                local_path=existing_archive_path,
                                phone_path=None,
                            )
                            continue

                mark_event(
                    conn,
                    event_id=event_id,
                    event_ts=event_time,
                    device_mac=event.mac,
                    categories=categories,
                    status=status,
                    local_path=existing_archive_path,
                    phone_path=phone_path,
                )
                if status == "pushed_from_archive":
                    route_counts["processed_from_archive"] += 1
                    processed += 1
                else:
                    route_counts["skipped_already_archived"] += 1
                    logging.info("Skipping event %s: already archived at %s", event_id, existing_archive_path)
                    skipped += 1
                continue

        if force_redownload_existing_archive and existing_archive_path:
            archive_event_map.pop(event_id, None)
            route_counts["reprocessed_from_archive_preview"] += 1

        # Local archive is the source of truth for dedupe.
        # Even if this event exists in DB history, process again when the file is missing.
        if event_already_processed(conn, event_id):
            route_counts["reprocessed_from_db_history"] += 1
            if force_redownload_existing_archive:
                logging.info(
                    "Event %s exists in DB history and preview-like archive was invalidated. Re-processing.",
                    event_id,
                )
            else:
                logging.info("Event %s exists in DB history but not in archive folder. Re-processing.", event_id)

        event_context = event_contexts.get(event_id)
        video_urls = choose_video_urls(event)
        if video_urls and not config.allow_preview_fallback:
            filtered_urls: list[str] = []
            for candidate_url in video_urls:
                if classify_video_url(candidate_url) == "preview_13_3_0":
                    route_counts["direct_url_preview_blocked"] += 1
                    continue
                filtered_urls.append(candidate_url)
            video_urls = filtered_urls
        ai_labels = get_event_ai_tokens(event)
        tag_labels = get_event_tag_labels(event)
        camera_label = camera_name_map.get(str(event.mac).strip().upper())
        if event_context:
            route_counts["events_with_kvs_context"] += 1
        else:
            route_counts["events_without_kvs_context"] += 1
        if video_urls:
            route_counts["events_with_video_urls"] += 1
        else:
            route_counts["events_without_video_urls"] += 1
        if video_urls:
            url_kind_counter[classify_video_url(video_urls[0])] += 1

        logging.debug(
            "Event %s candidates: alarm=%s categories=%s tags=%s kvs_ctx=%s video_urls=%s first_url_kind=%s",
            event_id,
            alarm_label,
            ",".join(categories),
            ",".join(tag_labels) if tag_labels else "none",
            bool(event_context),
            len(video_urls),
            classify_video_url(video_urls[0]) if video_urls else "none",
        )

        media_metadata = build_event_media_metadata(
            event,
            camera_label=camera_label,
            categories=categories,
            ai_labels=ai_labels,
        )
        if not event_context and not video_urls:
            route_counts["skipped_no_video_source"] += 1
            logging.info("Skipping event %s: no video URL found and no KVS context.", event_id)
            mark_event(
                conn,
                event_id=event_id,
                event_ts=event_time,
                device_mac=event.mac,
                categories=categories,
                status="no_video",
                local_path=None,
                phone_path=None,
            )
            skipped += 1
            continue

        archive_subdir = config.archive_dir / event_time.strftime("%Y-%m-%d")
        local_path = archive_subdir / event_filename(
            event,
            categories,
            camera_label=camera_label,
            ai_labels=ai_labels,
        )

        refresh_temp_path: Optional[Path] = None
        try:
            if force_redownload_existing_archive or not local_path.exists():
                downloaded = False
                last_error: Optional[Exception] = None
                downloaded_by_kvs = False
                download_target_path = local_path
                if force_redownload_existing_archive and local_path.exists():
                    refresh_temp_path = local_path.with_name(local_path.name + ".refresh.tmp.mp4")
                    if refresh_temp_path.exists():
                        refresh_temp_path.unlink()
                    download_target_path = refresh_temp_path
                    route_counts["archive_preview_refresh_attempted"] += 1

                if config.enable_kvs_replay:
                    if kvs_runtime_disabled:
                        route_counts["kvs_skipped_runtime_disabled"] += 1
                    elif event_context:
                        route_counts["kvs_attempted"] += 1
                        try:
                            logging.info(
                                "Downloading event %s via KVS replay -> %s",
                                event_id,
                                download_target_path,
                            )
                            manifest_url = get_replay_manifest_url(
                                event_context,
                                access_token=(app_access_token or config.web_app_token),
                                timeout=config.request_timeout_seconds,
                            )
                            download_replay_with_ffmpeg(
                                manifest_url,
                                download_target_path,
                                ffmpeg_path=config.ffmpeg_path,
                                timeout=config.request_timeout_seconds,
                                metadata=(media_metadata if config.embed_video_metadata else None),
                                dry_run=config.dry_run,
                            )
                            route_counts["kvs_success"] += 1
                            downloaded = True
                            downloaded_by_kvs = True
                        except FileNotFoundError as exc:
                            kvs_runtime_disabled = True
                            route_counts["kvs_failed_missing_ffmpeg"] += 1
                            failure_counter["kvs_failed_missing_ffmpeg"] += 1
                            last_error = exc
                            logging.warning("ffmpeg not found (%s). Disabling KVS replay path for this run.", config.ffmpeg_path)
                        except Exception as exc:  # noqa: BLE001
                            route_counts["kvs_failed"] += 1
                            failure_counter["kvs_failed"] += 1
                            last_error = exc
                            logging.warning("KVS replay path failed for event %s: %s", event_id, exc)
                    else:
                        route_counts["kvs_skipped_no_context"] += 1
                        logging.debug("Event %s has no KVS context. Falling back to direct URLs.", event_id)

                if not downloaded:
                    route_counts["direct_url_path_used"] += 1
                    if not video_urls:
                        route_counts["failed_no_downloadable_url"] += 1
                        raise last_error or RuntimeError("No non-preview downloadable event URL found.")

                    last_http_error: Optional[requests.HTTPError] = None
                    for index, candidate_url in enumerate(video_urls):
                        url_kind = classify_video_url(candidate_url)
                        url_kind_counter[url_kind] += 1
                        try:
                            route_counts["direct_url_attempted"] += 1
                            logging.info(
                                "Downloading event %s (url %s/%s kind=%s) -> %s",
                                event_id,
                                index + 1,
                                len(video_urls),
                                url_kind,
                                download_target_path,
                            )
                            download_file(
                                candidate_url,
                                download_target_path,
                                timeout=config.request_timeout_seconds,
                                dry_run=config.dry_run,
                                web_app_token=(config.web_app_token or app_access_token),
                            )
                            route_counts["direct_url_success"] += 1
                            last_http_error = None
                            downloaded = True
                            break
                        except requests.HTTPError as exc:
                            route_counts["direct_url_http_error"] += 1
                            last_http_error = exc
                            status_code = exc.response.status_code if exc.response is not None else None
                            if index + 1 < len(video_urls) and status_code in {401, 403, 404}:
                                logging.info(
                                    "Event %s URL %s/%s failed with HTTP %s, trying fallback URL.",
                                    event_id,
                                    index + 1,
                                    len(video_urls),
                                    status_code,
                                )
                                continue
                            raise
                    if not downloaded and last_http_error is not None:
                        route_counts["direct_url_failed"] += 1
                        raise last_http_error

                if downloaded and config.embed_video_metadata and not downloaded_by_kvs:
                    route_counts["metadata_embed_attempted"] += 1
                    metadata_embedded = embed_video_metadata_inplace(
                        download_target_path,
                        metadata=media_metadata,
                        ffmpeg_path=config.ffmpeg_path,
                        timeout=config.request_timeout_seconds,
                        dry_run=config.dry_run,
                    )
                    if metadata_embedded:
                        route_counts["metadata_embed_success"] += 1
                    else:
                        route_counts["metadata_embed_skipped_or_failed"] += 1

                if downloaded and refresh_temp_path is not None:
                    refresh_temp_path.replace(local_path)
                    route_counts["archive_preview_replaced"] += 1
                    logging.info("Replaced preview-like archive after successful re-download: %s", local_path)
                elif refresh_temp_path is not None and refresh_temp_path.exists():
                    refresh_temp_path.unlink()
            else:
                route_counts["archive_local_exists_reused"] += 1
                logging.info("Archive already exists for event %s: %s", event_id, local_path)

            set_local_file_times(local_path, event_time=event_time, dry_run=config.dry_run)

            phone_path = None
            status = "downloaded"
            if config.enable_adb_push:
                route_counts["phone_push_attempted"] += 1
                phone_path = adb_push(config, local_path, event_time=event_time)
                route_counts["phone_push_success"] += 1
                status = "pushed"
            else:
                route_counts["phone_push_disabled"] += 1

            mark_event(
                conn,
                event_id=event_id,
                event_ts=event_time,
                device_mac=event.mac,
                categories=categories,
                status=status,
                local_path=local_path,
                phone_path=phone_path,
            )
            archive_event_map[event_id] = local_path
            route_counts["processed_success"] += 1
            processed += 1
        except requests.HTTPError as exc:
            failed += 1
            route_counts["failed_http"] += 1
            status = exc.response.status_code if exc.response is not None else "unknown"
            failure_counter[f"http_{status}"] += 1
            logging.warning("Failed event %s with HTTP %s (likely auth/url issue).", event_id, status)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            route_counts["failed_exception"] += 1
            failure_counter[type(exc).__name__] += 1
            logging.exception("Failed processing event %s: %s", event_id, exc)
            if refresh_temp_path is not None and refresh_temp_path.exists():
                try:
                    refresh_temp_path.unlink()
                except OSError:
                    pass

    elapsed = time.monotonic() - window_started
    logging.info(
        "Route summary: fetched=%s seen=%s processed=%s skipped=%s failed=%s "
        "archive_hit=%s archive_preview_reprocess=%s archive_preview_replaced=%s reprocessed=%s "
        "kvs_context=%s no_kvs_context=%s "
        "kvs_attempted=%s kvs_success=%s kvs_failed=%s direct_used=%s direct_preview_blocked=%s "
        "direct_success=%s direct_http_errors=%s no_video_source=%s "
        "phone_push_success=%s metadata_embed_success=%s elapsed=%.1fs",
        route_counts.get("events_fetched", 0),
        route_counts.get("events_seen", 0),
        processed,
        skipped,
        failed,
        route_counts.get("archive_hit", 0),
        route_counts.get("archive_preview_reprocess", 0),
        route_counts.get("archive_preview_replaced", 0),
        route_counts.get("reprocessed_from_db_history", 0),
        route_counts.get("events_with_kvs_context", 0),
        route_counts.get("events_without_kvs_context", 0),
        route_counts.get("kvs_attempted", 0),
        route_counts.get("kvs_success", 0),
        route_counts.get("kvs_failed", 0) + route_counts.get("kvs_failed_missing_ffmpeg", 0),
        route_counts.get("direct_url_path_used", 0),
        route_counts.get("direct_url_preview_blocked", 0),
        route_counts.get("direct_url_success", 0),
        route_counts.get("direct_url_http_error", 0),
        route_counts.get("skipped_no_video_source", 0),
        route_counts.get("phone_push_success", 0),
        route_counts.get("metadata_embed_success", 0),
        elapsed,
    )
    logging.info("Alarm distribution: %s", format_counter(alarm_counter))
    logging.info("Category distribution: %s", format_counter(category_counter))
    logging.info("Video URL kind distribution: %s", format_counter(url_kind_counter))
    if failure_counter:
        logging.info("Failure reason distribution: %s", format_counter(failure_counter))
    logging.debug("Detailed route counters: %s", dict(route_counts))

    return processed, skipped, failed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", default=DEFAULT_ENV_FILE, help="Path to .env file (default: .env)")
    parser.add_argument(
        "--credentials-file",
        default=DEFAULT_CREDENTIALS_PATH,
        help="Path to local credential cache JSON (default: data/credentials.json)",
    )
    parser.add_argument(
        "--web-session-file",
        default=DEFAULT_WEB_SESSION_PATH,
        help="Path to saved my.wyze.com browser session JSON (default: data/web_session.json)",
    )
    parser.add_argument("--log-level", default=DEFAULT_LOG_LEVEL, help="DEBUG, INFO, WARNING, ERROR")
    parser.add_argument("--dry-run", action="store_true", help="Print actions without download/push/delete")
    parser.add_argument(
        "--interactive-login",
        action="store_true",
        help="Prompt for missing WYZE_* credentials instead of failing.",
    )
    parser.add_argument(
        "--no-adb",
        action="store_true",
        help="Disable ADB push and run download/archive only.",
    )
    parser.add_argument(
        "--ignore-state",
        action="store_true",
        help="Ignore saved last poll time and use INITIAL_LOOKBACK_MINUTES (when ALWAYS_LOOKBACK_WINDOW=false).",
    )
    parser.add_argument(
        "--force-lookback-minutes",
        type=int,
        default=None,
        help="Force query window to the last N minutes (overrides saved state).",
    )
    parser.add_argument(
        "--force-begin",
        default=None,
        help="Force query begin datetime (ISO-8601, local or with timezone).",
    )
    parser.add_argument(
        "--force-end",
        default=None,
        help="Force query end datetime (ISO-8601). Requires --force-begin.",
    )
    return parser


def log_runtime_context(
    config: Config,
    *,
    begin: datetime,
    end: datetime,
    args: argparse.Namespace,
) -> None:
    device_scope = ",".join(config.device_macs) if config.device_macs else "all"
    logging.info(
        "Runtime config: window=%s->%s device_scope=%s adb=%s kvs=%s embed_metadata=%s "
        "sync_all=%s categories=%s max_pages=%s max_events=%s dry_run=%s "
        "allow_preview_fallback=%s ffprobe=%s api_min_interval_seconds=%s "
        "restart_photos=%s photos_package=%s photos_restart_pause_seconds=%s",
        begin.isoformat(timespec="seconds"),
        end.isoformat(timespec="seconds"),
        device_scope,
        config.enable_adb_push,
        config.enable_kvs_replay,
        config.embed_video_metadata,
        config.sync_all_events,
        ",".join(sorted(config.categories)) if config.categories else "n/a",
        config.max_pages_per_run,
        config.max_events_per_run,
        config.dry_run,
        config.allow_preview_fallback,
        config.ffprobe_path,
        config.api_min_interval_seconds,
        config.restart_photos_after_push,
        config.photos_package,
        config.photos_restart_pause_seconds,
    )
    logging.debug(
        "Paths: db=%s session=%s credentials=%s web_session=%s archive=%s phone_dir=%s "
        "ignore_state=%s force_lookback=%s force_begin=%s force_end=%s",
        config.db_path,
        config.session_path,
        config.credentials_path,
        config.web_session_path,
        config.archive_dir,
        config.phone_dir,
        args.ignore_state,
        args.force_lookback_minutes,
        args.force_begin,
        args.force_end,
    )


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    try:
        run_started = time.monotonic()
        config = load_config(
            args.env_file,
            dry_run=args.dry_run,
            interactive_login=args.interactive_login,
            no_adb=args.no_adb,
            credentials_file=args.credentials_file,
        )
        if args.web_session_file:
            config = replace(config, web_session_path=Path(args.web_session_file).expanduser())
        if config.sync_all_events:
            logging.info("Event filter: all event types (SYNC_ALL_EVENTS=true).")
        else:
            logging.info(
                "Event filter: categories=%s (SYNC_ALL_EVENTS=false).",
                ",".join(sorted(config.categories)),
            )

        force_begin = parse_iso_datetime(args.force_begin, field_name="--force-begin") if args.force_begin else None
        force_end = parse_iso_datetime(args.force_end, field_name="--force-end") if args.force_end else None
        if force_end and not force_begin:
            raise RuntimeError("--force-end requires --force-begin")
        if force_begin and args.force_lookback_minutes is not None:
            raise RuntimeError("--force-begin/--force-end cannot be combined with --force-lookback-minutes")

        conn = init_db(config.db_path)
        begin, end = compute_window(
            conn,
            config,
            ignore_state=args.ignore_state,
            force_lookback_minutes=args.force_lookback_minutes,
            force_begin=force_begin,
            force_end=force_end,
        )
        logging.info("Polling window: %s -> %s", begin, end)
        log_runtime_context(config, begin=begin, end=end, args=args)
        if config.auto_refresh_web_token:
            refreshed = refresh_web_token_from_saved_session(config)
            if refreshed:
                config = replace(config, web_app_token=refreshed)
        else:
            logging.info("WEB_APP_TOKEN auto-refresh disabled (AUTO_REFRESH_WEB_TOKEN=false).")
        client = build_client(config)
        persist_credentials(config)
        processed, skipped, failed = process_events(client, conn, config, begin, end)
        prune_local_archive(config)
        prune_phone_storage(config)
        photos_restarted = False
        if config.enable_adb_push and config.restart_photos_after_push:
            if processed > 0:
                try:
                    logging.info(
                        "Restarting app %s after successful push run (processed=%s).",
                        config.photos_package,
                        processed,
                    )
                    restart_phone_app(
                        config,
                        config.photos_package,
                        pause_seconds=config.photos_restart_pause_seconds,
                    )
                    photos_restarted = True
                    logging.info("App restart completed: %s", config.photos_package)
                except Exception as exc:  # noqa: BLE001
                    logging.warning("App restart failed for %s: %s", config.photos_package, exc)
            else:
                logging.info(
                    "Skipping app restart (%s): no successful pushes in this run.",
                    config.photos_package,
                )
        elif config.restart_photos_after_push and not config.enable_adb_push:
            logging.info("App restart requested but ADB push is disabled; skipping app restart.")
        save_session(config.session_path, client)
        set_meta(conn, "last_poll_end", end.isoformat(timespec="seconds"))
        total_elapsed = time.monotonic() - run_started
        logging.info(
            "Done. processed=%s skipped=%s failed=%s photos_restarted=%s elapsed=%.1fs",
            processed,
            skipped,
            failed,
            photos_restarted,
            total_elapsed,
        )
        return 0 if failed == 0 else 1
    except WyzeApiError as exc:
        logging.error("Wyze API error: %s", exc)
        return 2
    except FileNotFoundError as exc:
        logging.error("Missing executable or file: %s", exc)
        return 2
    except Exception as exc:  # noqa: BLE001
        logging.exception("Fatal error: %s", exc)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
