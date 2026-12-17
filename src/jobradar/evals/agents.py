"""Evals for the multi-agent Ask tab: the router and the job-fit agent.

    jobradar eval-agents                  both sets, with the default model
    jobradar eval-agents --only router    one set
    jobradar eval-agents --strict         exit 1 if a target is missed (CI)

Both sets are self-contained: fixed questions, made-up postings and a made-up profile in
evals/agents/, so they need no warehouse and no resume, and run on every pull request for
about a cent or two. Targets: router 95%+ correct; job-fit 80%+ verdict agreement and 100%
on hard blockers (never Apply to a posting with a blocker).
Scores go to evals/results/agents-latest.md.
"""

from __future__ import annotations

import csv
import json
import time
from dataclasses import dataclass, field
from pathlib import Path

from jobradar.agent import fit_agent, router
from jobradar.evals.runner import cost_usd

FOLDER = Path("evals/agents")
RESULTS = Path("evals/results")
TARGETS = {"router": 0.95, "fit": 0.80, "blockers": 1.0}


@dataclass
class SetScore:
    name: str
    total: int = 0
    passed: int = 0
    failures: list[str] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    seconds: float = 0.0
    extra: dict = field(default_factory=dict)

    @property
    def rate(self) -> float:
        return self.passed / self.total if self.total else 0.0


def run_router(client, model: str, folder: Path = FOLDER) -> SetScore:
    score = SetScore("router")
    started = time.time()
    with (folder / "router.csv").open() as f:
        for row in csv.DictReader(f):
            r = router.route(row["question"], client, model)
            score.tokens_in += r.input_tokens
            score.tokens_out += r.output_tokens
            score.total += 1
            if r.route in row["expected"].split("|"):
                score.passed += 1
            else:
                score.failures.append(f"{row['id']}: got {r.route}, expected {row['expected']}")
    score.seconds = round(time.time() - started, 1)
    return score


def load_profile(folder: Path = FOLDER) -> fit_agent.Profile:
    p = json.loads((folder / "profile.json").read_text())
    return fit_agent.Profile.from_names(p["skills"], years=p["years"])


def run_fit(client, model: str, folder: Path = FOLDER) -> SetScore:
    score = SetScore("fit")
    blockers_total = blockers_ok = 0
    valid = 0
    profile = load_profile(folder)
    started = time.time()
    for line in (folder / "fit_cases.jsonl").read_text().splitlines():
        if not line.strip():
            continue
        case = json.loads(line)
        r = fit_agent.run(
            case["title"], client, None, profile, model=model, owner=True,
            pasted_text=f"{case['title']}\n{case['posting_text']}",
        )  # fmt: skip
        score.tokens_in += r.input_tokens
        score.tokens_out += r.output_tokens
        score.total += 1
        verdict = (r.fit or {}).get("verdict")
        if r.fit is not None and verdict in fit_agent.VERDICTS:
            valid += 1
        if verdict == case["expected"]:
            score.passed += 1
        else:
            score.failures.append(f"{case['id']}: got {verdict}, expected {case['expected']}")
        if case.get("hard_blocker"):
            blockers_total += 1
            blockers_ok += verdict == "Skip"
    score.seconds = round(time.time() - started, 1)
    score.extra = {"blockers": (blockers_ok, blockers_total), "valid_json": (valid, score.total)}
    return score


def report(scores: list[SetScore], model: str) -> tuple[str, bool]:
    """A short markdown table, and whether every target was met."""
    ok = True
    lines = [
        f"# Agent evals ({time.strftime('%Y-%m-%d %H:%M')}, `{model}`)",
        "",
        "| Set | Score | Target | Result |",
        "|---|---|---|---|",
    ]
    for s in scores:
        met = s.rate >= TARGETS[s.name]
        ok &= met
        lines.append(
            f"| {s.name} | {s.passed} of {s.total} ({s.rate:.0%}) | {TARGETS[s.name]:.0%} "
            f"| {'pass' if met else 'MISS'} |"
        )
        if "blockers" in s.extra:
            good, total = s.extra["blockers"]
            met = total == 0 or good / total >= TARGETS["blockers"]
            ok &= met
            lines.append(
                f"| fit: hard blockers | {good} of {total} | 100% | {'pass' if met else 'MISS'} |"
            )
            v, t = s.extra["valid_json"]
            result = "pass" if v == t else "MISS"
            lines.append(f"| fit: valid JSON | {v} of {t} | 100% | {result} |")
            ok &= v == t
    tin = sum(s.tokens_in for s in scores)
    tout = sum(s.tokens_out for s in scores)
    n = sum(s.total for s in scores) or 1
    secs = sum(s.seconds for s in scores)
    lines += [
        "",
        f"Tokens: {tin:,} in, {tout:,} out; about ${cost_usd(model, tin, tout):.4f} for the run "
        f"(${cost_usd(model, tin, tout) / n:.5f} per question); {secs / n:.1f} s per question.",
    ]
    misses = [f for s in scores for f in s.failures]
    if misses:
        lines += ["", "Misses:", *[f"- {m}" for m in misses]]
    return "\n".join(lines) + "\n", ok


def save(md: str, folder: Path = RESULTS) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / "agents-latest.md"
    out.write_text(md)
    return out
