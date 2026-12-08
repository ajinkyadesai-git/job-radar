"""Posting events: what changed on a job board since the last check.

The daily batch tells me about a new job the next morning. The stream finds it within minutes:
a poller checks the "check often" companies (tier A in config/companies.yaml) every 15
minutes, compares each board with what it saw last time, and turns every difference into an
event, `posted` or `closed`, sent to Kafka. Readers (alerts, a Delta table) react on their own.

Events use the same parser as the lakehouse (jobradar.lakehouse.postings), so a posting's
key here is the same `source:posting_id` as in silver and gold.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from jobradar.lakehouse.postings import PARSERS

POSTED, CLOSED = "posted", "closed"
TOPIC = "job-postings"


@dataclass(frozen=True)
class PostingEvent:
    event_id: str  # stable: the same change always gets the same id (readers dedupe on it)
    event: str  # posted | closed
    posting_key: str  # source:posting_id, as in silver and gold
    company: str  # our slug
    company_name: str
    title: str | None
    location: str | None
    url: str | None
    observed_at: str  # when the poller saw the change (UTC, ISO 8601)

    def to_json(self) -> bytes:
        return json.dumps(asdict(self), separators=(",", ":")).encode()

    @classmethod
    def from_json(cls, raw: bytes | str) -> PostingEvent:
        return cls(**json.loads(raw))


def event_id(event: str, posting_key: str) -> str:
    """A posting is posted once and closed once, so (event, key) identifies the change."""
    return hashlib.sha256(f"{event}|{posting_key}".encode()).hexdigest()[:24]


def current_postings(source: str, board: dict) -> dict[str, dict]:
    """posting_key -> {title, location, url} for every job on the board now."""
    rows = PARSERS[source](board)
    return {f"{source}:{r['posting_id']}": {k: r.get(k) for k in ("title", "location", "url")}
            for r in rows}  # fmt: skip


def diff(
    company: str,
    company_name: str,
    before: dict[str, dict] | None,
    now: dict[str, dict],
    observed_at: datetime | None = None,
) -> list[PostingEvent]:
    """Events between the last check (`before`) and this one. `before` None means the first
    check of this company: nothing is reported, so starting the poller doesn't send an alert
    for every job that is already up."""
    if before is None:
        return []
    at = (observed_at or datetime.now(UTC)).isoformat(timespec="seconds")
    events = []
    for kind, keys, side in ((POSTED, now.keys() - before.keys(), now),
                             (CLOSED, before.keys() - now.keys(), before)):  # fmt: skip
        for key in sorted(keys):
            info = side[key]
            events.append(PostingEvent(
                event_id=event_id(kind, key), event=kind, posting_key=key, company=company,
                company_name=company_name, title=info.get("title"),
                location=info.get("location"), url=info.get("url"), observed_at=at,
            ))  # fmt: skip
    return events
