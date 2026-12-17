"""What a job posting's own text says about who it is for: years asked, a senior role, and
work-authorization or clearance requirements.

Shared by the just-posted alerts (stream/alerts.py) and the job-fit agent
(agent/fit_agent.py), so both read a posting the same way. Plain regular expressions:
repeatable, testable and free, which matters because the job-fit agent enforces these as
hard rules in code rather than trusting a model to notice them.
"""

from __future__ import annotations

import re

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

# Work-authorization and clearance requirements, one pattern per neutral flag name.
FLAGS: dict[str, re.Pattern] = {
    "no sponsorship": re.compile(
        r"(?i)\b(?:not|unable to|cannot|can't|won't|will not|do not|does not|no)\b[^.\n]{0,40}"
        r"\bsponsor"
    ),
    "citizenship required": re.compile(
        r"(?i)u\.?s\.? citizen(?:ship)? (?:is )?required|must be a u\.?s\.? citizen"
        r"|u\.?s\.? citizens? only"
    ),
    "green card only": re.compile(r"(?i)green card holders? only"),
    "security clearance": re.compile(r"(?i)security clearance"),
}
# One pattern for "any of the flags", as the alerts used before the flags were split.
NO_SPONSOR = re.compile("|".join(f"(?:{p.pattern[4:]})" for p in FLAGS.values()), re.I)


def years_asked(text: str | None) -> int | None:
    """The smallest 'N+ years' in a posting (postings list the base ask and extras)."""
    found = [int(n) for m in YEARS.finditer(text or "") for n in m.groups() if n]
    found = [n for n in found if 0 < n < 20]
    return min(found) if found else None


def authorization_flags(text: str | None) -> list[str]:
    """Which work-authorization or clearance requirements the posting states, by name."""
    return [name for name, rx in FLAGS.items() if rx.search(text or "")]


def senior_role(text: str | None) -> bool:
    return bool(SENIOR_ROLE.search(text or ""))


def remote_excludes_california(text: str | None, location: str | None) -> bool:
    if "remote" not in (location or "").lower():
        return False
    return any(
        CANT_HIRE.search(s) and CALIFORNIA.search(s) for s in re.split(r"[.!?\n]", text or "")
    )


def posting_says_skip(text: str | None, location: str | None) -> str | None:
    """Why the posting itself rules the job out, or None. No text means no verdict."""
    if not text:
        return None
    if authorization_flags(text):
        return "no sponsorship or clearance"
    years = years_asked(text)
    if years is not None and years > MAX_YEARS:
        return f"asks {years}+ years"
    if senior_role(text):
        return "senior role"
    if remote_excludes_california(text, location):
        return "remote but not hiring in California"
    return None


# The job-search focus (Dec 17): data engineering and analytics roles. The just-posted alerts
# and the daily triage email both use this list, so the two emails agree. Plain phrases, so
# the same list works as a regular expression (alerts) and as SQL LIKE patterns (triage).
FOCUS_TITLE_PHRASES = (
    "data engineer", "analytics engineer", "data analyst", "analytics analyst",
    "product analyst", "business intelligence", "bi engineer", "bi developer", "bi analyst",
    "data platform", "data warehouse", "data infrastructure", "etl developer",
    "analytics developer", "reporting analyst", "data modeler", "dbt developer",
)  # fmt: skip
FOCUS_TITLE = re.compile(
    "(?i)" + "|".join(r"\b" + re.escape(p).replace(r"\ ", r"\s+") for p in FOCUS_TITLE_PHRASES)
)


def focus_on() -> bool:
    """JOBRADAR_FOCUS=wide switches the focus off (the earlier, wider lanes)."""
    import os

    return os.environ.get("JOBRADAR_FOCUS", "data") != "wide"


def in_focus(title: str | None) -> bool:
    """True for data engineering and analytics titles ("Data Engineer II", "BI Developer")."""
    return bool(FOCUS_TITLE.search(title or ""))


def focus_sql(column: str = "title") -> str:
    """The same list as a SQL filter: lower(title) like '%data engineer%' or ..."""
    return "(" + " or ".join(f"lower({column}) like '%{p}%'" for p in FOCUS_TITLE_PHRASES) + ")"
