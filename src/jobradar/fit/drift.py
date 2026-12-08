"""Is today's job market still the one the champion model was published into? (data drift)

The daily cloud run scores every open job with the champion fit model. Right after, it
profiles those jobs: the mix of role families and seniority, how many of each job's skills
I have, and the scores the model gave. The first day a champion scores becomes its
reference profile; every later day is compared with it using the population stability
index (PSI), one number per feature:

    PSI < 0.10        stable
    0.10 to 0.25      moderate: worth a look
    0.25 or more      significant: time to label recent jobs and retrain

Only shares of jobs are stored (e.g. 31% Data / BI / AI), never job text or anything about
me, so the profiles live next to the model in S3:

    ops/model/drift_reference/<model version>.json   the champion's first day
    ops/drift/run_date=<day>/drift.json               each day's comparison
"""

from __future__ import annotations

import math
from collections.abc import Sequence

import numpy as np
import pandas as pd

MODERATE = 0.10
SIGNIFICANT = 0.25
EPSILON = 1e-4  # a bucket that is empty on one side would make PSI infinite
TOP_CATEGORIES = 8  # rarer values are grouped as "other", so tiny buckets don't add noise
BINS = [0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0001]  # fixed, for 0..1 values
CATEGORICAL = ("role_family", "seniority")


def _shares(values: pd.Series) -> dict[str, float]:
    counts = values.fillna("unknown").astype(str).value_counts(normalize=True)
    return {k: round(float(v), 6) for k, v in counts.items()}


def _binned(values: Sequence[float]) -> dict[str, float]:
    arr = np.clip(np.asarray(values, dtype=float), 0.0, 1.0)
    counts, _ = np.histogram(arr, bins=BINS)
    total = counts.sum() or 1
    labels = [f"{BINS[i]:.1f}-{min(BINS[i + 1], 1.0):.1f}" for i in range(len(counts))]
    return {label: round(c / total, 6) for label, c in zip(labels, counts, strict=True)}


def profile(jobs: pd.DataFrame, scores: Sequence[float], skill_share: Sequence[float]) -> dict:
    """The shares that describe one day's open jobs."""
    features = {col: _shares(jobs[col]) for col in CATEGORICAL if col in jobs}
    features["fit_score"] = _binned(scores)
    features["skill_match"] = _binned(skill_share)
    return {"n_jobs": len(jobs), "features": features}


def _top(reference: dict[str, float]) -> set[str]:
    return set(sorted(reference, key=reference.get, reverse=True)[:TOP_CATEGORIES])


def psi(reference: dict[str, float], today: dict[str, float], group_rare: bool = False) -> float:
    """Population stability index between two sets of shares."""
    if group_rare:
        keep = _top(reference)

        def group(d):
            out: dict[str, float] = {}
            for k, v in d.items():
                key = k if k in keep else "other"
                out[key] = out.get(key, 0.0) + v
            return out

        reference, today = group(reference), group(today)
    total = 0.0
    for key in set(reference) | set(today):
        e = max(reference.get(key, 0.0), EPSILON)
        a = max(today.get(key, 0.0), EPSILON)
        total += (a - e) * math.log(a / e)
    return round(total, 4)


def level(value: float) -> str:
    if value >= SIGNIFICANT:
        return "significant"
    return "moderate" if value >= MODERATE else "stable"


def compare(reference: dict, today: dict, model_version: str, run_date: str) -> dict:
    """One PSI per feature, the biggest shift, and the overall level."""
    per_feature = {}
    for name, ref in reference["features"].items():
        if name in today["features"]:
            value = psi(ref, today["features"][name], group_rare=name in CATEGORICAL)
            per_feature[name] = {"psi": value, "level": level(value)}
    worst = max(per_feature, key=lambda k: per_feature[k]["psi"]) if per_feature else None
    overall = per_feature[worst]["level"] if worst else "stable"
    return {
        "run_date": run_date,
        "model_version": model_version,
        "reference_date": reference.get("run_date"),
        "n_jobs": today["n_jobs"],
        "n_jobs_reference": reference["n_jobs"],
        "level": overall,
        "worst_feature": worst,
        "features": per_feature,
    }


def summary(report: dict) -> str:
    """One line for the run log and the triage email."""
    worst = report["worst_feature"]
    if not worst:
        return "Drift: nothing to compare."
    value = report["features"][worst]["psi"]
    since = report.get("reference_date") or "the model's first day"
    text = {
        "stable": "stable",
        "moderate": "moderate shift, worth a look",
        "significant": "significant shift: label recent jobs and retrain (jobradar fit-train)",
    }[report["level"]]
    return (
        f"Drift vs {since} (model {report['model_version']}): {text}; biggest: {worst} PSI {value}."
    )


def reference_key(model_version: str) -> str:
    return f"ops/model/drift_reference/{model_version}.json"


def report_key(run_date: str) -> str:
    return f"ops/drift/run_date={run_date}/drift.json"


def check(storage, jobs: pd.DataFrame, scores, skill_share, model_version: str, run_date: str):
    """Profile today's scored jobs; the first day of a model becomes its reference, later days
    are compared with it. Returns the report, or None on the reference day."""
    import json

    today = profile(jobs, scores, skill_share) | {"run_date": run_date}
    stored = storage.get_bytes(reference_key(model_version))
    if stored is None:
        body = json.dumps(today, indent=2).encode()
        storage.put_bytes(reference_key(model_version), body, "application/json")
        return None
    report = compare(json.loads(stored), today, model_version, run_date)
    body = json.dumps(report, indent=2).encode()
    storage.put_bytes(report_key(run_date), body, "application/json")
    return report
