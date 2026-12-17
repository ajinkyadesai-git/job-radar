"""The API: health, key checks, safe query building, search and ask with fakes."""

from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

from jobradar.api.app import Services, app, get_services

KEY = {"X-API-Key": "test-key"}
OWNER = {**KEY, "X-Owner-Key": "owner-pass"}


class Runner:
    def __init__(self):
        self.ran = []

    def run(self, sql):
        self.ran.append(sql)
        return ["company_name", "title", "fit_score"], [("Ramp", "Technical Consultant", 0.86)]

    def describe(self):
        return "(schema)"


class Searcher:
    def search(self, query, k=6, my_level_only=True):
        self.last = (query, k, my_level_only)
        return [NS(posting_key="ashby:1", company="Ramp", title="Technical Consultant",
                   url="https://x/1", location="NYC", years_required=2.0, fit_score=0.86,
                   score=0.71234567, passage="NetSuite and Python integrations")]  # fmt: skip


def _resp(content, stop):
    return NS(content=content, stop_reason=stop, usage=NS(input_tokens=10, output_tokens=5))


class Client:
    """Scripted model. Router calls get `route` (default data) and are kept apart in
    `routed`, so `sent` holds only the answering agent's calls."""

    def __init__(self, route=None):
        self.messages = self
        self.sent, self.routed = [], []
        self.route = route or {"route": "data"}
        sql = {"sql": "select count(*) from fct_postings"}
        self.responses = [
            _resp([NS(type="tool_use", id="t1", name="run_sql", input=sql)], "tool_use"),
            _resp([NS(type="text", text="About 15,000 open jobs.")], "end_turn"),
        ]

    def create(self, **kw):
        forced = (kw.get("tool_choice") or {}).get("name")
        if forced == "route":
            self.routed.append(kw)
            return _resp([NS(type="tool_use", id="r", name="route", input=self.route)], "tool_use")
        self.sent.append(kw)
        if forced == "submit_verdict":
            verdict = {"verdict": "Apply", "reason": "Core skills match.", "keywords_to_add": []}
            return _resp([NS(type="tool_use", id="v", name="submit_verdict", input=verdict)],
                         "tool_use")  # fmt: skip
        return self.responses.pop(0)


