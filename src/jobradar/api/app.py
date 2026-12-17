"""Job Radar API: the Today list, description search and the assistant over HTTP.

    GET  /health          is the service up (no key, no database call; used by deploy checks)
    GET  /jobs/today      the Today list, best fit first, with optional filters
    GET  /jobs/search     search job descriptions by meaning
    GET  /employers       the tracked companies: open jobs and H-1B record
    GET  /insights        numbers for the web app's charts
    GET  /skills          the tracked skill list and patterns (the browser reads resumes with it)
    POST /match           fresh jobs ranked for a visitor's skill names and years (CR09)
    POST /ask             ask the assistant a question (costs API money; capped per day)

Today, Employers, Insights and resume match are served from the daily snapshot in S3 (see
jobradar.serving): the Databricks warehouse runs once a day, not on every visit, and those tabs
keep working while it is down. Without a snapshot (local runs, first deploy) they query the
warehouse live. Ask always queries live; when the warehouse is down it answers 503 "paused".

Everything except /health needs the header X-API-Key matching JOBRADAR_API_KEY. If that
variable is not set, those endpoints answer 503 rather than run open to the internet.

The owner's own view (the Today list ranked by their fit model) also needs X-Owner-Key
matching JOBRADAR_OWNER_KEY: the web app is public, the owner's job search is not. Without
it, /ask runs in public mode and cannot read the Today list or fit scores.
On Lambda the secrets come from SSM Parameter Store (see load_secrets_from_ssm).

The server never sees the resume: resume_fit is a laptop-only tool, so /ask offers the
assistant run_sql, salary_check and (when an index is present) search_job_text.
"""

from __future__ import annotations

import hmac
import logging
import os
import time
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field

from jobradar.agent.sql_guard import check
from jobradar.queries import (
    EMPLOYERS_SQL,
    INSIGHTS,
    MAX_MATCH_SKILLS,
    ROLE_FAMILIES,
    match_sql,
    today_sql,
)


def load_secrets_from_ssm(prefix: str | None = None) -> list[str]:
    """On Lambda, read secrets from SSM Parameter Store into the environment.

    JOBRADAR_SSM_PREFIX (e.g. /job-radar/prod/) is set on the function; each parameter's last
    path part becomes an environment variable (…/DATABRICKS_TOKEN -> DATABRICKS_TOKEN).
    Values already in the environment win. Returns the names loaded, never the values.
    """
    prefix = prefix or os.environ.get("JOBRADAR_SSM_PREFIX")
    if not prefix:
        return []
    import boto3

    ssm = boto3.client("ssm")
    loaded = []
    for page in ssm.get_paginator("get_parameters_by_path").paginate(
        Path=prefix, WithDecryption=True, Recursive=False
    ):
        for param in page["Parameters"]:
            name = param["Name"].rsplit("/", 1)[-1]
            if name not in os.environ:
                os.environ[name] = param["Value"]
                loaded.append(name)
    return loaded


load_secrets_from_ssm()


def _version() -> str:
    try:
        from importlib.metadata import version

        return version("job-radar")
    except Exception:
        return "dev"


