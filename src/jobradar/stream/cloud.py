"""'Just posted' email alerts from AWS, every 15 minutes, with no laptop needed.

The same change detection as the Kafka path (poller.poll_once and events.diff), run by the
watchdog Lambda on an EventBridge schedule instead of on the Mac:

    EventBridge rate(15 minutes) -> watchdog Lambda {"action": "poll"} -> tier A boards
      -> diff against the last state in S3 -> new jobs that fit -> one email (SNS digest topic)

What it remembers is one JSON file in S3 (ops/stream/state.json, posting ids, titles and
links only), written only when something changed and only after the email is sent, so a
failed send is retried on the next round instead of being lost. The first round after
deploy only records what is there: no flood of 'new' jobs. A board that fails is skipped and
its memory kept. One email per round, only when at least one new job fits; quiet otherwise.

Independent of the Kafka stream on the Mac (its own state file), so both can run.
Cost: about 2,900 short runs a month, inside the Lambda, S3 and SNS free tiers.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable

from jobradar.stream.alerts import _day, worth_alerting
from jobradar.stream.events import PostingEvent

STATE_KEY = "ops/stream/state.json"
MAX_IN_EMAIL = 25


class S3State:
    """Same interface as poller.JsonState, kept in S3 (or any Storage) instead of a file."""

    def __init__(self, storage, key: str = STATE_KEY):
        self.storage, self.key = storage, key
        raw = storage.get_bytes(key)
        self.data: dict[str, dict] = json.loads(raw) if raw else {}

    def get(self, company: str) -> dict | None:
        return self.data.get(company)

    def put(self, company: str, postings: dict) -> None:
        self.data[company] = postings

    def save(self) -> None:
        body = json.dumps(self.data, sort_keys=True).encode()
        self.storage.put_bytes(self.key, body, "application/json")


def email(fits: list[PostingEvent]) -> tuple[str, str]:
    """(subject, body) for one round's new jobs that fit."""
    companies = sorted({e.company_name for e in fits})
    subject = f"Job Radar: just posted at {', '.join(companies)} ({len(fits)})"
    lines = ["New jobs that fit, seen in the last 15 minutes:", ""]
    for e in fits[:MAX_IN_EMAIL]:
        label = f"Re-listed (first posted {_day(e.first_published)})" if e.relisted else "New"
        lines += [f"{label}: {e.title} at {e.company_name} ({e.location or 'location not given'})",
                  f"  {e.url}", ""]  # fmt: skip
    if len(fits) > MAX_IN_EMAIL:
        lines.append(f"...and {len(fits) - MAX_IN_EMAIL} more.")
    lines.append(
        "Filter: data, analytics, ML/AI, solutions and integration roles in the US, not Staff+, "
        "managers or interns. The full rules run in tomorrow's daily list."
    )
    return subject[:100], "\n".join(lines)


class EmailSink:
    """poll_once's sink: emails the events that fit, all in one message."""

    def __init__(self, sns, topic_arn: str):
        self.sns, self.topic_arn = sns, topic_arn
        self.emailed: list[PostingEvent] = []

    def send(self, events: Iterable[PostingEvent]) -> int:
        events = list(events)
        fits = [e for e in events if worth_alerting(e)]
        if fits:
            subject, body = email(fits)
            self.sns.publish(TopicArn=self.topic_arn, Subject=subject, Message=body)
            self.emailed = fits
        return len(events)


def run_from_environment(
    storage=None, sns=None, fetch: Callable | None = None, companies: list | None = None
) -> dict:
    """One round, as the watchdog Lambda runs it. Arguments are for tests."""
    from jobradar.stream.poller import fetch_board, poll_once

    if os.environ.get("JOBRADAR_JUST_POSTED", "on").lower() == "off":
        return {"skipped": "switched off (JOBRADAR_JUST_POSTED=off)"}
    if companies is None:
        from jobradar.config import load_companies
        from jobradar.settings import Settings

        settings = Settings()
        all_companies = load_companies(settings.companies_file).enabled()
        companies = [c for c in all_companies if c.tier == "A"]
    if fetch is None:
        from jobradar.ingest.http import PoliteClient

        client = PoliteClient(requests_per_second=2.0, timeout_s=20, user_agent="job-radar")
        fetch = lambda c: fetch_board(client, c)  # noqa: E731
    if storage is None:
        from jobradar.ingest.storage import S3Storage

        storage = S3Storage(
            os.environ["JOBRADAR_S3_BUCKET"], os.environ.get("JOBRADAR_S3_PREFIX", "prod")
        )
    if sns is None:
        import boto3

        sns = boto3.client("sns")
    sink = EmailSink(sns, os.environ.get("JOBRADAR_JUST_POSTED_TOPIC_ARN", ""))
    r = poll_once(companies, S3State(storage), sink, fetch)
    return {
        "companies": len(companies),
        "events": len(r.events),
        "emailed": [f"{e.company_name}: {e.title}" for e in sink.emailed],
        "first_check": r.seeded,
        "failed": r.failed,
    }