@pytest.fixture
def svc(monkeypatch):
    monkeypatch.setenv("JOBRADAR_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.delenv("JOBRADAR_S3_BUCKET", raising=False)  # no daily cap unless a test sets one
    monkeypatch.setenv("JOBRADAR_OWNER_KEY", "owner-pass")
    s = Services(env="prod", _runner=Runner(), _searcher=Searcher(), _client=Client())
    app.dependency_overrides[get_services] = lambda: s
    yield s
    app.dependency_overrides.clear()


@pytest.fixture
def api(svc):
    return TestClient(app)


def test_health_needs_no_key_and_touches_nothing(api, svc):
    r = api.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert svc._runner.ran == []


def test_key_is_required_and_checked(api):
    assert api.get("/jobs/today").status_code == 401
    assert api.get("/jobs/today", headers={"X-API-Key": "wrong"}).status_code == 401
    assert api.get("/jobs/today", headers=OWNER).status_code == 200


def test_endpoints_are_disabled_when_no_key_is_configured(api, monkeypatch):
    monkeypatch.delenv("JOBRADAR_API_KEY")
    r = api.get("/jobs/today", headers=OWNER)
    assert r.status_code == 503 and "JOBRADAR_API_KEY" in r.json()["detail"]


def test_today_builds_a_guarded_query_from_allowed_values_only(api, svc):
    r = api.get("/jobs/today?limit=5&reach=Stretch&role_family=Software", headers=OWNER)
    assert r.status_code == 200
    assert r.json() == {"count": 1, "as_of": None, "jobs": [
        {"company_name": "Ramp", "title": "Technical Consultant", "fit_score": 0.86}]}  # fmt: skip
    sql = svc._runner.ran[-1]
    assert "workspace.jobradar_gold.mart_new_postings" in sql  # went through the SQL guard
    assert "reach = 'Stretch'" in sql and "role_family = 'Software'" in sql
    assert "LIMIT 5" in sql.upper()


@pytest.mark.parametrize(
    "query",
    [
        "limit=0", "limit=101", "reach=Senior", "role_family=Sales",
        "role_family=Software' or '1'='1",
    ],
)  # fmt: skip
def test_today_rejects_values_outside_the_allowed_lists(api, svc, query):
    assert api.get(f"/jobs/today?{query}", headers=OWNER).status_code == 422
    assert svc._runner.ran == []


def test_search_returns_passages_and_validates_input(api, svc):
    r = api.get("/jobs/search?q=NetSuite%20Python&k=3&my_level_only=false", headers=OWNER)
    body = r.json()
    assert r.status_code == 200 and body["results"][0]["match"] == 0.7123
    assert svc._searcher.last == ("NetSuite Python", 3, False)
    assert api.get("/jobs/search?q=x", headers=OWNER).status_code == 422
    assert api.get("/jobs/search?q=dbt&k=50", headers=OWNER).status_code == 422


def test_search_without_an_index_is_a_clear_503(api, svc):
    svc._searcher, svc.searcher_checked = None, True
    r = api.get("/jobs/search?q=dbt", headers=OWNER)
    assert r.status_code == 503 and "index" in r.json()["detail"]


def test_ask_runs_the_assistant_without_the_resume_tool(api, svc):
    r = api.post("/ask", json={"question": "How many jobs are open?"}, headers=KEY)
    body = r.json()
    assert r.status_code == 200 and body["answer"] == "About 15,000 open jobs."
    assert body["tools"] == ["run_sql"] and body["queries"][0]["ok"] is True
    offered = [t["name"] for t in svc._client.sent[0]["tools"]]
    assert "resume_fit" not in offered and "run_sql" in offered


def test_ask_validates_the_question(api):
    assert api.post("/ask", json={"question": "hi"}, headers=KEY).status_code == 422
    assert api.post("/ask", json={"question": "x" * 4001}, headers=KEY).status_code == 422
    assert api.post("/ask", json={}, headers=KEY).status_code == 422


def test_secrets_load_from_ssm_without_overriding_the_environment(monkeypatch):
    import boto3
    from moto import mock_aws

    from jobradar.api.app import load_secrets_from_ssm

    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    monkeypatch.setenv("DATABRICKS_HTTP_PATH", "set-locally")
    monkeypatch.delenv("JOBRADAR_TEST_TOKEN", raising=False)
    with mock_aws():
        ssm = boto3.client("ssm")
        for name, value in [("JOBRADAR_TEST_TOKEN", "from-ssm"), ("DATABRICKS_HTTP_PATH", "x")]:
            ssm.put_parameter(Name=f"/job-radar/prod/{name}", Value=value, Type="SecureString")
        ssm.put_parameter(Name="/job-radar/dev/OTHER", Value="no", Type="SecureString")
        loaded = load_secrets_from_ssm("/job-radar/prod/")
    assert loaded == ["JOBRADAR_TEST_TOKEN"]
    import os

    assert os.environ["JOBRADAR_TEST_TOKEN"] == "from-ssm"
    assert os.environ["DATABRICKS_HTTP_PATH"] == "set-locally"  # environment wins
    assert "OTHER" not in os.environ
    monkeypatch.delenv("JOBRADAR_TEST_TOKEN")


def test_no_prefix_means_no_ssm_call(monkeypatch):
    from jobradar.api.app import load_secrets_from_ssm

    monkeypatch.delenv("JOBRADAR_SSM_PREFIX", raising=False)
    assert load_secrets_from_ssm() == []


def test_employers_and_insights_use_fixed_guarded_queries(api, svc):
    r = api.get("/employers", headers=KEY)
    assert r.status_code == 200 and r.json()["count"] == 1
    assert "workspace.jobradar_gold.dim_employer" in svc._runner.ran[-1]
    body = api.get("/insights", headers=KEY).json()
    assert set(body) == {"jobs_by_family", "new_per_day", "pay_by_family", "top_sponsors", "as_of"}
    assert all("workspace.jobradar_gold." in sql for sql in svc._runner.ran[1:])
    before = len(svc._runner.ran)
    api.get("/insights", headers=KEY)  # served from the hour-long cache
    assert len(svc._runner.ran) == before
    assert api.get("/insights").status_code == 401


def test_ask_stops_at_the_daily_cap(api, svc, monkeypatch):
    import boto3
    from moto import mock_aws

    from jobradar.api.quota import DailyQuota

    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    with mock_aws():
        s3 = boto3.client("s3")
        s3.create_bucket(
            Bucket="jr-test", CreateBucketConfiguration={"LocationConstraint": "us-west-2"}
        )
        svc._quota, svc.quota_checked = DailyQuota(s3, "jr-test", cap=1), True
        first = api.post("/ask", json={"question": "How many open jobs?"}, headers=KEY)
        assert first.status_code == 200 and first.json()["questions_left_today"] == 0
        second = api.post("/ask", json={"question": "And now?"}, headers=KEY)
        assert second.status_code == 429 and "limit" in second.json()["detail"]
        assert len(svc._client.sent) == 2  # the refused question never reached Claude


class MatchRunner(Runner):
    def run(self, sql):
        self.ran.append(sql)
        cols = ["posting_key", "company_name", "title", "years_required", "skills", "n_skills",
                "matched"]  # fmt: skip
        return cols, [("ashby:1", "Ramp", "Data Engineer", 4.0, "|Kafka|Python|SQL|", 3, 2)]


def test_skills_vocabulary_is_served_for_the_browser(api):
    body = api.get("/skills", headers=KEY).json()
    names = {s["name"] for s in body["skills"]}
    assert "SQL" in names and "Data warehousing" in body["implies"]["Snowflake"]


def test_match_ranks_fresh_jobs_for_a_visitors_skills(api, svc):
    svc._runner = MatchRunner()
    r = api.post("/match", json={"skills": ["SQL", "Python"], "years": 3}, headers=KEY)
    assert r.status_code == 200
    job = r.json()["jobs"][0]
    assert job["match_pct"] == 67 and job["matched"] == ["Python", "SQL"]
    assert job["missing"] == ["Kafka"] and job["reach"] == "Stretch"
    assert "skills" not in job and "n_skills" not in job
    assert "workspace.jobradar_gold.fct_postings" in svc._runner.ran[-1]


@pytest.mark.parametrize(
    "body",
    [
        {"skills": ["Not a skill"], "years": 3},
        {"skills": [], "years": 3},
        {"skills": ["SQL"], "years": 99},
        {"skills": ["SQL"], "years": 3, "role_family": "Other"},
        {"skills": ["SQL"] * 41, "years": 3},
    ],
)
def test_match_rejects_anything_outside_the_allowed_values(api, svc, body):
    assert api.post("/match", json=body, headers=KEY).status_code == 422
    assert svc._runner.ran == []


def test_the_owners_list_needs_the_passphrase(api, svc, monkeypatch):
    assert api.get("/jobs/today", headers=KEY).status_code == 401
    assert api.get("/jobs/today", headers={**KEY, "X-Owner-Key": "guess"}).status_code == 401
    assert api.get("/me", headers=OWNER).json() == {"owner": True}
    assert svc._runner.ran == []  # wrong or missing passphrase: no query ran
    monkeypatch.delenv("JOBRADAR_OWNER_KEY")
    assert api.get("/jobs/today", headers=OWNER).status_code == 503


def test_visitors_ask_in_public_mode_and_the_owner_does_not(api, svc):
    api.post("/ask", json={"question": "What's on the Today list?"}, headers=KEY)
    system = svc._client.sent[0]["system"]
    assert "PUBLIC MODE" in system and "private" in system
    svc._client = Client()
    api.post("/ask", json={"question": "What's on the Today list?"}, headers=OWNER)
    assert "PUBLIC MODE" not in svc._client.sent[0]["system"]


# --- the router and the job-fit agent behind /ask ---------------------------------------


def test_ask_says_which_agent_answered_and_what_it_cost(api, svc):
    body = api.post("/ask", json={"question": "How many jobs are open?"}, headers=KEY).json()
    assert body["agent"] == "sql" and body["route_by"] == "model"
    assert body["cost_usd"] > 0 and body["input_tokens"] == 30  # router 10 + agent 2 x 10


def test_a_vague_question_gets_one_question_back(api, svc):
    svc._client = Client(route={"route": "clarify", "clarify_question": "Which job?"})
    body = api.post("/ask", json={"question": "Is this good?"}, headers=KEY).json()
    assert body["agent"] == "router" and body["answer"] == "Which job?"
    assert svc._client.sent == []


def test_a_pasted_posting_goes_to_the_job_fit_agent_with_the_browser_skills(api, svc):
    posting = "Data Engineer. Python, SQL and Spark on AWS. 2+ years. " * 10
    body = api.post(
        "/ask", json={"question": posting, "resume_skills": ["Python", "SQL", "Spark"]},
        headers=KEY,
    ).json()  # fmt: skip
    assert body["agent"] == "fit" and body["route_by"] == "rule"
    assert body["fit"]["verdict"] == "Apply" and body["fit"]["match_score"] == 75
    assert svc._client.routed == []  # the rule routed it: no router call


def test_the_job_fit_agent_asks_for_skills_when_none_were_sent(api, svc):
    svc._client = Client(route={"route": "fit", "company": "Ramp", "title": "Consultant"})
    body = api.post("/ask", json={"question": "Should I apply to Ramp?"}, headers=KEY).json()
    assert body["agent"] == "fit" and body["fit"] is None and "Match my resume" in body["answer"]


def test_unknown_skill_names_are_refused(api, svc):
    r = api.post("/ask", json={"question": "x" * 450, "resume_skills": ["Cobol++"]}, headers=KEY)
    assert r.status_code == 422
