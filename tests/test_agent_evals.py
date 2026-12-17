"""The agent eval runner, with scripted models (no API calls)."""

import csv
from types import SimpleNamespace as NS

from jobradar.evals import agents


def tool_reply(name, args):
    block = NS(type="tool_use", id="t", name=name, input=args)
    return NS(content=[block], stop_reason="tool_use", usage=NS(input_tokens=40, output_tokens=8))


class Echo:
    """Answers the router with each question's expected label, the fit agent with Apply."""

    def __init__(self):
        self.messages = self
        rows = list(csv.DictReader((agents.FOLDER / "router.csv").read_text().splitlines()))
        self.labels = {r["question"]: r["expected"].split("|")[0] for r in rows}

    def create(self, **kw):
        text = kw["messages"][0]["content"]
        if kw["tools"][0]["name"] == "route":
            q = text.removeprefix("<question>").removesuffix("</question>")
            return tool_reply("route", {"route": self.labels[q]})
        return tool_reply(
            "submit_verdict", {"verdict": "Apply", "reason": "x", "keywords_to_add": []}
        )


def test_eval_sets_have_the_planned_size_and_labels():
    rows = list(csv.DictReader((agents.FOLDER / "router.csv").read_text().splitlines()))
    assert len(rows) == 30
    assert all(set(r["expected"].split("|")) <= {"data", "fit", "clarify"} for r in rows)
    cases = (agents.FOLDER / "fit_cases.jsonl").read_text().splitlines()
    assert len(cases) == 20


def test_the_runner_scores_and_the_hard_rules_hold_even_when_the_model_says_apply():
    client = Echo()
    r = agents.run_router(client, "claude-haiku-5-5")
    f = agents.run_fit(client, "claude-haiku-5-5")
    assert r.rate == 1.0
    good, total = f.extra["blockers"]
    assert total == 5 and good == 5  # code forces Skip on every blocker case
    md, ok = agents.report([r, f], "claude-haiku-5-5")
    assert "| router | 30 of 30" in md and "hard blockers | 5 of 5" in md
    assert not ok  # always-Apply cannot reach 80% agreement on the fit set
