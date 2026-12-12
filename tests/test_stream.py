"""The streaming path without Kafka: change detection, delivery rules and exactly-once alerts."""

import contextlib
import json
import sys
from datetime import UTC, datetime

from jobradar.config import BoardSource, Company
from jobradar.stream import alerts
from jobradar.stream.alerts import SeenIds, handle, worth_alerting
from jobradar.stream.events import CLOSED, POSTED, PostingEvent, current_postings, diff, event_id
from jobradar.stream.poller import JsonState, KafkaSink, poll_once

AT = datetime(2026, 12, 8, 14, 30, tzinfo=UTC)
OPENAI = Company(slug="openai", name="OpenAI", source=BoardSource.ASHBY, board_token="openai",
                 tier="A")  # fmt: skip


def ashby(*jobs):
    return {"jobs": [{"id": i, "title": t, "location": loc, "jobUrl": f"https://x/{i}"}
                     for i, t, loc in jobs]}  # fmt: skip


def test_first_check_remembers_without_alerting_then_reports_changes():
    first = current_postings("ashby", ashby(("1", "Data Engineer", "San Francisco, CA")))
    assert diff("openai", "OpenAI", None, first, AT) == []  # no flood on start-up
    second = current_postings("ashby", ashby(("2", "Analytics Engineer", "New York, NY")))
    events = diff("openai", "OpenAI", first, second, AT)
    assert [(e.event, e.posting_key) for e in events] == [
        (POSTED, "ashby:2"), (CLOSED, "ashby:1"),
    ]  # fmt: skip
    assert events[1].title == "Data Engineer"  # a closed job keeps what we knew about it
    assert events[0].event_id == event_id(POSTED, "ashby:2")  # stable id for dedupe
    assert PostingEvent.from_json(events[0].to_json()) == events[0]


class Sink:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    def send(self, events):
        if self.fail:
            raise RuntimeError("broker down")
        self.sent += events
        return len(events)


def test_state_is_saved_only_after_delivery_so_nothing_is_lost(tmp_path):
    state = JsonState(tmp_path / "s.json")
    de, ml = ("1", "Data Engineer", "Remote - US"), ("2", "ML Engineer", "Seattle, WA")
    boards = iter([ashby(de), ashby(de, ml), ashby(de, ml)])
    fetch = lambda c: next(boards)  # noqa: E731
    r = poll_once([OPENAI], state, Sink(), fetch)
    assert r.seeded == ["openai"] and r.events == []
    with contextlib.suppress(RuntimeError):  # the broker is down: the event must not be lost
        poll_once([OPENAI], JsonState(tmp_path / "s.json"), Sink(fail=True), fetch)
    retry = poll_once([OPENAI], JsonState(tmp_path / "s.json"), Sink(), fetch)
    assert [e.posting_key for e in retry.events] == ["ashby:2"]  # sent on the next round


def test_a_failing_board_is_skipped_not_reported_as_all_closed(tmp_path):
    state = JsonState(tmp_path / "s.json")
    state.put("openai", current_postings("ashby", ashby(("1", "Data Engineer", "US"))))

    def fetch(c):
        raise RuntimeError("HTTP 503")

    r = poll_once([OPENAI], state, Sink(), fetch)
    assert r.events == [] and "503" in r.failed["openai"] and state.get("openai")


class Producer:
    def __init__(self):
        self.messages = []

    def produce(self, topic, key, value, on_delivery):
        self.messages.append((topic, key, value))
        on_delivery(None, None)

    def flush(self, timeout):
        return 0


def test_events_are_keyed_by_posting_so_each_posting_stays_in_order():
    p = Producer()
    e = diff("openai", "OpenAI", {}, current_postings("ashby", ashby(("7", "AI Engineer", "US"))),
             AT)[0]  # fmt: skip
    KafkaSink(producer=p).send([e])
    topic, key, value = p.messages[0]
    assert topic == "job-postings" and key == b"ashby:7" and json.loads(value)["event"] == POSTED


def event(title, location="San Francisco, CA", kind=POSTED, key="ashby:1"):
    return PostingEvent(event_id(kind, key), kind, key, "openai", "OpenAI", title, location,
                        "https://x/1", "2026-12-08T14:30:00+00:00")  # fmt: skip


def test_the_alert_filter():
    assert worth_alerting(event("Data Engineer"))
    assert worth_alerting(event("Forward Deployed Engineer", "Remote - US"))
    assert not worth_alerting(event("Staff Data Engineer"))  # not my level
    assert not worth_alerting(event("Account Executive"))  # not my role
    # Dec 9 alerts that were noise, and the one that wasn't:
    assert not worth_alerting(event("Strategic Account Executive, AI Startups - Grower"))
    assert not worth_alerting(event("Sr. Solutions Engineer"))
    assert not worth_alerting(event("Senior Security Data Engineer", "Remote - US"))
    assert not worth_alerting(event("Sr Solutions Architect", "New York, NY"))
    assert not worth_alerting(event("ML Engineer III, Search Relevance"))
    assert worth_alerting(event("Integrations Engineer, GTM Systems", "Seattle, WA"))
    assert not worth_alerting(event("Data Engineer", "London, UK"))  # not US
    assert not worth_alerting(event("Data Engineer", kind=CLOSED))  # only new jobs