@dataclass
class Services:
    """What the endpoints need. Built lazily from .env; tests pass fakes instead."""

    env: str = field(default_factory=lambda: os.environ.get("JOBRADAR_API_ENV", "prod"))
    _runner: object | None = None
    _searcher: object | None = None
    _client: object | None = None
    _schema: str | None = None
    searcher_checked: bool = False
    _quota: object | None = None
    quota_checked: bool = False
    _usage: object | None = None
    usage_checked: bool = False
    insights_cache: tuple[float, dict] | None = None
    _store: object | None = None
    store_checked: bool = False

    def runner(self):
        if self._runner is None:
            from jobradar.agent.tools import DatabricksRunner

            self._runner = DatabricksRunner(env=self.env)
        return self._runner

    def searcher(self):
        if self._searcher is None and not self.searcher_checked:
            self.searcher_checked = True
            from pathlib import Path

            if Path(os.environ.get("JOBRADAR_RAG_DIR", "data/rag"), "index.faiss").exists():
                from jobradar.rag.index import FastEmbedder, SearchIndex

                self._searcher = SearchIndex(FastEmbedder())
        return self._searcher

    def client(self):
        if self._client is None:
            import anthropic

            self._client = anthropic.Anthropic()
        return self._client

    def schema(self) -> str:
        if self._schema is None:
            self._schema = self.runner().describe()
        return self._schema

    def quota(self):
        if self._quota is None and not self.quota_checked:
            self.quota_checked = True
            from jobradar.api.quota import quota_from_environment

            self._quota = quota_from_environment()
        return self._quota

    def usage(self):
        if self._usage is None and not self.usage_checked:
            self.usage_checked = True
            from jobradar.api.usage import usage_from_environment

            self._usage = usage_from_environment()
        return self._usage

    def snapshot(self) -> dict | None:
        """Today's serving snapshot from S3, or None (then endpoints query the warehouse)."""
        if self._store is None and not self.store_checked:
            self.store_checked = True
            from jobradar.serving import store_from_environment

            self._store = store_from_environment()
        return self._store.get() if self._store is not None else None

    def count(self, event: str, referrer: str | None = None) -> None:
        """Count a visitor event. Never fails the request it belongs to."""
        try:
            usage = self.usage()
            if usage is not None:
                usage.add(event, referrer)
        except Exception:  # counting is best effort
            logging.getLogger(__name__).warning("usage count failed for %s", event)

    def rows(self, sql: str) -> list[dict]:
        try:
            columns, rows = self.runner().run(check(sql, env=self.env).sql)
        except HTTPException:
            raise
        except Exception as e:
            raise warehouse_down(e) from e
        return [dict(zip(columns, r, strict=False)) for r in rows]


def warehouse_down(e: Exception) -> HTTPException:
    """A clear 503 instead of a bare 500 when Databricks can't be reached or won't start."""
    logging.getLogger(__name__).warning("warehouse query failed: %s", str(e)[:300])
    return HTTPException(
        503, "The data warehouse is unavailable right now (Databricks). Try again later."
    )


@lru_cache(maxsize=1)
def get_services() -> Services:
    return Services()


def require_key(x_api_key: Annotated[str | None, Header()] = None) -> None:
    expected = os.environ.get("JOBRADAR_API_KEY", "")
    if not expected:
        raise HTTPException(503, "JOBRADAR_API_KEY is not set on the server; endpoint disabled")
    if not x_api_key or not hmac.compare_digest(x_api_key, expected):
        raise HTTPException(401, "missing or wrong X-API-Key")


def is_owner(x_owner_key: str | None) -> bool:
    expected = os.environ.get("JOBRADAR_OWNER_KEY", "")
    return bool(expected and x_owner_key and hmac.compare_digest(x_owner_key, expected))


def require_owner(x_owner_key: Annotated[str | None, Header()] = None) -> None:
    if not os.environ.get("JOBRADAR_OWNER_KEY"):
        raise HTTPException(503, "the owner view is not set up (JOBRADAR_OWNER_KEY)")
    if not is_owner(x_owner_key):
        time.sleep(1)  # slows down guessing
        raise HTTPException(401, "owner passphrase missing or wrong")


Svc = Annotated[Services, Depends(get_services)]
Key = Depends(require_key)
Owner = Depends(require_owner)

app = FastAPI(
    title="Job Radar API",
    version=_version(),
    description="Read-only API over Job Radar's gold tables and assistant.",
)


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "version": _version()}


@app.get("/me", dependencies=[Key, Owner])
def me() -> dict:
    """Checks the owner passphrase (the web app's unlock box)."""
    return {"owner": True}


@app.get("/jobs/today", dependencies=[Key, Owner])
def jobs_today(
    svc: Svc,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    reach: Literal["Within reach", "Stretch", "Not stated"] | None = None,
    role_family: Literal[ROLE_FAMILIES] | None = None,  # type: ignore[valid-type]
) -> dict:
    """The Today list: new roles at sponsors, at your level, best fit first."""
    snap = svc.snapshot()
    if snap is not None:
        from jobradar.serving import today_rows

        jobs = today_rows(snap, limit, reach, role_family)
        return {"count": len(jobs), "jobs": jobs, "as_of": snap.get("as_of"),
                "built_at": snap.get("built_at")}  # fmt: skip
    jobs = svc.rows(today_sql(limit, reach, role_family))
    return {"count": len(jobs), "jobs": jobs, "as_of": None}


