"""Why Databricks refused to run, recorded so the alert email can say what to do.

Databricks Free Edition shuts us out in two ways that look alike from the SQL warehouse
("Cannot create the resource, please try again later") but need opposite responses:

    daily_limit  FEATURE_DISABLED: "Triggering new runs ... is currently disabled temporarily".
                 The account used its daily free compute. Nothing to do: it resets the next
                 day, and the daily workflow's retry run (or tomorrow's run) catches up.
    paused       DENY_NEW_AND_EXISTING_RESOURCES, denyReason INACTIVE. The workspace was
                 paused for inactivity (our scheduled runs don't count). Sign in to wake it.

Only the Jobs API names the cause, so `jobradar databricks-run` classifies its error and
writes it to <prefix>/ops/databricks_status/run_date=<UTC day>/status.json; the watchdog
reads it (Dec 6: the email blamed inactivity for a daily-limit lockout).
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime

DAILY_LIMIT = "daily_limit"
PAUSED = "paused"


def classify(error: str) -> str | None:
    """daily_limit, paused, or None when the error doesn't say."""
    if "FEATURE_DISABLED" in error or "disabled temporarily" in error:
        return DAILY_LIMIT
    if "INACTIVE" in error or "DENY_NEW_AND_EXISTING" in error:
        return PAUSED
    return None


def advice(reason: str | None, host: str | None = None) -> str:
    """What to do, in one or two sentences, for an alert email or a run page."""
    wake = f"sign in at https://{host}" if host else "sign in to the Databricks workspace"
    if reason == DAILY_LIMIT:
        return (
            "Databricks Free Edition hit its daily usage limit. Nothing to do: it resets the "
            "next day, the daily workflow's retry run (or tomorrow's run) catches up, and the "
            "raw data is safe in S3. Signing in does not help."
        )
    if reason == PAUSED:
        return (
            f"Databricks paused the workspace for inactivity: {wake} to wake it, then run: "
            "gh workflow run daily"
        )
    return (
        "Databricks refused to start compute. Either the daily usage limit was hit (resets the "
        f"next day; nothing to do) or the workspace was paused for inactivity ({wake} to wake "
        "it, then run: gh workflow run daily). The daily run's page names which."
    )


def status_key(prefix: str, day: date) -> str:
    base = f"{prefix}/ops/databricks_status" if prefix else "ops/databricks_status"
    return f"{base}/run_date={day.isoformat()}/status.json"


def record(s3, bucket: str, prefix: str, reason: str, detail: str, now: datetime | None = None):
    """Write today's (UTC) lockout reason; the latest attempt of the day wins."""
    now = now or datetime.now(UTC)
    body = {"reason": reason, "detail": detail[:300], "at": now.isoformat(timespec="seconds")}
    key = status_key(prefix, now.date())
    s3.put_object(Bucket=bucket, Key=key, Body=json.dumps(body).encode(),
                  ContentType="application/json", ServerSideEncryption="AES256")  # fmt: skip
    return key


def latest(s3, bucket: str, prefix: str, day: date) -> dict | None:
    """The recorded lockout for `day`, or None (no lockout, or nothing could be read)."""
    try:
        obj = s3.get_object(Bucket=bucket, Key=status_key(prefix, day))
        return json.loads(obj["Body"].read())
    except Exception:
        return None