def test_the_alert_filter_matches_the_target_list():
    # Dec 9-11 alerts that did not fit: presales, data centers, PhD programs
    assert not worth_alerting(event("Specialist Solutions Architect, Crypto & Stablecoin", "US-NY"))
    assert not worth_alerting(event("Solutions Architect", "Austin"))
    assert not worth_alerting(
        event("Solutions Architect - Digital Native", "Northeast - United States")
    )
    assert not worth_alerting(
        event("Data Center Electrical Engineer", "Remote-Friendly, United States")
    )
    assert not worth_alerting(event("[2027] Data Scientist - PhD Early Career - Economy",
                                    "San Mateo, CA, United States"))  # fmt: skip
    # Data and AI lanes: anywhere in the US
    assert worth_alerting(event("Analytics Engineer", "New York, NY"))
    assert worth_alerting(event("Data Analyst II", "Remote - US"))
    assert worth_alerting(event("Business Intelligence Engineer", "Seattle, WA"))
    assert worth_alerting(event("AI Solutions Engineer", "Camden, NJ"))
    assert not worth_alerting(event("Data Engineer", "Remote - Canada"))
    assert not worth_alerting(event("Software Engineer (L2)", "Remote - Ireland"))
    assert not worth_alerting(event("Applied AI Engineer, Public Sector", "Washington, DC"))
    # Software engineering: target cities only
    assert worth_alerting(event("Software Engineer, Payments", "South San Francisco, CA"))
    assert worth_alerting(event("Full Stack Engineer", "Austin, TX"))
    assert not worth_alerting(event("Software Engineer, Payments", "New York, NY"))
    assert not worth_alerting(event("Senior Software Engineer", "Seattle, WA"))


def test_the_email_puts_target_cities_first():
    from jobradar.stream.cloud import email

    _, body = email([event("Analytics Engineer", "New York, NY"),
                     event("Data Engineer", "Seattle, WA")])  # fmt: skip
    assert body.index("Seattle") < body.index("New York")
    assert "* New: Data Engineer" in body


def test_a_redelivered_event_alerts_only_once(tmp_path):
    sent = []
    seen = SeenIds(tmp_path / "seen.json")
    e = event("Analytics Engineer")
    assert handle(e, seen, sent.append) is True
    assert handle(e, SeenIds(tmp_path / "seen.json"), sent.append) is False  # after a restart
    assert sent == [e]


class Msg:
    def __init__(self, e):
        self._v = e.to_json()

    def value(self):
        return self._v

    def error(self):
        return None


class Consumer:
    """Offsets are committed one message at a time, only after the message is handled."""

    def __init__(self, events):
        self.queue, self.log = [Msg(e) for e in events], []

    def subscribe(self, topics):
        self.log.append(("subscribe", tuple(topics)))

    def poll(self, timeout):
        return self.queue.pop(0) if self.queue else None

    def commit(self, message, asynchronous):
        assert asynchronous is False
        self.log.append(("commit", json.loads(message.value())["posting_key"]))

    def close(self):
        self.log.append(("close",))


def test_the_consumer_commits_after_handling(tmp_path):
    handled = []
    c = Consumer([event("Data Engineer", key="ashby:1"), event("Recruiter", key="ashby:2")])
    n = alerts.run(SeenIds(tmp_path / "seen.json"), notify=lambda e: handled.append(
        (e.posting_key, [x for x in c.log if x[0] == "commit"])), consumer=c,
        max_messages=5)  # fmt: skip
    assert n == 1
    assert handled == [("ashby:1", [])]  # alerted before its offset was committed
    assert c.log == [("subscribe", ("job-postings",)), ("commit", "ashby:1"),
                     ("commit", "ashby:2"), ("close",)]  # fmt: skip


def test_a_job_put_back_on_the_board_is_marked_relisted(capsys):
    """Dec 7: a Databricks role first posted Dec 4 reappeared and was announced as new."""
    before = current_postings("ashby", ashby(("1", "Data Engineer", "Remote - US")))
    board = ashby(("1", "Data Engineer", "Remote - US"), ("2", "Solutions Architect, Data", "US"),
                  ("3", "Analytics Engineer", "Seattle, WA"))  # fmt: skip
    board["jobs"][1]["publishedAt"] = "2026-12-04T19:56:39Z"  # 4 days before AT
    board["jobs"][2]["publishedAt"] = "2026-12-08T14:00:00Z"  # 30 minutes before AT
    old, new = diff("openai", "OpenAI", before, current_postings("ashby", board), AT)
    assert old.relisted and old.first_published == "2026-12-04T19:56:39Z"
    assert not new.relisted
    if sys.platform != "darwin":  # no pop-up in CI
        alerts.notify_mac(old)
        alerts.notify_mac(new)
        out = capsys.readouterr().out
        assert "Re-listed (first posted Dec 4): Solutions Architect, Data" in out
        assert "New job: Analytics Engineer" in out


def test_events_from_before_the_relisted_field_still_read():
    old_style = json.dumps(
        {
            "event_id": "x",
            "event": POSTED,
            "posting_key": "ashby:1",
            "company": "openai",
            "company_name": "OpenAI",
            "title": "t",
            "location": None,
            "url": None,
            "observed_at": "2026-12-08",
        }
    )
    e = PostingEvent.from_json(old_style)
    assert e.relisted is False and e.first_published is None
