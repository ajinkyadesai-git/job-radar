"""Drift check: the champion's first day is its reference; later days get a PSI per feature."""

import json

import numpy as np
import pandas as pd

from jobradar.fit import drift
from jobradar.ingest.storage import LocalStorage
from jobradar.ops.triage import TriageRun, digest, drift_note


def jobs(data_share: float, senior_share: float = 0.2, n: int = 500) -> pd.DataFrame:
    k, s = int(n * data_share), int(n * senior_share)
    return pd.DataFrame(
        {
            "role_family": ["Data / BI / AI"] * k + ["Software"] * (n - k),
            "seniority": ["Senior"] * s + ["Mid or not stated"] * (n - s),
        }
    )


def uniform(n=500, lo=0.0, hi=1.0, seed=0):
    return np.random.default_rng(seed).uniform(lo, hi, n)


def test_psi_is_zero_for_the_same_mix_and_grows_with_the_shift():
    ref = {"a": 0.5, "b": 0.5}
    assert drift.psi(ref, ref) == 0
    small, big = drift.psi(ref, {"a": 0.55, "b": 0.45}), drift.psi(ref, {"a": 0.9, "b": 0.1})
    assert 0 < small < drift.MODERATE <= drift.SIGNIFICANT < big
    assert drift.psi(ref, {"a": 0.5, "b": 0.3, "new": 0.2}) > 0  # a new value counts, no crash


def test_rare_categories_are_grouped_so_they_do_not_add_noise():
    ref = {f"c{i}": 0.09 for i in range(10)} | {"tiny": 0.1}
    today = dict(ref) | {"tiny": 0.0, "brand new": 0.1}
    assert drift.psi(ref, today, group_rare=True) < drift.psi(ref, today)


def test_first_day_becomes_the_reference_then_days_are_compared(tmp_path):
    store = LocalStorage(tmp_path)
    day1 = drift.check(store, jobs(0.3), uniform(), uniform(), "v1-l200", "2026-12-09")
    assert day1 is None and store.get_bytes(drift.reference_key("v1-l200"))

    same = drift.check(store, jobs(0.3), uniform(seed=1), uniform(seed=2), "v1-l200", "2026-12-10")
    assert same["level"] == "stable" and same["reference_date"] == "2026-12-09"

    # The market moved: twice the data roles, and the model scores everything low.
    moved = drift.check(
        store, jobs(0.7), uniform(hi=0.3), uniform(), "v1-l200", "2026-12-11"
    )  # fmt: skip
    assert moved["level"] == "significant"
    assert moved["features"]["role_family"]["level"] == "significant"
    assert moved["worst_feature"] == "fit_score"
    saved = json.loads(store.get_bytes(drift.report_key("2026-12-11")))
    assert saved["model_version"] == "v1-l200" and "retrain" in drift.summary(saved)

    # A new champion starts its own reference.
    assert drift.check(store, jobs(0.7), uniform(), uniform(), "v2-l250", "2026-12-12") is None


def test_profiles_hold_shares_only():
    p = drift.profile(jobs(0.3), uniform(), uniform())
    assert set(p) == {"n_jobs", "features"}
    for shares in p["features"].values():
        assert abs(sum(shares.values()) - 1) < 1e-3
        assert all(isinstance(v, float) for v in shares.values())


def test_triage_email_mentions_drift_only_when_it_matters(tmp_path):
    store = LocalStorage(tmp_path)
    assert drift_note(store, "2026-12-11") == ""  # no report yet
    drift.check(store, jobs(0.3), uniform(), uniform(), "v1-l200", "2026-12-09")
    drift.check(store, jobs(0.3), uniform(seed=1), uniform(seed=2), "v1-l200", "2026-12-10")
    assert drift_note(store, "2026-12-10") == ""  # stable: say nothing
    drift.check(store, jobs(0.7), uniform(hi=0.3), uniform(), "v1-l200", "2026-12-11")
    note = drift_note(store, "2026-12-11")
    assert "significant" in note
    run = TriageRun(run_date="2026-12-11", model="haiku", drift_note=note)
    assert "Model check: Drift vs 2026-12-09" in digest(run)
