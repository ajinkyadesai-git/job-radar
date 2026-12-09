"""Job Radar's daily pipeline as an Airflow DAG: the same steps, in the same order, as the
GitHub Actions workflow that runs it in production (.github/workflows/daily.yml).

    ingest -> lakehouse (Databricks) -> dbt build -> fit_score + skills_index
           -> rebuild_postings -> freshness -> export_serving -> triage

Every task calls the same `jobradar` CLI command the workflow runs, so the two can't disagree
about what a step does. It runs against **dev** (S3 prefix dev/, dbt target dev), never prod.

Two modes, chosen per run (Trigger DAG w/ config, or the `mode` param):
  plan  (default) each task prints the command it would run: free, no credentials, used by CI
  dev   runs the commands against dev; uses Databricks compute and a cent of Claude API

Why production stays on GitHub Actions: one pipeline, a fixed order, and a free scheduler with
logs and alerts. Airflow pays off with many pipelines, cross-pipeline dependencies, sensors and
backfills across a team. This DAG shows those pieces on Job Radar's real steps: retries with
exponential backoff, timeouts, a step allowed to fail without blocking the data
(trigger_rule all_done), one run at a time, and backfills by date (ingest --load-date {{ ds }}).
"""

from __future__ import annotations

from datetime import datetime, timedelta

try:  # Airflow 3
    from airflow.providers.standard.operators.bash import BashOperator
    from airflow.sdk import DAG, Param
except ImportError:  # Airflow 2
    from airflow import DAG
    from airflow.models.param import Param
    from airflow.operators.bash import BashOperator

REPO = "/opt/job-radar"  # the repo, mounted into the Airflow container (docker-compose.yml)
DEV = {"JOBRADAR_ENV": "dev", "JOBRADAR_S3_PREFIX": "dev", "JOBRADAR_DEST": "s3"}
SKIP = 99  # a task that exits 99 is marked skipped, not failed


def step(command: str, prod_only: bool = False) -> str:
    """The command for this run's mode: printed in plan mode, run in dev mode."""
    run = f"echo 'prod only: skipped in dev'; exit {SKIP}" if prod_only else command
    return (
        "{% if params.mode == 'dev' %}" + run + "{% else %}"
        f"echo 'plan: would run: {command}'"
        "{% endif %}"
    )


default_args = {
    "owner": "job-radar",
    "retries": 2,
    "retry_delay": timedelta(minutes=2),
    "retry_exponential_backoff": True,  # 2, then 4 minutes
    "execution_timeout": timedelta(hours=1),
}

with DAG(
    dag_id="job_radar_daily",
    description="Job boards -> S3 -> Databricks -> dbt -> scores -> snapshot -> triage (dev)",
    schedule="17 14 * * *",  # 14:17 UTC, 6:17 am PST: the same time as production
    start_date=datetime(2026, 12, 1),
    catchup=False,  # backfill on purpose: airflow backfill create ... (README)
    max_active_runs=1,  # like the workflow's concurrency group: never two at once
    default_args=default_args,
    params={"mode": Param("plan", enum=["plan", "dev"], description="plan prints, dev runs")},
    tags=["job-radar"],
    doc_md=__doc__,
) as dag:

    def task(task_id: str, command: str, **kw) -> BashOperator:
        return BashOperator(
            task_id=task_id, bash_command=step(command, kw.pop("prod_only", False)),
            cwd=REPO, env=DEV, append_env=True, skip_on_exit_code=SKIP, **kw,
        )  # fmt: skip

    ingest = task("ingest", "jobradar ingest --load-date {{ ds }}")
    lakehouse = task(
        "lakehouse",
        "jobradar databricks-run --job job-radar-daily --param env=dev --timeout 3600",
    )
    dbt_build = task("dbt_build", "cd dbt && dbt build --target dev --profiles-dir .")
    # Allowed to fail without blocking the data, like `continue-on-error` in the workflow:
    fit_score = task("fit_score", "jobradar fit-score --model s3", prod_only=True, retries=0)
    skills_index = task("skills_index", "jobradar skills-index --env dev", retries=0)
    rebuild = task(
        "rebuild_postings",
        "cd dbt && dbt build --target dev --profiles-dir . --select fct_postings+",
        trigger_rule="all_done",
    )
    freshness = task("freshness", "cd dbt && dbt source freshness --target dev --profiles-dir .")
    export = task("export_serving", "jobradar export-serving --env dev")
    triage = task("triage", "jobradar triage --env dev --dest local --max-jobs 2", retries=0)

    ingest >> lakehouse >> dbt_build >> [fit_score, skills_index] >> rebuild
    rebuild >> freshness >> export >> triage
