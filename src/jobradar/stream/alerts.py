"""A consumer: alert me about new jobs that fit, within minutes.

    jobradar stream-alerts

It reads `job-postings` in its own consumer group ("alerts"), so it keeps its own position
(offsets) and never affects other readers such as the Spark stream into Delta.

Delivery: offsets are committed only after an event is handled, so a crash means the event
is read again (at-least-once). Event ids already alerted are remembered in a small file, so a
re-read never alerts twice: each alert is sent exactly once.

The filter is a quick first pass on the title and location (the full rules run in the daily
batch): data, analytics, ML/AI, solutions and integration roles in the US, not Senior or
Staff+, sales, managers or interns.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from jobradar.stream.events import POSTED, TOPIC, PostingEvent

ROLE = re.compile(
    r"(?i)\bdata\b|analytic|machine learning|\bml\b|\bai\b|applied ai|\bllm|business intelligence"
    r"|\bbi\b|solutions? (engineer|architect)|forward deployed|\bfde\b|integration|implementation"
)
NOT_MY_LEVEL = re.compile(
    r"(?i)\bstaff\b|principal|director|\bhead\b|\bvp\b|manager|\bintern|internship|\blead\b"
    r"|\bsenior\b|\bsr\b|\biii\b|\biv\b"  # Dec 9: senior roles were most of the alert noise
)
# Sales titles that mention AI or data ("Account Executive, AI Startups") are still sales.
NOT_MY_ROLE = re.compile(
    r"(?i)account (executive|manager)|\bsales\b|business development|\b[sb]dr\b|partner manager"
)
US = re.compile(
    r"(?i)united states|\busa?\b|remote.*\bus\b|, (AL|AK|AZ|AR|CA|CO|CT|DE|DC|FL|GA|HI|ID|IL|IN"
    r"|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX"
    r"|UT|VT|VA|WA|WV|WI|WY)\b|san francisco|new york|seattle|palo alto|mountain view|austin"
)


def worth_alerting(e: PostingEvent) -> bool:
    title, where = e.title or "", e.location or ""
    return (e.event == POSTED and bool(ROLE.search(title)) and not NOT_MY_LEVEL.search(title)
            and not NOT_MY_ROLE.search(title)
            and (not where or bool(US.search(where))))  # fmt: skip


class SeenIds:
    """Event ids already alerted, in a small file (the dedupe that makes alerts exactly-once)."""

    def __init__(self, path: str | Path, keep: int = 5000):
        self.path, self.keep = Path(path), keep
        self.ids: list[str] = json.loads(self.path.read_text()) if self.path.exists() else []
        self._set = set(self.ids)

    def __contains__(self, event_id: str) -> bool:
        return event_id in self._set

    def add(self, event_id: str) -> None:
        self.ids.append(event_id)
        self._set.add(event_id)
        self.ids = self.ids[-self.keep :]
        self._set = set(self.ids)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.ids))


def _day(iso: str | None) -> str:
    """'2026-12-04T14:56:39-05:00' -> 'Dec 4'."""
    try:
        d = datetime.fromisoformat((iso or "").replace("Z", "+00:00"))
    except ValueError:
        return "earlier"
    return f"{d:%b} {d.day}"


def notify_mac(e: PostingEvent) -> None:
    """A macOS notification, plus a line in the terminal (anywhere else: just the line)."""
    label = f"Re-listed (first posted {_day(e.first_published)})" if e.relisted else "New job"
    where = e.location or "location not given"
    print(f"{label}: {e.title} at {e.company_name} ({where}) {e.url}", flush=True)
    if sys.platform == "darwin":
        msg = f"{label}: {e.title} ({e.location or ''})".replace('"', "'")
        subprocess.run(["osascript", "-e", f'display notification "{msg}" with title '
                        f'"Job Radar: {e.company_name}"'], check=False)  # fmt: skip


def handle(e: PostingEvent, seen: SeenIds, notify: Callable[[PostingEvent], None]) -> bool:
    """Alert once if it fits. Returns True if an alert went out."""
    if e.event_id in seen or not worth_alerting(e):
        return False
    notify(e)
    seen.add(e.event_id)
    return True


def run(seen: SeenIds, notify=notify_mac, bootstrap: str = "localhost:19092",
        group: str = "alerts", consumer=None, max_messages: int | None = None) -> int:  # fmt: skip
    if consumer is None:
        from confluent_kafka import Consumer

        consumer = Consumer({
            "bootstrap.servers": bootstrap, "group.id": group,
            "enable.auto.commit": False,  # commit only after handling
            "auto.offset.reset": "earliest",
        })  # fmt: skip
    consumer.subscribe([TOPIC])
    sent = read = 0
    try:
        while max_messages is None or read < max_messages:
            msg = consumer.poll(1.0)
            if msg is None:
                if max_messages is not None:
                    break
                continue
            if msg.error():
                print(f"consumer error: {msg.error()}", file=sys.stderr)
                continue
            read += 1
            sent += handle(PostingEvent.from_json(msg.value()), seen, notify)
            consumer.commit(message=msg, asynchronous=False)
    finally:
        consumer.close()
    return sent
