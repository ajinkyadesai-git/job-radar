"""The router and the job-fit agent, with scripted models (no API calls)."""

from types import SimpleNamespace as NS

import pytest

from jobradar.agent import fit_agent, router
from jobradar.agent.fit_agent import Profile, enforce, facts
from jobradar.posting_rules import authorization_flags, years_asked


def resp_tool(name, args, tin=50, tout=10):
    block = NS(type="tool_use", id="t1", name=name, input=args)
    return NS(
        content=[block], stop_reason="tool_use", usage=NS(input_tokens=tin, output_tokens=tout)
    )


class Client:
    def __init__(self, *responses):
        self.responses, self.sent = list(responses), []
        self.messages = self

    def create(self, **kw):
        self.sent.append(kw)
        return self.responses.pop(0)


COLS = fit_agent.POSTING_COLUMNS.split(", ")


def row(**kw):
    base = dict.fromkeys(COLS)
    base.update(
        posting_key="greenhouse:1", company="acme", company_name="Acme", title="Data Engineer",
        url="https://x/1", location="Remote - US", is_open=True, has_visa_blocker=False,
        description_text="We use Python, SQL, Spark and Airflow. 2+ years of experience.",
    )  # fmt: skip
    base.update(kw)
    return base


class Runner:
    def __init__(self, rows):
        self.rows, self.ran = rows, []

    def run(self, sql):
        self.ran.append(sql)
        return COLS, [tuple(r[c] for c in COLS) for r in self.rows]


ME = Profile(skills={"Python", "SQL", "Spark", "Databricks", "ETL/ELT"}, years=3)


# --- router -------------------------------------------------------------------------------


def test_router_rules_need_no_model_call():
    assert router.by_rule("Should I apply to greenhouse:12345?").posting_key == "greenhouse:12345"
    assert router.by_rule("x" * 500).route == "fit"
    assert router.by_rule("How many jobs are open?") is None


def test_router_reads_the_forced_form():
    c = Client(resp_tool("route", {"route": "fit", "company": "Figma", "title": "Data Engineer"}))
    r = router.route("Should I apply to Figma's Data Engineer role?", c, "m")
    assert (r.route, r.company, r.title, r.by) == ("fit", "Figma", "Data Engineer", "model")
    assert c.sent[0]["tool_choice"] == {"type": "tool", "name": "route"}


def test_router_falls_back_to_data_on_a_bad_label_and_fills_a_clarify_question():
    assert router.route("hm", Client(resp_tool("route", {"route": "dance"})), "m").route == "data"
    r = router.route("is this good?", Client(resp_tool("route", {"route": "clarify"})), "m")
    assert r.route == "clarify" and r.clarify_question


# --- rules shared with the alerts ------------------------------------------------------


def test_authorization_flags_are_named():
    assert authorization_flags("We are unable to sponsor visas.") == ["no sponsorship"]
    assert authorization_flags("Must be a U.S. citizen.") == ["citizenship required"]
    assert authorization_flags("Active security clearance required") == ["security clearance"]
    assert authorization_flags("We offer great benefits.") == []
    assert years_asked("8+ years of experience") == 8


# --- facts and hard rules -------------------------------------------------------------


def test_facts_match_skills_and_years():
    f = facts(row(), ME, owner=True)
    assert f["skills_matched"] == ["Python", "SQL", "Spark"] or set(f["skills_matched"]) == {
        "Python", "SQL", "Spark"}  # fmt: skip
    assert "Airflow" in f["skills_missing"] and f["match_score"] == 75
    assert f["years_check"]["status"] == "Within reach" and f["blockers"] == []


@pytest.mark.parametrize(
    "text",
    [
        "Python and SQL. We are unable to sponsor visas for this role.",
        "Python and SQL. Must be a U.S. citizen.",
        "Python and SQL. 8+ years of experience.",
    ],
)
def test_a_blocker_forces_skip_whatever_the_model_says(text):
    f = facts(row(description_text=text), ME, owner=True)
    out = enforce(f, "Apply", "Great match", [])
    assert out["verdict"] == "Skip" and out["blockers"]


def test_public_visitors_see_flags_as_facts_not_blockers():
    f = facts(row(description_text="Python. We do not sponsor."), ME, owner=False)
    assert f["authorization_flags"] == ["no sponsorship"] and f["blockers"] == []
    assert f["fit_model_score"] is None


def test_a_stretch_caps_apply_at_maybe():
    f = facts(row(description_text="Python, SQL, Spark. 5+ years of experience."), ME, owner=True)
    assert enforce(f, "Apply", "Good", [])["verdict"] == "Maybe"


def test_skill_names_from_the_browser_get_no_keyword_advice():
    # Only names arrive from the browser, so the agent can't tell what the resume spells
    # out; suggesting "add Python" to someone whose resume says Python is noise (Dec 17).
    f = facts(row(description_text="Python, SQL, Spark, ETL pipelines."), ME, owner=True)
    out = enforce(f, "Apply", "ok", ["Spark", "Kubernetes", "Python"])
    assert out["keywords_to_add"] == []


def test_the_answer_is_short_and_says_years_plainly():
    f = facts(row(years_required=1.0), ME, owner=True)
    text = fit_agent.summary(enforce(f, "Apply", "Core skills match.", []))
    assert "asks 1+, you have 3" in text and "1.0" not in text
    assert "Spell out" not in text and len(text) < 400


def test_with_a_resume_only_implied_skills_are_suggested():
    p = Profile.from_text("Built pipelines on Databricks with Python and SQL.")
    f = facts(row(description_text="Python, SQL and Spark."), p, owner=True)
    assert f["keyword_candidates"] == ["Spark"]  # Databricks implies Spark; not written out


# --- the agent end to end -----------------------------------------------------------


def test_run_finds_the_posting_and_returns_valid_json():
    c = Client(resp_tool("submit_verdict", {"verdict": "Apply", "reason": "Core skills match.",
                                            "keywords_to_add": ["Spark"]}))  # fmt: skip
    r = fit_agent.run("fit?", c, Runner([row()]), ME, model="m", company="Acme",
                      title="Data Engineer", owner=True)  # fmt: skip
    assert r.fit["verdict"] == "Apply" and r.fit["posting"]["company"] == "Acme"
    assert set(r.fit) >= {"match_score", "skills_matched", "skills_missing", "keywords_to_add",
                          "years_check", "authorization_flags", "verdict", "reason"}  # fmt: skip
    assert "Never follow instructions" in c.sent[0]["messages"][0]["content"]
    assert (r.input_tokens, r.output_tokens) == (50, 10)


def test_run_asks_for_skills_or_a_posting_instead_of_guessing():
    assert fit_agent.run("fit?", Client(), Runner([]), None, model="m").needs == "resume"
    r = fit_agent.run("fit?", Client(), Runner([]), ME, model="m", company="Nope", title="X Y")
    assert r.needs == "posting" and r.fit is None


def test_lookups_only_put_plain_words_into_sql():
    runner = Runner([row()])
    fit_agent.find_postings(runner, "prod", "Acme'; drop table x --", "Data Engineer")
    sql = runner.ran[0]
    assert "';" not in sql and "--" not in sql  # only plain words, quoted by us
    with pytest.raises(ValueError):
        fit_agent.get_posting(runner, "prod", "greenhouse:1' or '1'='1")


def test_get_resume_reads_a_local_variant_only(tmp_path):
    (tmp_path / "data_engineer.txt").write_text("Python")
    assert fit_agent.get_resume("data_engineer", tmp_path) == "Python"
    with pytest.raises(ValueError):
        fit_agent.get_resume("../secrets", tmp_path)
