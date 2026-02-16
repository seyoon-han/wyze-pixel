#!/usr/bin/env python3
"""Capture WEB_APP_TOKEN and browser cookies from my.wyze.com via Playwright CLI."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Optional


DEFAULT_ENV_FILE = ".env"
DEFAULT_WEB_SESSION_FILE = "data/web_session.json"
DEFAULT_LOGIN_URL = "https://my.wyze.com/home"
DEFAULT_SESSION_NAME = "wyzecap"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", default=DEFAULT_ENV_FILE, help="Path to .env (default: .env)")
    parser.add_argument(
        "--web-session-file",
        default=DEFAULT_WEB_SESSION_FILE,
        help="Where to save captured web session JSON (default: data/web_session.json)",
    )
    parser.add_argument(
        "--login-url",
        default=DEFAULT_LOGIN_URL,
        help="my.wyze.com URL to open for login (default: https://my.wyze.com/home)",
    )
    parser.add_argument(
        "--session-name",
        default=DEFAULT_SESSION_NAME,
        help="Playwright CLI session name (default: wyzecap)",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=int,
        default=600,
        help="Wait timeout for web_app_token capture (default: 600)",
    )
    parser.add_argument(
        "--poll-seconds",
        type=int,
        default=3,
        help="Polling interval for token detection (default: 3)",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run browser headless (default is headed for interactive login).",
    )
    return parser.parse_args()


def detect_pwcli() -> Path:
    explicit = os.getenv("PWCLI")
    if explicit:
        return Path(explicit).expanduser()
    codex_home = Path(os.getenv("CODEX_HOME", str(Path.home() / ".codex"))).expanduser()
    return codex_home / "skills/playwright/scripts/playwright_cli.sh"


def normalize_session_name(raw: str) -> str:
    allowed = []
    for char in raw.strip():
        if char.isalnum() or char in {"_", "-"}:
            allowed.append(char)
    name = "".join(allowed) or DEFAULT_SESSION_NAME
    return name[:20]


def run_pwcli(pwcli: Path, session_name: str, args: list[str]) -> str:
    command = [str(pwcli), "--session", session_name] + args
    result = subprocess.run(command, capture_output=True, text=True)
    output = f"{result.stdout}{result.stderr}".strip()
    if result.returncode != 0:
        raise RuntimeError(f"Playwright CLI failed: {' '.join(command)}\n{output}")
    return output


def extract_token_from_storage_state(state: dict) -> Optional[str]:
    origins = state.get("origins")
    if not isinstance(origins, list):
        return None

    for origin in origins:
        if not isinstance(origin, dict):
            continue
        local_items = origin.get("localStorage")
        if not isinstance(local_items, list):
            continue
        for item in local_items:
            if not isinstance(item, dict):
                continue
            if item.get("name") == "web_app_token":
                token = item.get("value")
                if isinstance(token, str) and token.strip():
                    return token.strip()
    return None


def ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def write_json_600(path: Path, data: dict) -> None:
    ensure_parent(path)
    payload = json.dumps(data, indent=2, sort_keys=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(payload, encoding="utf-8")
    os.chmod(temp_path, 0o600)
    temp_path.replace(path)
    os.chmod(path, 0o600)


def upsert_env_value(env_path: Path, key: str, value: str) -> None:
    ensure_parent(env_path)
    lines: list[str] = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()

    replaced = False
    updated: list[str] = []
    for line in lines:
        if line.startswith(f"{key}="):
            updated.append(f"{key}={value}")
            replaced = True
        else:
            updated.append(line)

    if not replaced:
        if updated and updated[-1].strip():
            updated.append("")
        updated.append(f"{key}={value}")

    env_path.write_text("\n".join(updated).rstrip() + "\n", encoding="utf-8")


def main() -> int:
    args = parse_args()
    env_path = Path(args.env_file).expanduser()
    web_session_path = Path(args.web_session_file).expanduser()
    pwcli = detect_pwcli()
    session_name = normalize_session_name(args.session_name)

    if shutil.which("npx") is None:
        print("npx is required. Install Node.js/npm first.", file=sys.stderr)
        return 2
    if not pwcli.exists():
        print(f"Playwright wrapper not found: {pwcli}", file=sys.stderr)
        return 2

    headed_flag = [] if args.headless else ["--headed"]
    browser_opened = False
    state_path = Path(tempfile.gettempdir()) / f"{session_name}.state.json"

    try:
        run_pwcli(pwcli, session_name, ["open", args.login_url] + headed_flag)
        browser_opened = True
        print("Browser opened for my.wyze.com login.")
        print("Complete login in the opened browser window. Waiting for web_app_token...")

        deadline = time.time() + args.timeout_seconds
        token: Optional[str] = None
        latest_state: dict = {}

        while time.time() < deadline:
            run_pwcli(pwcli, session_name, ["state-save", str(state_path)])
            latest_state = json.loads(state_path.read_text(encoding="utf-8"))
            token = extract_token_from_storage_state(latest_state)
            if token:
                break
            time.sleep(max(args.poll_seconds, 1))

        if not token:
            print("Timed out waiting for web_app_token. Keep browser open and try again.", file=sys.stderr)
            return 1

        payload = {
            "captured_at": datetime.now().isoformat(timespec="seconds"),
            "login_url": args.login_url,
            "web_app_token": token,
            "cookies": latest_state.get("cookies", []),
        }
        write_json_600(web_session_path, payload)
        upsert_env_value(env_path, "WEB_APP_TOKEN", token)
        upsert_env_value(env_path, "WEB_SESSION_PATH", str(web_session_path))
        print(f"Saved web session to: {web_session_path}")
        print(f"Updated env file: {env_path}")
        print("WEB_APP_TOKEN capture complete.")
        return 0
    finally:
        if browser_opened:
            try:
                run_pwcli(pwcli, session_name, ["close"])
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