@app.get("/jobs/search", dependencies=[Key, Owner])
def jobs_search(
    svc: Svc,
    q: Annotated[str, Query(min_length=2, max_length=200)],
    k: Annotated[int, Query(ge=1, le=10)] = 6,
    my_level_only: bool = True,
) -> dict:
    """Search job descriptions by meaning; one best passage per posting."""
    searcher = svc.searcher()
    if searcher is None:
        raise HTTPException(503, "search index not available on this server")
    hits = searcher.search(q, k=k, my_level_only=my_level_only)
    return {
        "query": q,
        "results": [
            {
                "posting_key": h.posting_key,
                "company": h.company,
                "title": h.title,
                "url": h.url,
                "location": h.location,
                "years_required": h.years_required,
                "fit_score": h.fit_score,
                "match": round(float(h.score), 4),
                "passage": h.passage,
            }
            for h in hits
        ],
    }


@app.get("/employers", dependencies=[Key])
def employers(svc: Svc) -> dict:
    """Every tracked company: open US jobs and its H-1B filing record."""
    snap = svc.snapshot()
    if snap is not None:
        rows = snap.get("employers", [])
        return {"count": len(rows), "employers": rows, "as_of": snap.get("as_of"),
                "built_at": snap.get("built_at")}  # fmt: skip
    rows = svc.rows(EMPLOYERS_SQL)
    return {"count": len(rows), "employers": rows, "as_of": None}


INSIGHTS_TTL_S = 3600  # the data changes once a day


@app.get("/insights", dependencies=[Key])
def insights(svc: Svc) -> dict:
    """Numbers for the web app's charts: from the snapshot, or live and cached for an hour."""
    snap = svc.snapshot()
    if snap is not None:
        return {**snap.get("insights", {}), "as_of": snap.get("as_of"),
                "built_at": snap.get("built_at")}  # fmt: skip
    if svc.insights_cache and time.time() - svc.insights_cache[0] < INSIGHTS_TTL_S:
        return svc.insights_cache[1]
    data = {name: svc.rows(sql) for name, sql in INSIGHTS.items()} | {"as_of": None}
    svc.insights_cache = (time.time(), data)
    return data


@app.get("/skills", dependencies=[Key])
def skills() -> dict:
    """The fixed skill list. The web app finds these in a resume inside the visitor's browser,
    so the resume itself is never sent; only the matched names are."""
    from jobradar.agent.skills import IMPLIES, SKILLS

    return {
        "skills": [{"name": n, "pattern": p} for n, p in SKILLS.items()],
        "implies": {k: list(v) for k, v in IMPLIES.items()},
    }


class MatchIn(BaseModel):
    skills: list[str] = Field(min_length=1, max_length=MAX_MATCH_SKILLS)
    years: int = Field(ge=0, le=30)
    role_family: Literal[tuple(f for f in ROLE_FAMILIES if f != "Other")] | None = None  # type: ignore[valid-type]
    limit: int = Field(default=25, ge=1, le=50)


def _reach(years_required, years: int) -> str:
    if years_required is None:
        return "Not stated"
    if float(years_required) <= years:
        return "Within reach"
    return "Stretch"


@app.post("/match", dependencies=[Key])
def match(body: MatchIn, svc: Svc, x_owner_key: Annotated[str | None, Header()] = None) -> dict:
    """Fresh tech jobs (last 14 days) at H-1B sponsors, ranked by how many of each job's
    skills the visitor has. Nothing about the visitor is stored or logged."""
    snap = svc.snapshot()
    try:
        if snap is not None:
            from jobradar.serving import match_rows

            found = match_rows(snap, body.skills, body.years, body.role_family, body.limit)
        else:
            sql = match_sql(body.skills, body.years, body.role_family, body.limit)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    if snap is None:
        found = svc.rows(sql)
    have = set(body.skills)
    jobs = []
    for row in found:
        asked = [s for s in (row.pop("skills") or "").strip("|").split("|") if s]
        row.pop("matched", None)
        row.pop("n_skills", None)
        row.pop("copy", None)
        matched = [s for s in asked if s in have]
        row.update(
            match_pct=round(100 * len(matched) / len(asked)) if asked else 0,
            matched=matched,
            missing=[s for s in asked if s not in have],
            reach=_reach(row.get("years_required"), body.years),
        )
        jobs.append(row)
    if not is_owner(x_owner_key):
        svc.count("match")
    as_of = snap.get("as_of") if snap is not None else None
    built_at = snap.get("built_at") if snap is not None else None
    return {"count": len(jobs), "fresh_days": 14, "jobs": jobs, "as_of": as_of,
            "built_at": built_at}  # fmt: skip


