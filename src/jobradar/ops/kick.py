"""Start the daily GitHub workflow from AWS, on time.

GitHub's own cron is best effort: our 14:17 UTC run started 7-8 hours late most days and
not at all on Dec 7. An EventBridge schedule (exact to the minute) now invokes the watchdog
Lambda with {"action": "kick"} at 14:17 UTC, and this asks GitHub to start daily.yml, the
same call as `gh workflow run daily`. GitHub's cron stays as the fallback; its gate job skips
it once a run has succeeded since midnight Pacific.

The GitHub token is a fine-grained token limited to this repo with Actions read and write,
kept as a SecureString in SSM at JOBRADAR_KICK_TOKEN_PARAM (only the watchdog role may read
it; the public API cannot). It is never logged.
"""

from __future__ import annotations

import json
import os
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

API = "https://api.github.com"
PACIFIC = ZoneInfo("America/Los_Angeles")


@dataclass
class Kick:
    started: bool = False
    reason: str = ""
    checks: dict = field(default_factory=dict)


def _call(method: str, url: str, token: str, body: dict | None = None, opener=None):
    req = urllib.request.Request(
        url, method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "job-radar-kick"},
    )  # fmt: skip
    with (opener or urllib.request.urlopen)(req, timeout=20) as resp:
        raw = resp.read()
        return resp.status, (json.loads(raw) if raw else None)


def pacific_midnight_utc(now: datetime) -> str:
    """Midnight today in Pacific time, as the UTC timestamp GitHub's run filter takes."""
    local = now.astimezone(PACIFIC).replace(hour=0, minute=0, second=0, microsecond=0)
    return local.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def kick(token: str, repo: str, workflow: str = "daily.yml", ref: str = "main",
         now: datetime | None = None, opener=None) -> Kick:  # fmt: skip
    """Start the workflow unless a run already succeeded, or is running, today (Pacific)."""
    now = now or datetime.now(UTC)
    since = pacific_midnight_utc(now)
    base = f"{API}/repos/{repo}/actions/workflows/{workflow}"
    out = Kick(checks={"since": since})
    _, done = _call("GET", f"{base}/runs?status=success&created=%3E%3D{since}", token,
                    opener=opener)  # fmt: skip
    out.checks["succeeded_today"] = done["total_count"]
    if done["total_count"]:
        out.reason = "a run already succeeded today"
        return out
    _, busy = _call("GET", f"{base}/runs?status=in_progress", token, opener=opener)
    out.checks["in_progress"] = busy["total_count"]
    if busy["total_count"]:
        out.reason = "a run is already in progress"
        return out
    status, _ = _call("POST", f"{base}/dispatches", token, {"ref": ref}, opener=opener)
    out.started, out.reason = status == 204, f"dispatch answered HTTP {status}"
    if not out.started:
        raise RuntimeError(f"GitHub did not start {workflow}: HTTP {status}")
    return out


def run_from_environment() -> Kick:
    """Wiring for Lambda: the token from SSM, the repo from env vars."""
    import boto3

    param = os.environ["JOBRADAR_KICK_TOKEN_PARAM"]
    token = boto3.client("ssm").get_parameter(Name=param, WithDecryption=True)["Parameter"]["Value"]
    return kick(token, os.environ.get("JOBRADAR_GITHUB_REPO", "ajinkyadesai-git/job-radar"))
