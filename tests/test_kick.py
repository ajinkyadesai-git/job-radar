"""Starting the daily workflow from AWS: on time, never twice, and only for the right event."""

import importlib
import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from jobradar.ops import kick as kickmod
from jobradar.ops.kick import kick, pacific_midnight_utc

NOW = datetime(2026, 12, 7, 14, 17, tzinfo=UTC)  # 6:17 am PST


def run(status="completed", conclusion="success", minutes=10, created="2026-12-07T13:00:00Z",
        id=1):  # fmt: skip
    start = datetime.fromisoformat(created.replace("Z", "+00:00"))
    end = start + timedelta(minutes=minutes)
    return {
        "id": id, "status": status, "conclusion": conclusion, "created_at": created,
        "run_started_at": created, "updated_at": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }  # fmt: skip


class GitHub:
    """A fake api.github.com: the list of recent runs, and the dispatch."""

    def __init__(self, succeeded=0, running=0, dispatch_status=204, runs=None, total_count=None):
        self.runs = list(runs or [])
        self.runs += [run(id=10 + i) for i in range(succeeded)]
        self.runs += [run("in_progress", None, id=20 + i) for i in range(running)]
        self.total_count, self.dispatch_status = total_count, dispatch_status
        self.calls = []

    def __call__(self, req, timeout):
        self.calls.append((req.get_method(), req.full_url))
        assert req.headers["Authorization"] == "Bearer t0ken"
        if req.get_method() == "POST":
            assert json.loads(req.data) == {"ref": "main"}
            return Resp(self.dispatch_status, b"")
        total = len(self.runs) if self.total_count is None else self.total_count
        return Resp(200, json.dumps({"total_count": total, "workflow_runs": self.runs}).encode())


class Resp:
    def __init__(self, status, body):
        self.status, self.body = status, body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_midnight_pacific_in_utc():
    assert pacific_midnight_utc(NOW) == "2026-12-07T08:00:00Z"
    # 5 pm PST on Dec 7 is already Dec 8 in UTC, but still Dec 7 in Pacific.
    assert pacific_midnight_utc(datetime(2026, 12, 8, 1, 0, tzinfo=UTC)) == "2026-12-07T08:00:00Z"
    assert pacific_midnight_utc(datetime(2026, 7, 1, 14, 17, tzinfo=UTC)) == "2026-07-01T07:00:00Z"


def test_starts_the_run_when_nothing_ran_today():
    gh = GitHub()
    out = kick("t0ken", "me/repo", now=NOW, opener=gh)
    assert out.started
    assert gh.calls[-1] == (
        "POST",
        "https://api.github.com/repos/me/repo/actions/workflows/daily.yml/dispatches",
    )
    assert "created=%3E%3D2026-12-07T08:00:00Z" in gh.calls[0][1]  # midnight Pacific


@pytest.mark.parametrize("succeeded,running,why", [(1, 0, "succeeded"), (0, 1, "in progress")])
def test_never_starts_a_second_run(succeeded, running, why):
    gh = GitHub(succeeded=succeeded, running=running)
    out = kick("t0ken", "me/repo", now=NOW, opener=gh)
    assert not out.started and why in out.reason
    assert all(method == "GET" for method, _ in gh.calls)


def test_ignores_a_phantom_in_progress_count_and_starts_the_run():
    # Dec 9: GitHub's total_count said a run was in progress; no run was.
    gh = GitHub(runs=[], total_count=1)
    assert kick("t0ken", "me/repo", now=NOW, opener=gh).started


def test_a_gated_skip_after_midnight_is_not_a_finished_day():
    # Yesterday's late cron, skipped by the gate in 9 seconds, created after midnight Pacific.
    skipped = run(minutes=0.15, created="2026-12-07T09:30:00Z")
    out = kick("t0ken", "me/repo", now=NOW, opener=GitHub(runs=[skipped]))
    assert out.started and out.checks["succeeded_today"] == 0


def test_yesterdays_success_and_a_stuck_old_run_do_not_block_today():
    yesterday = run(created="2026-12-07T07:00:00Z")  # before midnight Pacific (08:00 UTC)
    stuck = run("queued", None, created="2026-12-07T01:00:00Z")  # 13 hours old
    assert kick("t0ken", "me/repo", now=NOW, opener=GitHub(runs=[yesterday, stuck])).started


def test_a_refused_dispatch_is_an_error_so_the_alarm_emails():
    with pytest.raises(RuntimeError, match="HTTP 403"):
        kick("t0ken", "me/repo", now=NOW, opener=GitHub(dispatch_status=403))


def test_the_events_route_sends_kick_events_to_kick_and_others_to_the_watchdog(monkeypatch):
    import jobradar.api.app as appmod
    from jobradar.ops import watchdog

    monkeypatch.setenv("JOBRADAR_WATCHDOG", "1")
    mod = importlib.reload(appmod)
    ran = []
    monkeypatch.setattr(
        kickmod, "run_from_environment", lambda: ran.append("kick") or kickmod.Kick()
    )
    monkeypatch.setattr(watchdog, "run_from_environment",
                        lambda: ran.append("watchdog") or watchdog.Report(day="d"))  # fmt: skip
    c = TestClient(mod.app)
    assert c.post("/events", json={"action": "kick"}).status_code == 200
    assert (
        c.post(
            "/events", json={"source": "aws.events", "detail-type": "Scheduled Event"}
        ).status_code
        == 200
    )
    assert c.post("/events", content=b"").status_code == 200  # no body: the nightly check
    assert ran == ["kick", "watchdog", "watchdog"]
    monkeypatch.delenv("JOBRADAR_WATCHDOG")
    importlib.reload(appmod)
