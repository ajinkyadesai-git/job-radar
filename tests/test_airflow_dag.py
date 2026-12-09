"""The Airflow DAG mirrors the daily workflow: same steps and order, dev only, safe defaults.
Skipped where Airflow isn't installed; CI runs the DAG in the real image (airflow.yml)."""

from pathlib import Path

import pytest

pytest.importorskip("airflow")

from jinja2 import Template  # noqa: E402

DAGS = Path(__file__).resolve().parents[1] / "deploy" / "airflow" / "dags"


@pytest.fixture(scope="module")
def dag():
    from airflow.models import DagBag

    bag = DagBag(dag_folder=str(DAGS), include_examples=False)
    assert bag.import_errors == {}
    return bag.get_dag("job_radar_daily")


def render(task, mode):
    return Template(task.bash_command).render(params={"mode": mode}, ds="2026-12-02")


def test_same_steps_in_the_same_order_as_the_workflow(dag):
    order = {t.task_id: {d.task_id for d in t.downstream_list} for t in dag.tasks}
    assert order["ingest"] == {"lakehouse"} and order["lakehouse"] == {"dbt_build"}
    assert order["dbt_build"] == {"fit_score", "skills_index"}
    assert order["fit_score"] == order["skills_index"] == {"rebuild_postings"}
    assert order["rebuild_postings"] == {"freshness"} and order["export_serving"] == {"triage"}


def test_scoring_may_fail_without_blocking_the_data(dag):
    assert dag.get_task("rebuild_postings").trigger_rule == "all_done"
    assert dag.get_task("ingest").retries == 2 and dag.get_task("fit_score").retries == 0
    assert dag.max_active_runs == 1 and dag.catchup is False


def test_plan_mode_prints_and_dev_mode_never_touches_prod(dag):
    for t in dag.tasks:
        assert render(t, "plan").startswith("echo 'plan: would run:")
        dev = render(t, "dev")
        assert "--env prod" not in dev and "--target prod" not in dev
        assert t.env["JOBRADAR_ENV"] == "dev" and t.env["JOBRADAR_S3_PREFIX"] == "dev"
    assert render(dag.get_task("ingest"), "dev") == "jobradar ingest --load-date 2026-12-02"
    assert "exit 99" in render(dag.get_task("fit_score"), "dev")  # prod-only: skipped in dev
