"""The producer: check the tier A boards and send each change to Kafka.

    jobradar stream-poll            # every 15 minutes until stopped
    jobradar stream-poll --once     # one check, then exit (cron, tests)

What it remembers between checks (the postings it last saw per company) is a small JSON file,
rewritten only when something changed. A board that fails is skipped this round and its
memory kept, so a hiccup never looks like every job closing.

Kafka producer settings: idempotence on and acks=all, so a retried send can't write the
event twice and an acknowledged event is on every replica. Events are keyed by posting_key,
so all events for one posting land on one partition, in order.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from jobradar.config import Company
from jobradar.ingest.boards import ADAPTERS
from jobradar.ingest.http import PoliteClient
from jobradar.stream.events import TOPIC, PostingEvent, current_postings, diff

log = logging.getLogger(__name__)


class JsonState:
    """posting_key -> {title, location, url}, per company, in one local JSON file."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.data: dict[str, dict] = json.loads(self.path.read_text()) if self.path.exists() else {}

    def get(self, company: str) -> dict | None:
        return self.data.get(company)

    def put(self, company: str, postings: dict) -> None:
        self.data[company] = postings

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, sort_keys=True))
        tmp.replace(self.path)  # atomic: a crash never leaves half a file


class KafkaSink:
    """Sends events to Kafka (Redpanda locally). Needs the `stream` extra: confluent-kafka."""

    def __init__(self, bootstrap: str = "localhost:19092", topic: str = TOPIC, producer=None):
        if producer is None:
            from confluent_kafka import Producer

            producer = Producer({
                "bootstrap.servers": bootstrap,
                "enable.idempotence": True,  # retries can't duplicate
                "acks": "all",
                "linger.ms": 50,
            })  # fmt: skip
        self.producer, self.topic, self.failed = producer, topic, []

    def _delivered(self, err, msg):
        if err is not None:
            self.failed.append(str(err))

    def send(self, events: Iterable[PostingEvent]) -> int:
        n = 0
        for e in events:
            self.producer.produce(self.topic, key=e.posting_key.encode(), value=e.to_json(),
                                  on_delivery=self._delivered)  # fmt: skip
            n += 1
        self.producer.flush(30)
        if self.failed:
            raise RuntimeError(f"{len(self.failed)} event(s) not delivered: {self.failed[0]}")
        return n


class PrintSink:
    """For a dry run without Kafka: print the events."""

    def send(self, events: Iterable[PostingEvent]) -> int:
        n = 0
        for e in events:
            print(e.to_json().decode())
            n += 1
        return n


@dataclass
class PollResult:
    events: list[PostingEvent] = field(default_factory=list)
    seeded: list[str] = field(default_factory=list)  # first check: remembered, not reported
    failed: dict[str, str] = field(default_factory=dict)


def fetch_board(client: PoliteClient, company: Company) -> dict:
    url, params = ADAPTERS[company.source].url(company)
    if company.source == "greenhouse":
        params = {}  # no descriptions: a check only needs ids, titles and links (much smaller)
    res = client.get(url, params)
    if res.status != 200:
        raise RuntimeError(f"HTTP {res.status}")
    return json.loads(res.body)


def poll_once(companies: list[Company], state: JsonState, sink,
              fetch: Callable[[Company], dict]) -> PollResult:  # fmt: skip
    """One round: fetch each board, send the changes, then remember the boards.
    State is saved only after the events are delivered, so a failed send is retried next
    round instead of being lost (at-least-once; readers dedupe on event_id)."""
    out, changed = PollResult(), False
    for c in companies:
        try:
            now = current_postings(c.source, fetch(c))
        except Exception as exc:  # skip this board this round; keep what we knew
            out.failed[c.slug] = str(exc)[:200]
            continue
        before = state.get(c.slug)
        if before is None:
            out.seeded.append(c.slug)
        out.events += diff(c.slug, c.name, before, now)
        if before != now:
            state.put(c.slug, now)
            changed = True
    if out.events:
        sink.send(out.events)
    if changed:
        state.save()
    return out


def run_forever(companies, state, sink, fetch, every_s: int = 900, sleep=time.sleep) -> None:
    while True:
        r = poll_once(companies, state, sink, fetch)
        log.info("%d event(s); seeded %s; failed %s", len(r.events), r.seeded or "-",
                 r.failed or "-")  # fmt: skip
        sleep(every_s)
