"""MLflow tracking and registry for the fit model: every train is a registered version, publish
ships only a cloud-safe one and makes it the champion, and the old champion becomes 'previous'."""

import pytest

pytest.importorskip("mlflow")

import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402

from jobradar.cli import main  # noqa: E402
from jobradar.fit import tracking  # noqa: E402
from jobradar.fit.labels import time_split  # noqa: E402
from jobradar.fit.model import holds_resume, predict_proba, train_and_evaluate  # noqa: E402
from jobradar.fit.scores import model_version  # noqa: E402
from tests.test_fit import synthetic  # noqa: E402

KEY = "prod/ops/model/fit_model.joblib"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # the default store, data/mlruns, lands in the temp folder
    monkeypatch.setenv("MLFLOW_DISABLE_AGENT_HINT", "1")
    return tmp_path / "data" / "mlruns"


def train(**kwargs):
    data = synthetic()
    tr, te = time_split(data[["posting_key", "label_date", "y"]])
    return train_and_evaluate(data, tr["posting_key"], te["posting_key"], **kwargs)


def test_each_train_is_a_run_and_a_new_registered_version(store):
    pipe, report = train(skills_text="SQL, Spark")
    v1 = tracking.log_training(pipe, report, features="skills", n_labels=60, labels_sha="abc")
    v2 = tracking.log_training(pipe, report, features="skills", n_labels=61)
    assert (v1.version, v2.version) == (1, 2)
    assert v1.cloud_safe and v1.n_labels == 60 and v1.test_days == "2026-11-07"
    assert v1.metrics["model_pr_auc"] == report.model.pr_auc
    assert [v.version for v in tracking.versions()] == [2, 1]  # newest first
    loaded = tracking.load(tracking.resolve("1"))
    assert (predict_proba(loaded, synthetic()) == predict_proba(pipe, synthetic())).all()


def test_a_resume_model_is_registered_but_marked_laptop_only(store):
    pipe, report = train(resume_text="Jane Doe spark sql")
    v = tracking.log_training(pipe, report, features="resume", n_labels=60)
    assert not v.cloud_safe and holds_resume(tracking.load(v))


def test_publish_ships_the_version_makes_it_champion_and_keeps_previous(store, monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    laptop, r = train(resume_text="Jane Doe spark sql")
    cloud, r2 = train(skills_text="SQL")
    tracking.log_training(laptop, r, features="resume", n_labels=60)  # version 1
    tracking.log_training(cloud, r2, features="skills", n_labels=60)  # version 2
    tracking.log_training(cloud, r2, features="skills", n_labels=70)  # version 3
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-west-2")
        s3.create_bucket(
            Bucket="jr-test", CreateBucketConfiguration={"LocationConstraint": "us-west-2"}
        )
        publish = ["fit-publish", "--bucket", "jr-test", "--version"]
        with pytest.raises(SystemExit, match="resume text"):
            main([*publish, "1"])
        assert s3.list_objects_v2(Bucket="jr-test").get("KeyCount") == 0  # nothing uploaded

        assert main([*publish, "2"]) == 0
        assert tracking.resolve("champion").version == 2
        assert main([*publish, "latest"]) == 0
        meta = s3.head_object(Bucket="jr-test", Key=KEY)["Metadata"]
        assert meta["model-version"] == "3" and meta["n-labels"] == "70"
        assert b"Jane Doe" not in s3.get_object(Bucket="jr-test", Key=KEY)["Body"].read()
    assert tracking.resolve("champion").version == 3
    assert tracking.resolve("previous").version == 2  # one alias move away from a rollback
    assert main(["fit-models"]) == 0


def test_scores_name_the_registered_version(tmp_path):
    f = tmp_path / "m.joblib"
    f.write_bytes(b"model")
    assert model_version(f, 250, "7") == "v7-l250"
    assert model_version(f, 200).endswith("-l200")  # models published before MLflow


def test_only_types_from_trusted_packages_are_allowed():
    ok = ["sklearn.compose._column_transformer._RemainderColsList", "jobradar.fit.model.SkillMatch"]
    assert tracking.check_types(ok) == sorted(ok)
    with pytest.raises(ValueError, match="builtins.eval"):
        tracking.check_types([*ok, "builtins.eval"])


def test_rollback_republishes_the_previous_champion_and_can_roll_forward(store, monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    cloud, report = train(skills_text="SQL")
    for n in (60, 70):
        tracking.log_training(cloud, report, features="skills", n_labels=n)  # versions 1, 2
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-west-2")
        s3.create_bucket(
            Bucket="jr-test", CreateBucketConfiguration={"LocationConstraint": "us-west-2"}
        )
        with pytest.raises(SystemExit, match="no previous champion"):
            main(["fit-rollback", "--bucket", "jr-test"])
        main(["fit-publish", "--bucket", "jr-test", "--version", "1"])
        main(["fit-publish", "--bucket", "jr-test", "--version", "2"])

        assert main(["fit-rollback", "--bucket", "jr-test"]) == 0
        meta = s3.head_object(Bucket="jr-test", Key=KEY)["Metadata"]
        assert meta["model-version"] == "1"
        assert (tracking.resolve("champion").version, tracking.resolve("previous").version) == (
            1,
            2,
        )

        assert main(["fit-rollback", "--bucket", "jr-test"]) == 0  # rolls forward again
        assert s3.head_object(Bucket="jr-test", Key=KEY)["Metadata"]["model-version"] == "2"
