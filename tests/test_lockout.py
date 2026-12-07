"""Naming a Databricks lockout: the daily run records why, the watchdog email says what to do."""

import json

import boto3
from moto import mock_aws

from jobradar.cli import _report_lockout
from jobradar.ops import lockout

# The errors we actually got (Nov 22, Nov 26, Dec 6).
LIMIT = ('POST run-now: HTTP 404: {"error_code":"FEATURE_DISABLED","message":"Triggering new '
         'runs for organization 123 is currently disabled temporarily."}')  # fmt: skip
PAUSED = 'HTTP 400: {"error_code":"DENY_NEW_AND_EXISTING_RESOURCES","denyReason":"INACTIVE"}'


def test_the_two_lockouts_are_told_apart():
    assert lockout.classify(LIMIT) == lockout.DAILY_LIMIT
    assert lockout.classify(PAUSED) == lockout.PAUSED
    assert lockout.classify("BAD_REQUEST: Cannot create the resource") is None  # can't tell


def test_advice_says_wait_for_the_limit_and_sign_in_for_a_pause():
    assert "Signing in does not help" in lockout.advice(lockout.DAILY_LIMIT)
    paused = lockout.advice(lockout.PAUSED, "dbc-x.cloud.databricks.com")
    assert "https://dbc-x.cloud.databricks.com" in paused and "gh workflow run daily" in paused
    unknown = lockout.advice(None)
    assert "daily usage limit" in unknown and "paused" in unknown


@mock_aws
def test_the_daily_run_names_the_cause_and_records_it(monkeypatch, capsys):
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket="jr-lockout")
    monkeypatch.setenv("JOBRADAR_S3_BUCKET", "jr-lockout")
    monkeypatch.setenv("JOBRADAR_S3_PREFIX", "prod")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    assert _report_lockout(LIMIT) == lockout.DAILY_LIMIT
    assert "::error title=Databricks daily limit::" in capsys.readouterr().out
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket="jr-lockout")["Contents"]]
    assert len(keys) == 1 and keys[0].startswith("prod/ops/databricks_status/run_date=")
    body = json.loads(s3.get_object(Bucket="jr-lockout", Key=keys[0])["Body"].read())
    assert body["reason"] == "daily_limit" and "FEATURE_DISABLED" in body["detail"]
    assert _report_lockout("some other error") is None  # not a lockout: nothing recorded
