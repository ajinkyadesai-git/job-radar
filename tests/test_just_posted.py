"""'Just posted' from AWS: the first round only remembers, later rounds email new jobs that fit
(one email per round), state lives in S3 and is saved only after the email is sent."""

import json

import pytest

from jobradar.config import BoardSource, Company
from jobradar.ingest.storage import LocalStorage
from jobradar.stream import cloud

OPENAI = Company(slug="openai", name="OpenAI", source=BoardSource.ASHBY, board_token="openai",
                 tier="A")  # fmt: skip
RAMP = Company(slug="ramp", name="Ramp", source=BoardSource.ASHBY, board_token="ramp", tier="A")


def board(*jobs):
    return {"jobs": [{"id": i, "title": t, "location": loc, "jobUrl": f"https://x/{i}"}
                     for i, t, loc in jobs]}  # fmt: skip


class FakeSNS:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    def publish(self, **kw):
        if self.fail:
            raise RuntimeError("SNS down")
        self.sent.append(kw)


def run(store, sns, boards):
    def fetch(c):
        b = boards[c.slug]
        if isinstance(b, Exception):
            raise b
        return b

    return cloud.run_from_environment(store, sns, fetch, [OPENAI, RAMP])


@pytest.fixture(autouse=True)
def topic(monkeypatch):
    monkeypatch.setenv("JOBRADAR_JUST_POSTED_TOPIC_ARN", "arn:aws:sns:us-west-2:0:digest")


def test_first_round_remembers_then_one_email_for_the_jobs_that_fit(tmp_path):
    store, sns = LocalStorage(tmp_path), FakeSNS()
    start = {"openai": board(("1", "Data Engineer", "San Francisco, CA")), "ramp": board()}
    r = run(store, sns, start)
    assert r["first_check"] == ["openai", "ramp"] and sns.sent == []  # no flood on deploy
    assert json.loads(store.get_bytes(cloud.STATE_KEY))["openai"]

    later = {
        "openai": board(("1", "Data Engineer", "San Francisco, CA"),
                        ("2", "Analytics Engineer", "New York, NY"),
                        ("3", "Account Executive", "New York, NY"),  # not a fit
                        ("4", "Staff Data Scientist", "San Francisco, CA")),  # not my level
        "ramp": board(("9", "Integration Engineer", "Remote, US"),
                      ("8", "Solutions Engineer", "Remote, US")),  # presales: not a fit
    }  # fmt: skip
    r = run(store, sns, later)
    assert len(sns.sent) == 1  # one email per round
    msg = sns.sent[0]
    assert msg["Subject"] == "Job Radar: just posted at OpenAI, Ramp (2)"
    assert "Analytics Engineer at OpenAI" in msg["Message"] and "https://x/9" in msg["Message"]
    assert "Account Executive" not in msg["Message"] and "Staff Data" not in msg["Message"]
    assert r["emailed"] == ["OpenAI: Analytics Engineer", "Ramp: Integration Engineer"]

    run(store, sns, later)  # nothing changed: quiet
    assert len(sns.sent) == 1


def test_a_failed_email_is_retried_next_round_not_lost(tmp_path):
    store = LocalStorage(tmp_path)
    run(store, FakeSNS(), {"openai": board(), "ramp": board()})
    new = {"openai": board(("2", "AI Engineer", "Seattle, WA")), "ramp": board()}
    with pytest.raises(RuntimeError):
        run(store, FakeSNS(fail=True), new)
    sns = FakeSNS()
    run(store, sns, new)  # state wasn't saved, so the job is still new
    assert len(sns.sent) == 1 and "AI Engineer" in sns.sent[0]["Message"]


def test_a_failing_board_is_skipped_and_never_reads_as_every_job_closed(tmp_path):
    store, sns = LocalStorage(tmp_path), FakeSNS()
    run(store, sns, {"openai": board(("1", "Data Engineer", "SF, CA")), "ramp": board()})
    r = run(store, sns, {"openai": RuntimeError("HTTP 503"), "ramp": board()})
    assert r["failed"] == {"openai": "HTTP 503"} and r["events"] == 0
    assert json.loads(store.get_bytes(cloud.STATE_KEY))["openai"]  # memory kept