if os.environ.get("JOBRADAR_WATCHDOG") == "1":
    # Only on the watchdog function, which has no public URL: the Lambda Web Adapter passes
    # the daily EventBridge event here as POST /events. The public API never has this route.
    # Three schedules call it: the nightly check; at 14:17 UTC {"action": "kick"}, which
    # starts the daily GitHub workflow on time (GitHub's own cron runs hours late or not at all);
    # and every 15 minutes {"action": "poll"}, the "just posted" email (jobradar.stream.cloud).
    @app.post("/events", include_in_schema=False)
    async def watchdog_event(request: Request) -> dict:
        from dataclasses import asdict

        try:
            event = await request.json()
        except Exception:
            event = {}
        import traceback

        from starlette.concurrency import run_in_threadpool

        try:
            if isinstance(event, dict) and event.get("action") == "kick":
                from jobradar.ops.kick import run_from_environment as kick

                result = await run_in_threadpool(kick)
                # One searchable line per decision (started or skipped, and why); no secrets.
                print(f"kick: started={result.started} reason={result.reason}", flush=True)
                return asdict(result)
            if isinstance(event, dict) and event.get("action") == "poll":
                from jobradar.stream.cloud import run_from_environment as poll

                summary = await run_in_threadpool(poll)
                print(f"poll: {summary}", flush=True)  # one line per round
                return summary
            from jobradar.ops.watchdog import run_from_environment

            return asdict(await run_in_threadpool(run_from_environment))
        except Exception:
            # Print the full error to CloudWatch (it was missing on Dec 7), then fail the
            # invocation so the Lambda errors alarm still emails.
            traceback.print_exc()
            raise


class AskIn(BaseModel):
    question: str = Field(min_length=3, max_length=4000)
    # Skill names the visitor's browser found in their resume (the resume never leaves it).
    resume_skills: list[str] | None = Field(default=None, max_length=60)
    years: int | None = Field(default=None, ge=0, le=40)


ASK_MAX_COST_USD = float(os.environ.get("JOBRADAR_ASK_MAX_COST", "0.05"))


