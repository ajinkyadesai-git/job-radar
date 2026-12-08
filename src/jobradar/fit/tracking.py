"""Experiment tracking and a model registry for the fit model, with MLflow on the laptop.

    jobradar fit-train            # trains, then logs a run and registers a new model version
    jobradar fit-models           # every version with its scores; which one is the champion
    jobradar fit-publish          # ships the newest version to S3 and makes it the champion
    jobradar fit-publish --version 3

Each fit-train becomes an MLflow run: its settings (params), its scores on the held-out day
(metrics), the full report and the trained pipeline. The pipeline is registered as a new
version of the "job-radar-fit" model. The version the daily cloud job uses carries the
"champion" alias; the one it replaced carries "previous", so a rollback is one alias move.

Everything stays on the laptop (data/mlruns/, git-ignored): the labels and a resume-based model
never leave it. The cloud keeps reading the one file fit-publish uploads; that file now says
which registered version it is, so every score in Databricks names the model that made it.
Not Databricks' hosted MLflow: it would spend the Free Edition's daily compute allowance.
"""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass
from pathlib import Path

EXPERIMENT = "job-radar-fit"
MODEL_NAME = "job-radar-fit"
CHAMPION = "champion"
PREVIOUS = "previous"
DEFAULT_STORE = Path("data/mlruns")

# Saved with skops (no pickle): loading refuses any type not on the model's trusted list, so a
# tampered model file can't run code. The list is what this model actually holds, and only
# from these packages; the exact sklearn types vary by version, so they aren't hard-coded.
TRUSTED_PREFIXES = ("sklearn.", "numpy.", "scipy.", "jobradar.fit.model.")


def trusted_types(pipe) -> list[str]:
    """The non-default types a skops dump of `pipe` needs, refusing any from another package."""
    import skops.io as sio

    found = sio.get_untrusted_types(data=sio.dumps(pipe))
    return check_types(found)


def check_types(found) -> list[str]:
    foreign = [t for t in found if not t.startswith(TRUSTED_PREFIXES)]
    if foreign:
        raise ValueError(f"model holds types outside the trusted packages: {foreign}")
    return sorted(found)


# Scores worth comparing between versions, from fit_model.Report.
METRICS = ("pr_auc", "precision_at_10", "precision", "recall")


@dataclass
class Version:
    version: int
    run_id: str
    aliases: list[str]
    cloud_safe: bool
    n_labels: int
    test_days: str
    metrics: dict[str, float]


def _mlflow(store: str | Path = DEFAULT_STORE):
    """Point MLflow at a SQLite store and an artifacts folder under `store`."""
    import mlflow

    store = Path(store).resolve()
    store.mkdir(parents=True, exist_ok=True)
    uri = f"sqlite:///{store / 'mlflow.db'}"
    mlflow.set_tracking_uri(uri)
    mlflow.set_registry_uri(uri)
    if mlflow.get_experiment_by_name(EXPERIMENT) is None:
        mlflow.create_experiment(EXPERIMENT, artifact_location=(store / "artifacts").as_uri())
    mlflow.set_experiment(EXPERIMENT)
    return mlflow


def labels_fingerprint(path: str | Path) -> str:
    """A short hash of the labels file, so a run records exactly which labels trained it."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:12]


def log_training(
    pipe,
    report,
    *,
    features: str,
    n_labels: int,
    labels_sha: str = "",
    store: str | Path = DEFAULT_STORE,
) -> Version:
    """Log one fit-train as an MLflow run and register the pipeline as a new model version."""
    from mlflow.tracking import MlflowClient

    from jobradar.fit.model import holds_resume

    mlflow = _mlflow(store)
    cloud_safe = not holds_resume(pipe)
    r = asdict(report)
    with mlflow.start_run(run_name=f"fit-{features}-l{n_labels}") as run:
        mlflow.log_params(
            {
                "features": features,
                "classifier": "logistic_regression",
                "C": pipe.named_steps["clf"].C,
                "threshold": report.threshold,
                "n_labels": n_labels,
                "n_train": report.n_train,
                "n_test": report.n_test,
                "train_days": f"{report.train_days[0]}..{report.train_days[-1]}",
                "test_days": ",".join(report.test_days),
                "labels_sha": labels_sha,
            }
        )
        for side in ("model", "baseline"):
            for name in METRICS:
                value = r[side].get(name)
                if value is not None:
                    mlflow.log_metric(f"{side}_{name}", float(value))
        mlflow.set_tags({"cloud_safe": str(cloud_safe).lower(), "features": features})
        mlflow.log_dict(r, "fit_report.json")
        info = mlflow.sklearn.log_model(
            pipe,
            name="model",
            registered_model_name=MODEL_NAME,
            skops_trusted_types=trusted_types(pipe),
        )
    client = MlflowClient()
    number = str(info.registered_model_version)
    client.set_model_version_tag(MODEL_NAME, number, "cloud_safe", str(cloud_safe).lower())
    client.set_model_version_tag(MODEL_NAME, number, "run_name", run.info.run_name)
    return _version(client, int(number))


def _version(client, number: int) -> Version:
    mv = client.get_model_version(MODEL_NAME, str(number))
    run = client.get_run(mv.run_id)
    return Version(
        version=int(mv.version),
        run_id=mv.run_id,
        aliases=sorted(mv.aliases or []),
        cloud_safe=mv.tags.get("cloud_safe") == "true",
        n_labels=int(run.data.params.get("n_labels", 0)),
        test_days=run.data.params.get("test_days", ""),
        metrics={k: v for k, v in run.data.metrics.items() if k.startswith("model_")},
    )


def versions(store: str | Path = DEFAULT_STORE) -> list[Version]:
    """Every registered version, newest first."""
    from mlflow.tracking import MlflowClient

    _mlflow(store)
    client = MlflowClient()
    found = client.search_model_versions(f"name = '{MODEL_NAME}'")
    return [_version(client, n) for n in sorted((int(m.version) for m in found), reverse=True)]


def resolve(which: str = "latest", store: str | Path = DEFAULT_STORE) -> Version:
    """'latest', 'champion', 'previous', or a version number -> that version."""
    from mlflow.tracking import MlflowClient

    _mlflow(store)
    client = MlflowClient()
    if which in (CHAMPION, PREVIOUS):
        return _version(client, int(client.get_model_version_by_alias(MODEL_NAME, which).version))
    if which == "latest":
        all_versions = versions(store)
        if not all_versions:
            raise LookupError("no registered fit model yet: run jobradar fit-train first")
        return all_versions[0]
    return _version(client, int(which))


def load(version: Version, store: str | Path = DEFAULT_STORE):
    """The trained sklearn pipeline of a registered version."""
    mlflow = _mlflow(store)
    return mlflow.sklearn.load_model(f"models:/{MODEL_NAME}/{version.version}")


def promote(version: Version, store: str | Path = DEFAULT_STORE) -> int | None:
    """Make `version` the champion; the old champion becomes 'previous'. Returns the old one."""
    from mlflow.exceptions import MlflowException
    from mlflow.tracking import MlflowClient

    _mlflow(store)
    client = MlflowClient()
    try:
        old = int(client.get_model_version_by_alias(MODEL_NAME, CHAMPION).version)
    except MlflowException:
        old = None
    if old is not None and old != version.version:
        client.set_registered_model_alias(MODEL_NAME, PREVIOUS, str(old))
    client.set_registered_model_alias(MODEL_NAME, CHAMPION, str(version.version))
    return old
