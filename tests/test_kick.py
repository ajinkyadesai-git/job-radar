"""Starting the daily workflow from AWS: on time, never twice, and only for the right event."""

import importlib
import json
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from jobradar.ops import kick as kickmod
from jobradar.ops.kick import kick, pacific_midnight_utc

NOW = datetime(2026, 12, 7, 14, 17, tzinfo=UTC)  # 6:17 am PST


class GitHub:
    """A fake api.github.com: counts of successful and running runs, and the dispatch."""

    def __init__(self, succeeded=0, running=0, dispatch_status=204):
        self.succeeded, self.running, self.dispatch_status = succeeded, running, dispatch_status
        self.calls = []

    def __call__(self, req, timeout):
        self.calls.append((req.get_method(), req.full_url))
        assert req.headers["Authorization"] == "Bearer t0ken"
        if req.get_method() == "POST":
            assert json.loads(req.data) == {"ref": "main"}
            return Resp(self.dispatch_status, b"")
        n = self.succeeded if "status=success" in req.full_url else self.running
        return Resp(200, json.dumps({"total_count": n}).encode())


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
    assert "created=%3E%3D2026-12-07T08:00:00Z" in gh.calls[0][1]


@pytest.mark.parametrize("succeeded,running,why", [(1, 0, "succeeded"), (0, 1, "in progress")])
def test_never_starts_a_second_run(succeeded, running, why):
    gh = GitHub(succeeded=succeeded, running=running)
    out = kick("t0ken", "me/repo", now=NOW, opener=gh)
    assert not out.started and why in out.reason
    assert all(method == "GET" for method, _ in gh.calls)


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