def test_off_switch(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBRADAR_JUST_POSTED", "off")
    assert "switched off" in run(LocalStorage(tmp_path), FakeSNS(), {})["skipped"]


def test_the_lambda_routes_poll_to_the_check(monkeypatch):
    import importlib

    from fastapi.testclient import TestClient

    monkeypatch.setenv("JOBRADAR_WATCHDOG", "1")
    import jobradar.api.app as app_module

    app_module = importlib.reload(app_module)
    monkeypatch.setattr(cloud, "run_from_environment", lambda: {"events": 0, "emailed": []})
    res = TestClient(app_module.app).post("/events", json={"action": "poll"})
    assert res.status_code == 200 and res.json() == {"events": 0, "emailed": []}


# --- DynamoDB state (one item per company, optimistic locking) ------------------------------


@pytest.fixture
def table(monkeypatch):
    import boto3
    from moto import mock_aws

    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    with mock_aws():
        ddb = boto3.client("dynamodb", region_name="us-west-2")
        ddb.create_table(
            TableName="state",
            KeySchema=[{"AttributeName": "company", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "company", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield ddb


def test_dynamo_state_round_trips_and_only_writes_what_changed(table):
    s = cloud.DynamoState("state", table)
    assert s.get("openai") is None
    s.put("openai", {"ashby:1": {"title": "Data Engineer"}})
    s.save()
    item = table.get_item(TableName="state", Key={"company": {"S": "openai"}})["Item"]
    assert item["version"]["N"] == "1" and "postings_gz" in item

    again = cloud.DynamoState("state", table)
    assert again.get("openai") == {"ashby:1": {"title": "Data Engineer"}}
    again.get("ramp")
    again.save()  # nothing changed: no writes
    assert "Item" not in table.get_item(TableName="state", Key={"company": {"S": "ramp"}})


def test_dynamo_state_refuses_to_overwrite_a_newer_write(table):
    from botocore.exceptions import ClientError

    first, second = cloud.DynamoState("state", table), cloud.DynamoState("state", table)
    first.get("openai"), second.get("openai")  # both read "no item yet"
    first.put("openai", {"a": {}})
    first.save()
    second.put("openai", {"b": {}})
    with pytest.raises(ClientError, match="ConditionalCheckFailed"):
        second.save()  # an overlapping round can't silently clobber the first
    assert cloud.DynamoState("state", table).get("openai") == {"a": {}}


def test_a_large_board_stays_small_in_dynamodb(table):
    big = {
        f"greenhouse:{i}": {"title": f"Senior Data Engineer {i}", "location": "San Francisco, CA",
                            "url": f"https://boards.greenhouse.io/x/jobs/{i}"}
        for i in range(1500)
    }  # fmt: skip
    s = cloud.DynamoState("state", table)
    s.get("big")
    s.put("big", big)
    s.save()
    item = table.get_item(TableName="state", Key={"company": {"S": "big"}})["Item"]
    assert len(item["postings_gz"]["B"]) < 100_000  # DynamoDB's item limit is 400 KB


def test_the_lambda_uses_the_table_when_one_is_set(table, monkeypatch):
    import jobradar.stream.cloud as c

    monkeypatch.setenv("JOBRADAR_STREAM_TABLE", "state")
    real = c.DynamoState
    monkeypatch.setattr(c, "DynamoState", lambda name: real(name, table))
    sns = FakeSNS()
    boards = {"openai": board(("1", "Data Engineer", "SF, CA")), "ramp": board()}
    r = c.run_from_environment(None, sns, lambda co: boards[co.slug], [OPENAI, RAMP])
    assert r["first_check"] == ["openai", "ramp"]
    boards["openai"] = board(("1", "Data Engineer", "SF, CA"), ("2", "AI Engineer", "Seattle, WA"))
    r = c.run_from_environment(None, sns, lambda co: boards[co.slug], [OPENAI, RAMP])
    assert r["emailed"] == ["OpenAI: AI Engineer"] and len(sns.sent) == 1
