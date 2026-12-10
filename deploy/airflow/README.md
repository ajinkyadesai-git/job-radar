# Job Radar's daily pipeline on Airflow (local)

Production runs the daily pipeline on **GitHub Actions**, started on the minute by AWS
EventBridge (docs/runbook.md 8b): one pipeline, a fixed order, free, with logs and alerts. This
folder runs **the same steps as an Airflow DAG**, `dags/job_radar_daily.py`, to show what
changes when there are many pipelines: a scheduler, a UI with every run and task, retries with
exponential backoff, timeouts, a step allowed to fail without blocking the data, one run at a
time, and backfills by date. Every task calls the same `jobradar` command as the workflow, and
it only ever touches **dev**. CI loads the DAG and runs it end to end in plan mode on every
change (`.github/workflows/airflow.yml`).

```
ingest -> lakehouse -> dbt_build -> fit_score ----\
                                 -> skills_index --> rebuild_postings -> freshness
                                                   -> export_serving -> triage
```

| GitHub Actions (production) | Airflow (this folder) |
|---|---|
| `jobs` with `needs` | tasks with `>>` (a DAG) |
| `continue-on-error: true` | `trigger_rule="all_done"` on the next task |
| `concurrency` group | `max_active_runs=1` |
| gate job: skip if today already succeeded | one scheduled run per day; `catchup` |
| `jobradar ingest --load-date` by hand | `airflow backfill create` with `{{ ds }}` |
| run history in Actions, email on failure | the Airflow UI: grid, graph, logs, retries |

## Run it

Needs Docker Desktop.

```bash
cd ~/Projects/job-radar
docker compose -f deploy/airflow/docker-compose.yml up -d
```

Wait about a minute, then open http://localhost:8081 → **Dags** → **job_radar_daily**.

- **Plan mode (default, free):** ▶ Trigger. Each task prints the command it would run. The
  Graph view shows the order; click a task, then Logs.
- **Dev mode (uses Databricks compute and about a cent of Claude API):** start with Job Radar
  installed, then trigger with the param `mode` = `dev`:
  ```bash
  JOBRADAR_AIRFLOW_PIP="/opt/job-radar[dbt,ml,agent]" docker compose -f deploy/airflow/docker-compose.yml up -d
  ```
  Run dev mode after the day's production run, not before it: they share the Databricks
  Free Edition daily allowance.
- **Backfill (plan mode):**
  ```bash
  docker compose -f deploy/airflow/docker-compose.yml exec airflow \
    airflow backfill create --dag-id job_radar_daily --from-date 2026-12-01 --to-date 2026-12-03
  ```
  One run per date, each with its own `{{ ds }}`, e.g. `jobradar ingest --load-date 2026-12-02`.

Stop with `docker compose -f deploy/airflow/docker-compose.yml down`.

## What a run looks like

The Graph view: dbt_build fans out to fit_score and skills_index, which run in parallel and
join at rebuild_postings (trigger rule all_done).

![The job_radar_daily DAG](../../docs/images/airflow-graph.png)

A run in plan mode (Dec 9): all nine tasks green in 12 seconds. Mid-run, the grid shows the
order: the first three done, scoring running, the rest waiting.

![A finished run: graph, run details and task instances](../../docs/images/airflow-run.png)

![Mid-run: upstream tasks done, scoring running, downstream waiting](../../docs/images/airflow-run-in-progress.png)