@app.post("/ask", dependencies=[Key])
def ask_endpoint(
    body: AskIn, svc: Svc, x_owner_key: Annotated[str | None, Header()] = None
) -> dict:
    """Ask the assistant. A router sends the question to the SQL agent (market and data
    questions) or the job-fit agent (one posting against the visitor's skills), or asks a
    short question back. Read-only tools; no resume on the server. Visitors get public mode
    (no Today list, no fit scores, work-authorization flags shown as facts, not blockers);
    the owner, with the passphrase, gets everything."""
    from jobradar.agent import fit_agent, router
    from jobradar.agent.assistant import DEFAULT_MODEL, ask
    from jobradar.evals.runner import cost_usd

    if not os.environ.get("ANTHROPIC_API_KEY") and svc._client is None:
        raise HTTPException(503, "ANTHROPIC_API_KEY is not set on the server")
    owner = is_owner(x_owner_key)
    ruled = router.by_rule(body.question)
    if len(body.question) > 500 and ruled is None:
        raise HTTPException(422, "Questions are limited to 500 characters; paste a whole posting")
    runner = schema_text = None
    if not (ruled and ruled.pasted_text):  # only a pasted posting can be answered without it
        try:  # check the warehouse before spending a question or a model call
            runner, schema_text = svc.runner(), svc.schema()
        except Exception as e:
            raise HTTPException(
                503,
                "Ask is paused: the data warehouse (Databricks) is unavailable right now. "
                "The other tabs still work. Try again later.",
            ) from e
    model = os.environ.get("JOBRADAR_AGENT_MODEL") or DEFAULT_MODEL
    router_model = os.environ.get("JOBRADAR_ROUTER_MODEL") or "claude-haiku-5-5"
    remaining = None
    quota = svc.quota()
    if quota is not None:
        allowed, remaining = quota.take()
        if not allowed:
            raise HTTPException(429, "The daily question limit is reached; try again tomorrow.")
    if not owner:
        svc.count("ask")
    started = time.time()
    r = router.route(body.question, svc.client(), router_model)
    spend = cost_usd(router_model, r.input_tokens, r.output_tokens)
    out = {
        "agent": "router", "route": r.route, "route_by": r.by, "fit": None,
        "model": router_model, "tools": [], "queries": [], "stopped_early": False,
    }  # fmt: skip
    tokens_in, tokens_out = r.input_tokens, r.output_tokens

    if r.route == "clarify":
        out["answer"] = r.clarify_question
    elif r.route == "fit":
        try:
            profile = (
                fit_agent.Profile.from_names(body.resume_skills, years=body.years or 3)
                if body.resume_skills
                else None
            )
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        f = fit_agent.run(
            body.question, svc.client(), runner, profile, env=svc.env, model=model,
            posting_key=r.posting_key, pasted_text=r.pasted_text, company=r.company,
            title=r.title, owner=owner,
        )  # fmt: skip
        spend += cost_usd(model, f.input_tokens, f.output_tokens)
        tokens_in += f.input_tokens
        tokens_out += f.output_tokens
        out.update(agent="fit", answer=f.answer, fit=f.fit, model=model,
                   queries=[{"detail": q["sql"], "ok": q["ok"]} for q in f.queries])  # fmt: skip
    else:
        a = ask(
            body.question, svc.client(), runner, env=svc.env, model=model,
            schema_text=schema_text, searcher=svc.searcher(), resume_text=None,
            public=not owner,
        )  # fmt: skip
        spend += cost_usd(model, a.input_tokens, a.output_tokens)
        tokens_in += a.input_tokens
        tokens_out += a.output_tokens
        out.update(
            agent="sql", answer=a.answer, model=a.model,
            tools=[s.tool for s in a.steps if s.kind == "tool"],
            queries=[{"detail": q["detail"], "ok": q["ok"]} for q in a.queries],
            stopped_early=a.stopped_early,
        )  # fmt: skip
    seconds = round(time.time() - started, 1)
    log = logging.getLogger(__name__)
    log.info("ask: agent=%s route_by=%s tokens_in=%d tokens_out=%d cost_usd=%.5f seconds=%.1f",
             out["agent"], r.by, tokens_in, tokens_out, spend, seconds)  # fmt: skip
    if spend > ASK_MAX_COST_USD:
        log.warning("ask: cost %.4f over the %.2f cap", spend, ASK_MAX_COST_USD)
    out.update(
        input_tokens=tokens_in, output_tokens=tokens_out, cost_usd=round(spend, 5),
        seconds=seconds, questions_left_today=remaining,
    )  # fmt: skip
    return out


# --- Usage counts and feedback (CR19): counts per day, no personal data ---------------------


class TrackIn(BaseModel):
    event: Literal["visit", "tab:today", "tab:employers", "tab:insights", "tab:ask"]
    referrer: str | None = Field(default=None, max_length=300)


@app.post("/track", dependencies=[Key])
def track(body: TrackIn, svc: Svc, x_owner_key: Annotated[str | None, Header()] = None) -> dict:
    """Count a visit or a tab opened. Only the event and, for a visit, the referring site's
    host name are kept; the owner's own use is not counted."""
    if not is_owner(x_owner_key):
        svc.count(body.event, body.referrer if body.event == "visit" else None)
    return {"ok": True}


class FeedbackIn(BaseModel):
    message: str = Field(min_length=3, max_length=1000)
    page: Literal["today", "employers", "insights", "ask"] | None = None


@app.post("/feedback", dependencies=[Key])
def feedback(body: FeedbackIn, svc: Svc) -> dict:
    """Save a feedback message for the owner. Nothing else about the sender is kept."""
    usage = svc.usage()
    if usage is None:
        raise HTTPException(503, "Feedback is not set up on this server")
    if not usage.add_feedback(body.message.strip(), body.page):
        raise HTTPException(429, "Thanks! The feedback box is full for today; try tomorrow.")
    return {"ok": True}


@app.get("/usage", dependencies=[Key, Owner])
def usage_report(svc: Svc, days: Annotated[int, Query(ge=1, le=60)] = 14) -> dict:
    """The owner's view: daily counts, where visits came from, and recent feedback."""
    usage = svc.usage()
    if usage is None:
        raise HTTPException(503, "Usage counts are not set up on this server")
    return {"days": usage.recent_days(days), "feedback": usage.recent_feedback()}
