"""A consumer: alert me about new jobs that fit, within minutes.

    jobradar stream-alerts

It reads `job-postings` in its own consumer group ("alerts"), so it keeps its own position
(offsets) and never affects other readers such as the Spark stream into Delta.

Delivery: offsets are committed only after an event is handled, so a crash means the event
is read again (at-least-once). Event ids already alerted are remembered in a small file, so a
re-read never alerts twice: each alert is sent exactly once.

The filter is a quick first pass on the title and location (the full rules run in the daily
batch), matched to the target lanes: data engineering, analytics and BI, data analyst and
scientist, integration, FDE and AI engineer roles anywhere in the US, plus software engineer
roles in the target cities. Not Senior or Staff+, presales, sales, hardware or research.
For the jobs that pass, the cloud check also reads the posting itself (posting_says_skip):
5+ years, a senior role, no sponsorship or clearance, or remote but not hiring in California.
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

# Dec 11: matched to the target list (Inbox_Log_Dec2026 lanes). Data and AI lanes alert
# anywhere in the US; software engineering only in the target cities (it is the noisiest lane).
DATA_AI = re.compile(
    r"(?i)data engineer|analytics engineer|business intelligence|\bbi (engineer|developer|analyst)"
    r"|data analyst|analytics analyst|product analyst|business (systems )?analyst|data scientist"
    r"|data product|data platform engineer|integrations? (engineer|developer)|forward deployed"
    r"|\bfde\b|\bai engineer|applied ai|\bllm|ai solutions engineer|implementation engineer"
)
SOFTWARE = re.compile(
    r"(?i)software (engineer|developer)|\bsde\b|full[ -]?stack|front[ -]?end|back[ -]?end"
    r"|application (engineer|developer)"
)
NOT_MY_LEVEL = re.compile(
    r"(?i)\bstaff\b|principal|distinguished|director|\bhead\b|\bvp\b|manager|\bintern"
    r"|internship|\blead\b|\bsenior\b|\bsr\b|\biii\b|\biv\b|\bfounding\b|\bphd\b"
)
# Out of lane even when the title says data or AI: sales and presales (Solutions Architect /
# Engineer are presales here), hardware and data centers, research, security ops.
NOT_MY_ROLE = re.compile(
    r"(?i)account (executive|manager)|\bsales\b|business development|\b[sb]dr\b|partner manager"
    r"|solutions? (architect|consultant)|(?<!ai )solutions engineer|sales engineer|data cent(er|re)"
    r"|electrical|mechanical|hardware|firmware|embedded|research (scientist|engineer)|\brecruit"
    r"|site reliability|\bsre\b|\bnetwork engineer|\bios\b|android|game|graphics"
    r"|public sector|federal|government|clearance"
)
US = re.compile(
    r"(?i)united states|\busa?\b|remote.*\bus\b|, (AL|AK|AZ|AR|CA|CO|CT|DE|DC|FL|GA|HI|ID|IL|IN"
    r"|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX"
    r"|UT|VT|VA|WA|WV|WI|WY)\b|san francisco|new york|seattle|palo alto|mountain view|austin"
)
NOT_US = re.compile(
    r"(?i)canada|toronto|vancouver|montreal|london|\buk\b|united kingdom|ireland|dublin|india"
    r"|bangalore|bengaluru|hyderabad|mexico|brazil|germany|berlin|france|paris|netherlands"
    r"|amsterdam|spain|poland|israel|singapore|japan|tokyo|australia|sydney|korea|emea|apac"
)
# Target cities: Bay Area, Seattle area, Dallas area, Austin, Atlanta (and US-remote).
TARGET_CITY = re.compile(
    r"(?i)san francisco|\bsf\b|bay area|south san francisco|oakland|san jose|santa clara|sunnyvale"
    r"|mountain view|palo alto|menlo park|redwood city|san mateo|foster city|fremont|cupertino"
    r"|seattle|bellevue|redmond|kirkland|dallas|plano|irving|frisco|richardson|addison|austin"
    r"|atlanta|alpharetta|remote"
)


def in_target_city(where: str) -> bool:
    return bool(TARGET_CITY.search(where or ""))


# Dec 12: the title alone let through "Software Engineer (L3)" at Twilio (the posting says
# "Senior Software Engineer", 5+ years) and a remote role that "is not eligible to be hired in
# CA". So for the few jobs that pass the title filter, the posting text is read as well.
MAX_YEARS = 4  # about 3.5 to 4 years of experience: 4+ is fine, 5+ is a stretch
YEARS = re.compile(
    r"(?i)\b(\d{1,2})\s*(?:\+|plus|or more)\s*years|\bat least (\d{1,2})\s*years"
    r"|\bminimum (?:of )?(\d{1,2})\s*years|\b(\d{1,2})\s*(?:-|\u2013|to)\s*\d{1,2}\s*years"
)
SENIOR_ROLE = re.compile(
    r"(?i)\b(?:as an?|as our|next|hiring an?|seeking an?|looking for an?)\s+"
    r"(?:senior|sr\.?|staff|principal|lead)\b(?!\s+(?:engineers|leaders|leadership|stakeholders))"
)
CANT_HIRE = re.compile(
    r"(?i)not (?:be )?(?:eligible|able) to (?:be )?hire|can(?:no|')t (?:hire|employ)"
    r"|unable to (?:hire|employ)|not hiring in|not hireable|excluding"
)
CALIFORNIA = re.compile(r"\bCA\b|California|San Francisco|Bay Area|San Jose|Oakland")
NO_SPONSOR = re.compile(
    r"(?i)\b(?:not|unable to|cannot|can't|won't|will not|do not|does not|no)\b[^.\n]{0,40}"
    r"\bsponsor|u\.?s\.? citizen(?:ship)? (?:is )?required|must be a u\.?s\.? citizen"
    r"|security clearance|green card holders? only"
)


def years_asked(text: str) -> int | None:
    """The smallest 'N+ years' in a posting (postings list the base ask and extras)."""
    found = [int(n) for m in YEARS.finditer(text) for n in m.groups() if n]
    found = [n for n in found if 0 < n < 20]
    return min(found) if found else None


def posting_says_skip(text: str | None, location: str | None) -> str | None:
    """Why the posting itself rules the job out, or None. No text means no verdict."""
    if not text:
        return None
    if NO_SPONSOR.search(text):
        return "no sponsorship or clearance"
    years = years_asked(text)
    if years is not None and years > MAX_YEARS:
        return f"asks {years}+ years"
    if SENIOR_ROLE.search(text):
        return "senior role"
    if "remote" in (location or "").lower():
        for sentence in re.split(r"[.!?\n]", text):
            if CANT_HIRE.search(sentence) and CALIFORNIA.search(sentence):
                return "remote but not hiring in California"
    return None


def worth_alerting(e: PostingEvent) -> bool:
    title, where = e.title or "", e.location or ""
    if e.event != POSTED or NOT_MY_LEVEL.search(title) or NOT_MY_ROLE.search(title):
        return False
    if where and (NOT_US.search(where) or not (US.search(where) or in_target_city(where))):
        return False
    if DATA_AI.search(title):
        return True
    return bool(SOFTWARE.search(title)) and (not where or in_target_city(where))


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
