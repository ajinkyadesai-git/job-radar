"""Start the daily GitHub workflow from AWS, on time.

GitHub's own cron is best effort: our 14:17 UTC run started 7-8 hours late most days and
not at all on Dec 7. An EventBridge schedule (exact to the minute) now invokes the watchdog
Lambda with {"action": "kick"} at 14:17, 15:17 and 16:17 UTC, and this asks GitHub to start
daily.yml, the same call as `gh workflow run daily`. The later two are retries: each one
does nothing once a run has done the work today. GitHub's cron stays as the fallback.

Decisions read the runs themselves, never GitHub's total_count (Dec 9: total_count said a
run was in progress when none was, and the day's run never started), and a run counts as
"done today" only if it actually did the work: a gated run that skipped finishes in seconds
and must not count (a late GitHub cron from the day before can finish after midnight).

The GitHub token is a fine-grained token limited to this repo with Actions read and write,
kept as a SecureString in SSM at JOBRADAR_KICK_TOKEN_PARAM (only the watchdog role may read
it; the public API cannot). It is never logged.
"""

from __future__ import annotations

import json
import os
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

API = "https://api.github.com"
ACTIVE = ("queued", "in_progress", "waiting", "requested", "pending")
REAL_RUN_SECONDS = 120  # a run that did the work takes minutes; a gated skip takes seconds
BUSY_WINDOW_HOURS = 6  # an "active" run older than this is stuck, not running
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


def _seconds(run: dict) -> float:
    def ts(v):
        return datetime.fromisoformat(v.replace("Z", "+00:00"))

    try:
        started = ts(run.get("run_started_at") or run["created_at"])
        return (ts(run["updated_at"]) - started).total_seconds()
    except (KeyError, TypeError, ValueError):
        return 0.0


def kick(token: str, repo: str, workflow: str = "daily.yml", ref: str = "main",
         now: datetime | None = None, opener=None) -> Kick:  # fmt: skip
    """Start the workflow unless a run already did the work, or is running, today (Pacific)."""
    now = now or datetime.now(UTC)
    since = pacific_midnight_utc(now)
    window = (now - timedelta(hours=BUSY_WINDOW_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    base = f"{API}/repos/{repo}/actions/workflows/{workflow}"
    out = Kick(checks={"since": since})
    oldest = min(since, window)
    _, page = _call("GET", f"{base}/runs?created=%3E%3D{oldest}&per_page=50", token,
                    opener=opener)  # fmt: skip
    runs = page.get("workflow_runs") or []
    done = [r for r in runs if r.get("conclusion") == "success" and r.get("created_at", "") >= since
            and _seconds(r) >= REAL_RUN_SECONDS]  # fmt: skip
    busy = [r for r in runs if r.get("status") in ACTIVE and r.get("created_at", "") >= window]
    out.checks.update(succeeded_today=len(done), in_progress=len(busy))
    if done:
        out.reason = "a run already succeeded today"
        return out
    if busy:
        out.reason = f"a run is already in progress (run {busy[0].get('id')})"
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
