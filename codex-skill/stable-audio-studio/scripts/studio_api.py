#!/usr/bin/env python3
"""Small local client for Stable Audio 3 Studio's authenticated Agent API."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE_URL = os.environ.get("STUDIO_BASE_URL", "http://127.0.0.1:7860").rstrip("/")
SKILL_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIG_PATHS = tuple(
    path for path in (
        Path(os.environ["STUDIO_AGENT_CONFIG"]).expanduser() if os.environ.get("STUDIO_AGENT_CONFIG") else None,
        Path.cwd() / "agent_api.json",
        REPO_ROOT / "agent_api.json",
        REPO_ROOT / "stable-audio-app" / "agent_api.json",
        SKILL_ROOT / "agent_api.json",
    ) if path is not None
)


def token() -> str:
    for path in CONFIG_PATHS:
        if path.is_file():
            value = str(json.loads(path.read_text(encoding="utf-8")).get("token", ""))
            if value:
                return value
    raise RuntimeError("Studio Agent token not found. Start Studio once, then set STUDIO_AGENT_CONFIG=/path/to/agent_api.json.")


def request(path: str, method: str = "GET", payload: object | None = None, authenticated: bool = True) -> dict:
    headers = {"Accept": "application/json"}
    if authenticated:
        headers["X-Stable-Audio-Token"] = token()
    body = None
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        with urllib.request.urlopen(urllib.request.Request(BASE_URL + path, data=body, headers=headers, method=method), timeout=60) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc


def load_json(value: str) -> object:
    return json.loads(value)


def main() -> int:
    parser = argparse.ArgumentParser(description="Stable Audio Studio local Agent API client")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    commands.add_parser("openapi")
    submit = commands.add_parser("submit")
    submit.add_argument("--file", required=True, type=Path)
    get_job = commands.add_parser("job")
    get_job.add_argument("job_id")
    wait = commands.add_parser("wait")
    wait.add_argument("job_id")
    wait.add_argument("--interval", type=float, default=2.0)
    cancel = commands.add_parser("cancel")
    cancel.add_argument("job_id")
    call = commands.add_parser("call")
    call.add_argument("--path", required=True)
    call.add_argument("--method", default="POST", choices=("GET", "POST"))
    call.add_argument("--json", default="{}")
    args = parser.parse_args()

    if args.command == "openapi":
        result = request("/api/agent/openapi.json", authenticated=False)
    elif args.command == "status":
        result = request("/api/agent/status")
    elif args.command == "submit":
        result = request("/api/agent/batch", "POST", json.loads(args.file.read_text(encoding="utf-8")))
    elif args.command == "job":
        result = request(f"/api/agent/jobs/{args.job_id}")
    elif args.command == "cancel":
        result = request(f"/api/agent/jobs/{args.job_id}/cancel", "POST", {})
    elif args.command == "call":
        if not args.path.startswith("/api/") or args.path.startswith("/api/agent/"):
            raise RuntimeError("call only accepts existing non-Agent /api/ routes")
        payload = None if args.method == "GET" else load_json(args.json)
        result = request(args.path, args.method, payload, authenticated=False)
    else:
        result = request(f"/api/agent/jobs/{args.job_id}")
        while result["status"] in {"queued", "running", "cancelling"}:
            print(json.dumps(result, ensure_ascii=False))
            time.sleep(max(0.5, args.interval))
            result = request(f"/api/agent/jobs/{args.job_id}")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
