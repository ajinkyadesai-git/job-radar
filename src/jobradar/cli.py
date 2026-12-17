"""Command line entry point.

jobradar ingest                   # pull every enabled board, land raw JSON
jobradar ingest --only crusoe     # one or more company slugs
jobradar ingest --dest local      # write to ./data instead of S3
jobradar verify                   # check each board token responds (no writes)
jobradar dol-upload FILE.xlsx ...  # land DOL LCA disclosure files downloaded in a browser
jobradar discover FILE.csv         # which employers have a public Greenhouse or Ashby board
jobradar databricks-deploy         # create or update the daily Databricks job from its JSON spec
jobradar databricks-run            # start the daily job and wait for it to finish
jobradar fit-train                 # train the fit model on your labels and report precision/recall
jobradar fit-queue                 # pick the next postings to label (likely yes, unsure, random)
jobradar fit-score                 # score open jobs and upload the scores (only) to Databricks
jobradar fit-publish               # upload a skills-only model for the daily cloud job
jobradar fit-models                # registered model versions, scores and the champion
jobradar fit-rollback              # put the previous champion back in the daily cloud job
jobradar skills-index              # tag each open job with the skills it asks for (resume match)
jobradar export-serving            # publish the website's views from gold to S3 (once a day)
jobradar ask "QUESTION"            # ask the AI assistant; it answers with read-only SQL on gold
jobradar rag-index                 # (re)build the search index over open job descriptions
jobradar triage                    # today's newest jobs at my level: apply / maybe / skip
jobradar skills-profile            # print the skill names found in the resume (not the resume)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import date

from dotenv import load_dotenv

from jobradar.config import load_companies
from jobradar.ingest.boards import ADAPTERS, BoardContractError
from jobradar.ingest.http import PoliteClient
from jobradar.ingest.pipeline import run_ingest
from jobradar.ingest.storage import LocalStorage, S3Storage, Storage
from jobradar.settings import Settings, get_settings


def _store(settings: Settings) -> Storage:
    if settings.dest == "local":
        return LocalStorage(settings.local_root)
    if not settings.s3_bucket:
        sys.exit("JOBRADAR_S3_BUCKET is not set (or use --dest local)")
    return S3Storage(settings.s3_bucket, settings.s3_prefix, settings.aws_region)


def _client(settings: Settings) -> PoliteClient:
    return PoliteClient(
        settings.requests_per_second,
        settings.http_timeout_s,
        settings.max_retries,
        settings.user_agent,
    )


def cmd_ingest(args: argparse.Namespace, settings: Settings) -> int:
    companies = load_companies(args.companies or settings.companies_file).enabled(args.only)
    summary = run_ingest(
        companies,
        _client(settings),
        _store(settings),
        env=settings.env,
        load_date=date.fromisoformat(args.load_date) if args.load_date else None,
    )
    counts = dict(summary.counts)
    print(
        json.dumps(
            {"run_id": summary.run_id, "counts": counts, "run_log": summary.runlog_uri}, indent=2
        )
    )
    for r in summary.rows:
        if r.status == "failed":
            print(f"FAILED {r.source}/{r.company}: {r.error_type} {r.error}", file=sys.stderr)
    return ingest_exit_code(summary.rows)


MAX_FAILED_BOARD_SHARE = 0.10  # more than this many boards failing at once stops the run


def ingest_exit_code(rows) -> int:
    """0 when every board landed, or when only a few failed (a company that moved its board
    must not stop the other 70+). Silver never closes jobs from a board that failed, so their
    data is safe; the failures are flagged on the run page and in the watchdog email.
    1 when every board, or more than MAX_FAILED_BOARD_SHARE of them, failed: that's an outage."""
    failed = [r for r in rows if r.status == "failed"]
    if not failed:
        return 0
    if len(failed) > MAX_FAILED_BOARD_SHARE * len(rows):
        return 1
    for r in failed:  # a GitHub Actions warning shows on the run summary page
        print(f"::warning title=Board failed::{r.source}/{r.company}: {r.error_type}. "
              "Fix its board_token or set enabled: false in config/companies.yaml")  # fmt: skip
    return 0


def cmd_verify(args: argparse.Namespace, settings: Settings) -> int:
    companies = load_companies(args.companies or settings.companies_file).enabled(args.only)
    client = _client(settings)
    bad = 0
    print(f"{'company':<22}{'source':<12}{'status':<8}{'jobs':>6}  note")
    for c in companies:
        adapter = ADAPTERS[c.source]
        url, params = adapter.url(c)
        res = client.get(url, params=params)
        jobs, note = "-", ""
        if res.status == 200:
            try:
                n, new = adapter.validate(json.loads(res.body))
                jobs = str(n)
                note = f"new fields: {new}" if new else ""
                if n == 0:
                    note = "0 jobs: token may be wrong or board empty"
            except (ValueError, BoardContractError) as exc:
                note, bad = f"bad payload: {exc}", bad + 1
        else:
            bad += 1
            note = "board not found: check token or vendor" if res.status == 404 else ""
        print(f"{c.slug:<22}{c.source.value:<12}{res.status:<8}{jobs:>6}  {note}")
    return 0 if bad == 0 else 1


def cmd_dol_upload(args: argparse.Namespace, settings: Settings) -> int:
    from dataclasses import asdict

    from jobradar.ingest.dol import LcaFileError, upload_lca_file

    store = _store(settings)
    failed = 0
    for path in args.files:
        try:
            result = upload_lca_file(path, store)
            print(json.dumps(asdict(result)))
        except (LcaFileError, OSError) as exc:
            failed += 1
            print(f"FAILED {path}: {exc}", file=sys.stderr)
    return 1 if failed else 0


def cmd_discover(args: argparse.Namespace, settings: Settings) -> int:
    import csv
    from dataclasses import asdict

    from jobradar.ingest.discover import discover

    with open(args.file, newline="") as f:
        rows = [row for row in csv.DictReader(f) if row.get(args.column)]
    names = [row[args.column] for row in rows]
    # Optional "token" column: a board name to try first, when it can't be guessed.
    known = {r[args.column]: r["token"].strip() for r in rows if (r.get("token") or "").strip()}
    print(
        f"Probing {len(names)} employers on Greenhouse and Ashby (polite, about 1 request a second)"
    )
    hits = discover(_client(settings), names, known)
    fields = ["employer_name", "source", "token", "jobs", "board_company_name", "sample_title"]
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(asdict(h) for h in hits)
    print(f"{len(hits)} boards found; written to {args.out} for review")
    return 0


def _databricks():
    from jobradar.ops.databricks import DatabricksJobs

    host, token = os.environ.get("DATABRICKS_SERVER_HOSTNAME"), os.environ.get("DATABRICKS_TOKEN")
    if not host or not token:
        sys.exit("Set DATABRICKS_SERVER_HOSTNAME and DATABRICKS_TOKEN (in .env or the environment)")
    return DatabricksJobs(host, token)


def cmd_databricks_deploy(args: argparse.Namespace, settings: Settings) -> int:
    from pathlib import Path

    spec = json.loads(Path(args.spec).read_text())
    job_id, action = _databricks().deploy(spec)
    print(json.dumps({"job": spec["name"], "job_id": job_id, "action": action}))
    return 0


def _report_lockout(error: str) -> str | None:
    """When Databricks refuses to run, name the cause on the run page and record it in S3 so
    the watchdog email gives the right advice (daily limit: wait; paused: sign in)."""
    from jobradar.ops import lockout

    reason = lockout.classify(error)
    if reason is None:
        return None
    title = "Databricks daily limit" if reason == lockout.DAILY_LIMIT else "Databricks paused"
    host = os.environ.get("DATABRICKS_SERVER_HOSTNAME")
    print(f"::error title={title}::{lockout.advice(reason, host)}", flush=True)
    bucket = os.environ.get("JOBRADAR_S3_BUCKET")
    if bucket:
        try:
            import boto3

            lockout.record(boto3.client("s3"), bucket,
                           os.environ.get("JOBRADAR_S3_PREFIX", "prod"), reason, error)  # fmt: skip
        except Exception as exc:  # the alert is a nice-to-have; never hide the real error
            print(f"could not record the lockout reason: {exc}", file=sys.stderr)
    return reason


def cmd_databricks_run(args: argparse.Namespace, settings: Settings) -> int:
    from jobradar.ops.databricks import DatabricksError

    client = _databricks()
    try:
        job_id = client.find_job(args.job)
        if job_id is None:
            sys.exit(f"No Databricks job named {args.job!r}; run jobradar databricks-deploy first")
        params = dict(p.split("=", 1) for p in args.param)
        run_id = client.run_now(job_id, params)
    except DatabricksError as exc:
        _report_lockout(str(exc))
        raise
    print(json.dumps({"job": args.job, "run_id": run_id, "params": params}), flush=True)
    if args.no_wait:
        return 0
    try:
        result = client.wait(run_id, timeout_s=args.timeout)
    except DatabricksError as exc:
        print(f"FAILED {exc}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "run_id": run_id,
                "state": result.life_cycle_state,
                "result": result.result_state,
                "message": result.state_message,
                "url": result.run_page_url,
            }
        )
    )
    return 0 if result.ok else 1


def _read_resume(path: str) -> str:
    from pathlib import Path

    p = Path(path)
    if not p.exists():
        print(f"note: no resume at {path}; continuing without the resume (it stays local)")
        return ""
    return p.read_text(errors="ignore")


def cmd_fit_train(args: argparse.Namespace, settings: Settings) -> int:
    from datetime import date as _date

    from jobradar.fit.features import fetch_postings
    from jobradar.fit.labels import read_labels, time_split
    from jobradar.fit.model import resume_scores, save, train_and_evaluate

    labels = read_labels(args.labels)
    train, test = time_split(
        labels, _date.fromisoformat(args.test_from) if args.test_from else None
    )
    postings = fetch_postings(labels["posting_key"], env=args.env)
    data = labels.drop(columns=["role_family"], errors="ignore").merge(postings, on="posting_key")
    missing = len(labels) - len(data)
    if args.features == "resume":
        resume, skills = _read_resume(args.resume), ""
    else:  # skill names only: the model can then run in the daily cloud job
        resume, skills = "", _skills_text(args.resume)
    pipe, report = train_and_evaluate(
        data, train["posting_key"], test["posting_key"], resume_text=resume, skills_text=skills
    )
    out = save(pipe, report, args.out)
    m, b = report.model, report.baseline
    print(
        f"labels: {len(labels)} ({int(labels['y'].sum())} would apply); "
        f"not found in gold: {missing}"
    )
    print(
        f"train days {report.train_days} n={report.n_train}; "
        f"test days {report.test_days} n={report.n_test}"
    )
    print(f"{'':10}{'precision':>10}{'recall':>8}{'PR-AUC':>8}{'P@10':>7}")
    print(
        f"{'model':10}{m.precision:>10}{m.recall:>8}{str(m.pr_auc):>8}{str(m.precision_at_10):>7}"
    )
    print(f"{'baseline':10}{b.precision:>10}{b.recall:>8}{'-':>8}{'-':>7}")
    if resume or skills:
        rm = resume_scores(pipe, data)
        print(
            f"{args.features} match, average: would apply {rm[data['y'] == 1].mean():.3f}, "
            f"would skip {rm[data['y'] == 0].mean():.3f}"
        )
    print("pushes toward apply:", ", ".join(report.top_apply_terms[:10]))
    print("pushes toward skip: ", ", ".join(report.top_skip_terms[:10]))
    print(f"features: {args.features} ({'laptop only' if resume else 'safe for the cloud'})")
    print(f"saved {out}/fit_model.joblib and {out}/fit_report.json (git-ignored)")
    if not args.no_track:
        try:
            from jobradar.fit.tracking import labels_fingerprint, log_training
        except ImportError:
            print("not tracked: pip install -e '.[mlops]' to log runs in MLflow")
            return 0
        v = log_training(
            pipe,
            report,
            features=args.features,
            n_labels=len(labels),
            labels_sha=labels_fingerprint(args.labels),
        )
        print(
            f"MLflow: run {v.run_id[:8]}, registered job-radar-fit version {v.version} "
            f"({'cloud safe' if v.cloud_safe else 'laptop only'}); "
            f"publish it with jobradar fit-publish --version {v.version}"
        )
    return 0


def cmd_fit_queue(args: argparse.Namespace, settings: Settings) -> int:
    from datetime import date as _date
    from pathlib import Path

    import joblib

    from jobradar.fit.features import fetch_candidates
    from jobradar.fit.labels import read_labels
    from jobradar.fit.model import predict_proba
    from jobradar.fit.queue import SHEET_COLUMNS, build_queue, split_posting_key

    pipe = joblib.load(Path(args.model) / "fit_model.joblib")
    labeled = read_labels(args.labels)["posting_key"]
    cands = split_posting_key(fetch_candidates(env=args.env))
    today = _date.today()
    queue = build_queue(
        cands, predict_proba(pipe, cands), labeled, n=args.n, seed=today.toordinal()
    )
    out = Path(args.out or f"data/labels/queue_{today.isoformat()}.csv")
    out.parent.mkdir(parents=True, exist_ok=True)
    queue[SHEET_COLUMNS].to_csv(out, index=False, header=False, sep="\t")
    queue[["posting_key", "pick", "score"]].to_csv(out.with_suffix(".picks.csv"), index=False)
    counts = queue["pick"].value_counts().to_dict()
    print(
        f"{len(cands)} open candidates, {len(labeled)} already labeled; "
        f"picked {len(queue)}: {counts}"
    )
    print(f"wrote {out}: tab-separated, columns B to H, ready to paste into Daily Labels")
    return 0


MODEL_KEY = "ops/model/fit_model.joblib"  # under the prod prefix in the bucket


def _bucket(args: argparse.Namespace, settings: Settings) -> str:
    bucket = getattr(args, "bucket", None) or settings.s3_bucket
    if not bucket:
        sys.exit("set JOBRADAR_S3_BUCKET or pass --bucket")
    return bucket


def cmd_fit_publish(args: argparse.Namespace, settings: Settings) -> int:
    """Upload a registered model version for the daily cloud job and make it the champion.

    Refuses any model holding resume text. The uploaded file says which version it is, so the
    daily scores name the model that made them."""
    import io

    import boto3
    import joblib

    from jobradar.fit.model import holds_resume
    from jobradar.fit.tracking import MODEL_NAME, load, promote, resolve

    v = resolve(args.version)
    pipe = load(v)
    if not v.cloud_safe or holds_resume(pipe):
        sys.exit(f"version {v.version} contains resume text; publish a --features skills model")
    body = io.BytesIO()
    joblib.dump(pipe, body)
    key = f"prod/{MODEL_KEY}"
    boto3.client("s3", region_name=settings.aws_region).put_object(
        Bucket=_bucket(args, settings),
        Key=key,
        Body=body.getvalue(),
        Metadata={
            "n-labels": str(v.n_labels),
            "model-version": str(v.version),
            "mlflow-run-id": v.run_id,
        },
        ServerSideEncryption="AES256",
    )
    old = promote(v)
    print(f"published {MODEL_NAME} version {v.version} ({v.n_labels} labels) to s3://.../{key}")
    print(
        f"champion: version {v.version}"
        + (f" (was {old}; that one is now 'previous')" if old and old != v.version else "")
    )
    return 0


def cmd_fit_rollback(args: argparse.Namespace, settings: Settings) -> int:
    """Republish the previous champion. Its alias swaps with the current one, so running it
    again rolls forward. No retraining: the registered version is shipped exactly as it was."""
    from mlflow.exceptions import MlflowException

    from jobradar.fit.tracking import PREVIOUS, resolve

    try:
        resolve(PREVIOUS)
    except MlflowException:
        sys.exit("no previous champion to roll back to (only one version has been published)")
    args.version = PREVIOUS
    return cmd_fit_publish(args, settings)


def cmd_fit_models(args: argparse.Namespace, settings: Settings) -> int:
    from jobradar.fit.tracking import versions

    rows = versions()
    if not rows:
        print("no registered versions yet: run jobradar fit-train")
        return 0
    print(
        f"{'version':>7}  {'aliases':<18}{'cloud':<7}{'labels':>6}  "
        f"{'PR-AUC':>6}  {'P@10':>5}  test day"
    )
    for v in rows:
        pr = v.metrics.get("model_pr_auc")
        p10 = v.metrics.get("model_precision_at_10")
        print(
            f"{v.version:>7}  {','.join(v.aliases) or '-':<18}{'yes' if v.cloud_safe else 'no':<7}"
            f"{v.n_labels:>6}  {'-' if pr is None else f'{pr:.3f}':>6}  "
            f"{'-' if p10 is None else f'{p10:.1f}':>5}  {v.test_days}"
        )
    return 0


def cmd_fit_score(args: argparse.Namespace, settings: Settings) -> int:
    import tempfile
    from pathlib import Path

    import joblib

    from jobradar.fit.features import _connect, fetch_candidates
    from jobradar.fit.labels import read_labels
    from jobradar.fit.model import holds_resume, predict_proba
    from jobradar.fit.scores import SCORES_TABLE, model_version, upload_scores

    if args.model == "s3":  # the daily cloud job: the model published by fit-publish
        import boto3

        obj = boto3.client("s3", region_name=settings.aws_region).get_object(
            Bucket=_bucket(args, settings), Key=f"prod/{MODEL_KEY}"
        )
        model_file = Path(tempfile.mkdtemp()) / "fit_model.joblib"
        model_file.write_bytes(obj["Body"].read())
        meta = obj.get("Metadata", {})
        n_labels = int(meta.get("n-labels", "0"))
        registered = meta.get("model-version")
    else:
        model_file = Path(args.model) / "fit_model.joblib"
        n_labels = len(read_labels(args.labels))
        registered = None
    pipe = joblib.load(model_file)
    if args.model == "s3" and holds_resume(pipe):
        sys.exit("refusing to score in the cloud with a model that contains resume text")
    version = model_version(model_file, n_labels, registered)
    conn = _connect()
    try:
        cands = fetch_candidates(env="prod", connection=conn)
        scores = predict_proba(pipe, cands)
        n = upload_scores(conn, list(cands["posting_key"]), list(scores), version)
    finally:
        conn.close()
    top = cands.assign(score=scores).nlargest(5, "score")
    print(f"scored {n} open jobs with model {version}; uploaded to {SCORES_TABLE}")
    for _, r in top.iterrows():
        print(f"  {r['score']:.2f}  {r['company']}: {r['title']}")
    if args.model == "s3":
        _drift(args, settings, pipe, cands, scores, version)
    return 0


def _drift(args, settings, pipe, cands, scores, version: str) -> None:
    """Compare today's scored jobs with the champion's first day (jobradar.fit.drift).
    Never fails the run: drift is a signal for me, not a reason to stop the data."""
    from datetime import UTC, datetime

    from jobradar.fit import drift
    from jobradar.fit.model import resume_scores
    from jobradar.ingest.storage import S3Storage

    try:
        storage = S3Storage(_bucket(args, settings), "prod", settings.aws_region)
        run_date = datetime.now(UTC).date().isoformat()
        report = drift.check(storage, cands, scores, resume_scores(pipe, cands), version, run_date)
    except Exception as e:  # noqa: BLE001
        print(f"drift check skipped: {e}")
        return
    if report is None:
        print(f"drift: first day for model {version}; today's jobs are its reference")
        return
    line = drift.summary(report)
    print(line)
    if report["level"] == "significant":
        print(f"::warning title=Model drift::{line}")


def cmd_skills_index(args: argparse.Namespace, settings: Settings) -> int:
    from jobradar.fit.features import _connect
    from jobradar.fit.skills_index import (
        SKILLS_TABLE,
        fetch_open_postings,
        index_rows,
        upload_skills,
    )

    conn = _connect()
    try:
        rows = index_rows(fetch_open_postings(conn, env=args.env))
        n = upload_skills(conn, rows)
    finally:
        conn.close()
    with_skills = sum(1 for _, _, k in rows if k)
    print(f"indexed {n} open US jobs ({with_skills} name at least one skill) into {SKILLS_TABLE}")
    return 0


def cmd_export_serving(args: argparse.Namespace, settings: Settings) -> int:
    """Run the website's queries once on the warehouse and publish the answers to S3, so the
    API reads a file instead of waking Databricks on every visit (see jobradar.serving)."""
    import boto3

    from jobradar.agent.sql_guard import check
    from jobradar.agent.tools import DatabricksRunner
    from jobradar.serving import build_snapshot, publish

    runner = DatabricksRunner(env=args.env)
    snap = build_snapshot(lambda sql, n: runner.run(check(sql, env=args.env, max_rows=n).sql))
    prefix = settings.s3_prefix or args.env
    keys = publish(snap, boto3.client("s3", region_name=settings.aws_region),
                   _bucket(args, settings), prefix)  # fmt: skip
    print(
        f"published serving snapshot (data as of {snap['as_of']}): {len(snap['today'])} Today "
        f"jobs, {len(snap['employers'])} employers, {len(snap['match_pool'])} match-pool jobs "
        f"-> {', '.join(keys)}"
    )
    return 0


def cmd_rag_index(args: argparse.Namespace, settings: Settings) -> int:
    import time

    from jobradar.rag.index import FastEmbedder, build_index, fetch_open_postings

    started = time.time()
    postings = fetch_open_postings(env=args.env)
    print(
        f"{len(postings)} open US postings at sponsors; embedding (first run downloads the model)"
    )

    def progress(done: int, total: int) -> None:
        rate = done / max(time.time() - started, 1)
        left = (total - done) / max(rate, 1e-9)
        print(f"  embedded {done}/{total} new passages, about {left / 60:.0f} min left", flush=True)

    info = build_index(postings, FastEmbedder(), progress=progress)
    print(
        f"indexed {info['chunks']} passages from {info['postings']} postings "
        f"({info['embedded']} embedded, {info['reused']} reused) with {info['model']} "
        f"in {time.time() - started:.0f}s; saved data/rag/ (git-ignored)"
    )
    return 0


def _searcher():
    from pathlib import Path

    if not Path("data/rag/index.faiss").exists():
        print("note: no search index yet (run jobradar rag-index); answering with SQL only")
        return None
    from jobradar.rag.index import FastEmbedder, SearchIndex

    return SearchIndex(FastEmbedder())


def cmd_ask(args: argparse.Namespace, settings: Settings) -> int:
    from jobradar.agent.assistant import DEFAULT_MODEL, ask, save_trace
    from jobradar.agent.providers import default_model, make_client
    from jobradar.agent.tools import DatabricksRunner

    client = make_client(args.provider)
    model = args.model or default_model(args.provider, DEFAULT_MODEL)
    runner = DatabricksRunner(env=args.env)
    try:
        kwargs = {"model": model}
        result = ask(
            args.question,
            client,
            runner,
            env=args.env,
            searcher=_searcher(),
            resume_text=_read_resume(args.resume) or None,
            **kwargs,
        )
    finally:
        runner.close()
    print(result.answer)
    print("\n---")
    for i, q in enumerate(result.queries, 1):
        print(f"query {i}: {q['detail']}")
        if args.show_sql:
            print("  " + q["sql"].replace("\n", "\n  "))
    print(
        f"{result.model}: {len(result.queries)} queries, {result.input_tokens} input + "
        f"{result.output_tokens} output tokens, {result.seconds}s"
        + (" (stopped at step limit)" if result.stopped_early else "")
        + (f", stop: {result.stop_reason}" if result.stop_reason not in ("end_turn", "") else "")
    )
    print(f"trace: {save_trace(result)}")
    return 0


def cmd_eval(args: argparse.Namespace, settings: Settings) -> int:
    from jobradar.agent.tools import DatabricksRunner
    from jobradar.evals.runner import load_questions, run_evals, truth

    questions = load_questions(only=args.only, skip=args.skip)
    if not questions:
        sys.exit(f"no questions match --only {args.only!r}")
    if args.regrade:
        from pathlib import Path

        from jobradar.evals.runner import regrade

        outcomes, md = regrade(Path(args.regrade), questions)
        print(md.read_text())
        print(f"re-graded {len(outcomes)} saved answers with the current checks (no API calls)")
        return 0
    runner = DatabricksRunner(env=args.env)
    try:
        if args.truth_only:
            bad = 0
            for q in questions:
                rows, error = truth(q, runner, args.env)
                if error:
                    bad += 1
                    print(f"{q.id} ERROR {error}")
                elif rows is not None:
                    shown = [r[0] if len(r) == 1 else list(r) for r in rows[:5]]
                    more = f" (+{len(rows) - 5} more)" if len(rows) > 5 else ""
                    print(f"{q.id} {len(rows)} rows: {shown}{more}")
            print(f"\n{len(questions)} questions, {bad} truth errors (no API calls made)")
            return 1 if bad else 0

        from jobradar.agent.assistant import DEFAULT_MODEL, ask
        from jobradar.agent.providers import default_model, make_client

        client = make_client(args.provider)
        model = args.model or default_model(args.provider, DEFAULT_MODEL)
        schema = runner.describe()
        searcher, resume = _searcher(), _read_resume(args.resume) or None

        def ask_fn(question: str):
            return ask(
                question, client, runner, env=args.env, model=model, schema_text=schema,
                searcher=searcher, resume_text=resume,
            )  # fmt: skip

        print(f"asking {len(questions)} questions with {model} on {args.provider}…")
        outcomes, md = run_evals(questions, ask_fn, runner, args.env, f"{args.provider}:{model}")
    finally:
        runner.close()
    print("\n" + md.read_text())
    print(f"scores: {md}  (also evals/results/latest.md); full answers: {md.with_suffix('.jsonl')}")
    failed = [o.id for o in outcomes if not o.passed]
    if args.strict and failed:
        print(f"--strict: {len(failed)} question(s) failed: {', '.join(failed)}")
        return 1
    passed = len(outcomes) - len(failed)
    if args.min_pass is not None and passed < args.min_pass:
        print(f"--min-pass: {passed} passed, below the bar of {args.min_pass}")
        return 1
    return 0


def cmd_eval_compare(args: argparse.Namespace, settings: Settings) -> int:
    from pathlib import Path

    from jobradar.evals.compare import compare_runs

    text = compare_runs(Path(args.runs[0]), Path(args.runs[1]))
    Path(args.out).write_text(text)
    print(text)
    print(f"saved: {args.out}")
    return 0


def cmd_fit(args: argparse.Namespace, settings: Settings) -> int:
    """The job-fit agent on the laptop: a local resume variant against one posting."""
    import json

    from jobradar.agent import fit_agent
    from jobradar.agent.job_tools import MY_YEARS
    from jobradar.agent.providers import make_client
    from jobradar.agent.tools import DatabricksRunner

    text = fit_agent.get_resume(args.variant)
    if not text:
        sys.exit(f"no resume: put it at config/resumes/{args.variant}.txt (git-ignored)")
    profile = fit_agent.Profile.from_text(text, years=args.years or MY_YEARS)
    key = args.posting if fit_agent.POSTING_KEY.match(args.posting) else None
    runner = DatabricksRunner(env=args.env) if key else None
    try:
        r = fit_agent.run(
            args.posting, make_client("anthropic"), runner, profile, env=args.env,
            model=args.model or ROUTER_MODEL_DEFAULT, posting_key=key,
            pasted_text=None if key else args.posting, owner=True,
        )  # fmt: skip
    finally:
        if runner is not None:
            runner.close()
    print(json.dumps(r.fit, indent=2, default=str) if args.json and r.fit else r.answer)
    return 0


def cmd_eval_agents(args: argparse.Namespace, settings: Settings) -> int:
    from jobradar.agent.providers import make_client
    from jobradar.evals.agents import report, run_fit, run_router, save

    client = make_client("anthropic")
    model = args.model or ROUTER_MODEL_DEFAULT
    sets = {s.strip() for s in (args.only or "router,fit").split(",")}
    scores = []
    if "router" in sets:
        scores.append(run_router(client, model))
    if "fit" in sets:
        scores.append(run_fit(client, model))
    md, ok = report(scores, model)
    print(md)
    print(f"saved: {save(md)}")
    return 0 if ok or not args.strict else 1


ROUTER_MODEL_DEFAULT = "claude-haiku-5-5"


def _skills_text(resume_path: str) -> str:
    """Skill names only: from JOBRADAR_SKILLS (the cloud run) or found in the local resume."""
    from jobradar.agent.skills import find_skills, profile_text

    if os.environ.get("JOBRADAR_SKILLS", "").strip():
        return os.environ["JOBRADAR_SKILLS"]
    return profile_text(find_skills(_read_resume(resume_path) or "", implied=True))


def cmd_skills_profile(args: argparse.Namespace, settings: Settings) -> int:
    text = _skills_text(args.resume)
    if not text:
        sys.exit(f"no skills found (is there a resume at {args.resume}?)")
    print(text)
    return 0


def cmd_triage(args: argparse.Namespace, settings: Settings) -> int:
    from jobradar.agent.providers import make_client
    from jobradar.agent.tools import DatabricksRunner
    from jobradar.ops.triage import DEFAULT_MODEL, Limits, publish, run_triage

    skills = _skills_text(args.resume)
    if not skills:
        sys.exit("no skills: set JOBRADAR_SKILLS or put a resume at data/resume/resume.txt")
    limits = Limits(max_jobs=args.max_jobs, max_cost_usd=args.max_cost)
    runner = DatabricksRunner(env=args.env)
    try:
        run = run_triage(
            runner, make_client("anthropic"), skills, env=args.env,
            model=args.model or DEFAULT_MODEL, limits=limits,
        )  # fmt: skip
    finally:
        runner.close()
    storage = sns = None
    if args.dest == "s3":
        import boto3

        from jobradar.ops.triage import drift_note

        storage = _store(settings)
        sns = boto3.client("sns", region_name=settings.aws_region)
        try:
            run.drift_note = drift_note(storage, run.run_date)
        except Exception as e:  # noqa: BLE001
            print(f"drift note skipped: {e}")
    folder = publish(
        run, args.out, storage=storage, sns=sns,
        topic_arn=os.environ.get("JOBRADAR_DIGEST_TOPIC_ARN") if args.email else None,
    )  # fmt: skip
    print((folder / "digest.md").read_text())
    print(f"saved: {folder}")
    failed = run.count("not triaged")
    return 1 if run.jobs and failed == len(run.jobs) else 0


def cmd_mcp(args: argparse.Namespace, settings: Settings) -> int:
    from jobradar.mcp_server import run_stdio

    run_stdio(args.dir, env=args.env)
    return 0


def cmd_stream_poll(args: argparse.Namespace, settings: Settings) -> int:
    """Check the tier A boards and send each change to Kafka (streaming/README.md)."""
    from jobradar.stream.poller import (
        JsonState,
        KafkaSink,
        PrintSink,
        fetch_board,
        poll_once,
        run_forever,
    )  # fmt: skip

    companies = [c for c in load_companies(settings.companies_file).enabled() if c.tier == "A"]
    if not companies:
        sys.exit("No tier A companies in the company list: mark some with `tier: A`.")
    client = PoliteClient(requests_per_second=1.0, user_agent=settings.user_agent)
    state = JsonState(args.state)
    sink = PrintSink() if args.dry_run else KafkaSink(args.bootstrap)
    fetch = lambda c: fetch_board(client, c)  # noqa: E731
    print(f"Watching {len(companies)} companies: {', '.join(c.name for c in companies)}")
    if args.once:
        r = poll_once(companies, state, sink, fetch)
        print(f"{len(r.events)} event(s); first check (remembered, not reported): "
              f"{', '.join(r.seeded) or 'none'}; failed: {r.failed or 'none'}")  # fmt: skip
        return 0
    run_forever(companies, state, sink, fetch, every_s=args.every)
    return 0


def cmd_stream_delta(args: argparse.Namespace, settings: Settings) -> int:
    """Spark Structured Streaming: Kafka job-postings -> Delta (streaming/README.md)."""
    import contextlib

    from jobradar.stream import delta_sink

    if args.show:
        delta_sink.show(args.path)
        return 0
    query = delta_sink.run(args.path, args.bootstrap, available_now=args.available_now)
    print(f"Streaming job-postings into Delta at {args.path} (Ctrl+C to stop)...")
    with contextlib.suppress(KeyboardInterrupt):
        query.awaitTermination()
    query.stop()
    return 0


def cmd_stream_alerts(args: argparse.Namespace, settings: Settings) -> int:
    """Read Kafka in the "alerts" consumer group and alert on new jobs that fit."""
    import contextlib

    from jobradar.stream.alerts import SeenIds, run

    print("Waiting for new postings (Ctrl+C to stop)...")
    with contextlib.suppress(KeyboardInterrupt):
        run(SeenIds(args.seen), bootstrap=args.bootstrap)
    return 0


def cmd_serve(args: argparse.Namespace, settings: Settings) -> int:
    import uvicorn

    if not os.environ.get("JOBRADAR_API_KEY"):
        print("note: JOBRADAR_API_KEY is not set, so only /health will answer")
    uvicorn.run("jobradar.api.app:app", host=args.host, port=args.port, reload=args.reload)
    return 0


def main(argv: list[str] | None = None) -> int:
    # Export .env into the process so libraries such as boto3 see AWS_PROFILE too.
    load_dotenv()
    parser = argparse.ArgumentParser(prog="jobradar")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("ingest", "verify"):
        p = sub.add_parser(name)
        p.add_argument("--companies", help="path to companies.yaml")
        p.add_argument("--only", nargs="+", metavar="SLUG", help="limit to these company slugs")
        if name == "ingest":
            p.add_argument("--dest", choices=["s3", "local"])
            p.add_argument("--load-date", help="override load date, YYYY-MM-DD (backfills)")
    dol = sub.add_parser("dol-upload", help="land DOL LCA disclosure .xlsx files")
    dol.add_argument("files", nargs="+", help="LCA_Disclosure_Data_FY2026_Q3.xlsx and so on")
    dol.add_argument("--dest", choices=["s3", "local"])
    disc = sub.add_parser("discover", help="find public job boards for a list of employers")
    disc.add_argument("file", help="CSV with an employer_name column, e.g. a DOL query export")
    disc.add_argument("--column", default="employer_name")
    disc.add_argument("--out", default="data/discovered_boards.csv")
    dep = sub.add_parser("databricks-deploy", help="create or update the Databricks job")
    dep.add_argument("spec", nargs="?", default="infra/databricks/daily_job.json")
    run = sub.add_parser("databricks-run", help="start a Databricks job and wait for it")
    run.add_argument("--job", default="job-radar-daily")
    run.add_argument("--param", action="append", default=[], metavar="KEY=VALUE")
    run.add_argument("--timeout", type=float, default=3600, help="seconds to wait")
    run.add_argument("--no-wait", action="store_true")
    fit = sub.add_parser("fit-train", help="train the fit model on your labels")
    fit.add_argument("--labels", default="data/labels/daily_labels.csv")
    fit.add_argument("--out", default="data/model")
    fit.add_argument("--env", choices=["dev", "prod"], default="prod", help="gold to read")
    fit.add_argument("--test-from", help="first labeling day to hold out (default: the last)")
    fit.add_argument("--resume", default="data/resume/resume.txt", help="plain-text resume")
    fit.add_argument(
        "--features",
        choices=["skills", "resume"],
        default="skills",
        help="skills: skill names only, safe to publish to the cloud (default); "
        "resume: resume similarity, laptop only",
    )
    fit.add_argument("--no-track", action="store_true", help="don't log the run in MLflow")
    fq = sub.add_parser("fit-queue", help="pick the next postings to label")
    fq.add_argument("--labels", default="data/labels/daily_labels.csv")
    fq.add_argument("--model", default="data/model")
    fq.add_argument("--env", choices=["dev", "prod"], default="prod")
    fq.add_argument("-n", type=int, default=40, help="how many postings")
    fq.add_argument("--out", help="default data/labels/queue_<today>.csv")
    fs = sub.add_parser("fit-score", help="score open jobs and upload the scores")
    fs.add_argument("--labels", default="data/labels/daily_labels.csv")
    fs.add_argument("--model", default="data/model", help="a folder, or 's3' (cloud job)")
    fs.add_argument("--bucket", help="default JOBRADAR_S3_BUCKET")
    si = sub.add_parser("skills-index", help="tag each open job with the skills it asks for")
    si.add_argument("--env", choices=["dev", "prod"], default="prod")
    xs = sub.add_parser("export-serving", help="publish the website's views from gold to S3")
    xs.add_argument("--env", default="prod", choices=["prod", "dev"])
    xs.add_argument("--bucket", help="defaults to JOBRADAR_S3_BUCKET")
    fp = sub.add_parser("fit-publish", help="upload the trained model for the daily cloud job")
    fp.add_argument(
        "--version", default="latest", help="a version number, latest, champion or previous"
    )
    fp.add_argument("--bucket", help="default JOBRADAR_S3_BUCKET")
    sub.add_parser("fit-models", help="list registered fit model versions and the champion")
    rb = sub.add_parser("fit-rollback", help="republish the previous champion fit model")
    rb.add_argument("--bucket", help="default JOBRADAR_S3_BUCKET")
    ri = sub.add_parser("rag-index", help="build the search index over job descriptions")
    ri.add_argument("--env", choices=["dev", "prod"], default="prod")
    fa = sub.add_parser("fit", help="job-fit verdict: a local resume variant vs one posting")
    fa.add_argument("posting", help="a posting key (greenhouse:123) or the posting text")
    fa.add_argument("--variant", default="resume", help="config/resumes/<variant>.txt")
    fa.add_argument("--years", type=int, help="your years of experience")
    fa.add_argument("--model", help="Claude model id (default Haiku)")
    fa.add_argument("--json", action="store_true", help="print the JSON result")
    fa.add_argument("--env", choices=["dev", "prod"], default="prod")
    ak = sub.add_parser("ask", help="ask the AI assistant a question")
    ak.add_argument("question")
    ak.add_argument("--env", choices=["dev", "prod"], default="prod")
    ak.add_argument("--model", help="Claude model id (default: JOBRADAR_AGENT_MODEL or Sonnet)")
    ak.add_argument("--show-sql", action="store_true", help="print each query")
    ak.add_argument("--provider", choices=["anthropic", "bedrock"], default="anthropic")
    ak.add_argument(
        "--resume",
        default="data/resume/resume.txt",
        help="plain-text resume for the resume_fit tool (read locally, never uploaded)",
    )
    ev = sub.add_parser("eval", help="run the eval questions and score the assistant")
    ev.add_argument("--only", help="categories or IDs, comma-separated (e.g. Safety or C01,X02)")
    ev.add_argument("--truth-only", action="store_true", help="check the Expected SQL only")
    ev.add_argument("--regrade", metavar="RUN_JSONL", help="re-grade a saved run (no API calls)")
    ev.add_argument("--env", choices=["dev", "prod"], default="prod")
    ev.add_argument("--model", help="Claude model id (default: JOBRADAR_AGENT_MODEL or Sonnet)")
    ev.add_argument("--resume", default="data/resume/resume.txt", help="plain-text resume")
    ev.add_argument("--strict", action="store_true", help="exit 1 if any question fails (CI)")
    ev.add_argument("--skip", help="categories or IDs to leave out, comma-separated")
    ev.add_argument("--min-pass", type=int, help="exit 1 if fewer questions pass (CI bar)")
    ev.add_argument("--provider", choices=["anthropic", "bedrock"], default="anthropic")
    ea = sub.add_parser("eval-agents", help="score the router and the job-fit agent")
    ea.add_argument("--only", help="router, fit, or both (default)")
    ea.add_argument("--model", help="Claude model id (default Haiku)")
    ea.add_argument("--strict", action="store_true", help="exit 1 if a target is missed (CI)")
    ec = sub.add_parser("eval-compare", help="compare two eval runs side by side (no API calls)")
    ec.add_argument("runs", nargs=2, help="two evals/results/<run>.jsonl files")
    ec.add_argument("--out", default="evals/results/model-comparison.md")
    mc = sub.add_parser("mcp", help="run the MCP server over stdio (for Claude Desktop)")
    mc.add_argument("--dir", default=".", help="the job-radar folder (for .env and data/)")
    mc.add_argument("--env", choices=["dev", "prod"], default="prod")
    tr = sub.add_parser("triage", help="today's newest jobs at my level: apply / maybe / skip")
    tr.add_argument("--env", choices=["dev", "prod"], default="prod")
    tr.add_argument("--model", help="default JOBRADAR_TRIAGE_MODEL or Haiku")
    tr.add_argument("--max-jobs", type=int, default=10)
    tr.add_argument("--max-cost", type=float, default=0.05, help="dollar cap for the run")
    tr.add_argument("--dest", choices=["s3", "local"], default="local")
    tr.add_argument("--out", default="data/triage", help="local folder for digest and traces")
    tr.add_argument("--email", action="store_true", help="email the digest (needs --dest s3)")
    tr.add_argument("--resume", default="data/resume/resume.txt", help="used only for skill names")
    sp = sub.add_parser("skills-profile", help="print the skill names found in the resume")
    sp.add_argument("--resume", default="data/resume/resume.txt")
    sp_poll = sub.add_parser("stream-poll", help="check tier A boards; send changes to Kafka")
    sp_poll.add_argument("--once", action="store_true", help="one check, then exit")
    sp_poll.add_argument("--every", type=int, default=900, help="seconds between checks")
    sp_poll.add_argument("--dry-run", action="store_true", help="print events, no Kafka")
    sp_poll.add_argument("--state", default="data/stream/poller_state.json")
    sp_poll.add_argument("--bootstrap", default="localhost:19092")
    sp_delta = sub.add_parser("stream-delta", help="Spark: stream Kafka events into Delta tables")
    sp_delta.add_argument("--path", default="data/stream/delta", help="where the Delta tables live")
    sp_delta.add_argument("--bootstrap", default="localhost:19092")
    sp_delta.add_argument("--available-now", action="store_true",
                          help="process what's in the topic, then stop")  # fmt: skip
    sp_delta.add_argument("--show", action="store_true", help="print what the tables hold")
    sp_alerts = sub.add_parser("stream-alerts", help="read Kafka; alert on new jobs that fit")
    sp_alerts.add_argument("--seen", default="data/stream/alerted_ids.json")
    sp_alerts.add_argument("--bootstrap", default="localhost:19092")

    sv = sub.add_parser("serve", help="run the API locally (FastAPI on uvicorn)")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8000)
    sv.add_argument("--reload", action="store_true", help="restart when code changes")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    if not args.verbose:  # these clients log every HTTP call at INFO
        for noisy in ("databricks", "httpx", "httpx2", "anthropic"):
            logging.getLogger(noisy).setLevel(logging.WARNING)
    overrides = {"dest": args.dest} if getattr(args, "dest", None) else {}
    settings = get_settings(**overrides)
    commands = {
        "ingest": cmd_ingest,
        "verify": cmd_verify,
        "dol-upload": cmd_dol_upload,
        "discover": cmd_discover,
        "databricks-deploy": cmd_databricks_deploy,
        "databricks-run": cmd_databricks_run,
        "fit-train": cmd_fit_train,
        "fit-queue": cmd_fit_queue,
        "fit-score": cmd_fit_score,
        "fit-publish": cmd_fit_publish,
        "fit-models": cmd_fit_models,
        "fit-rollback": cmd_fit_rollback,
        "skills-index": cmd_skills_index,
        "export-serving": cmd_export_serving,
        "ask": cmd_ask,
        "fit": cmd_fit,
        "rag-index": cmd_rag_index,
        "eval": cmd_eval,
        "eval-compare": cmd_eval_compare,
        "eval-agents": cmd_eval_agents,
        "serve": cmd_serve,
        "stream-poll": cmd_stream_poll,
        "stream-alerts": cmd_stream_alerts,
        "stream-delta": cmd_stream_delta,
        "mcp": cmd_mcp,
        "triage": cmd_triage,
        "skills-profile": cmd_skills_profile,
    }
    return commands[args.cmd](args, settings)


if __name__ == "__main__":
    raise SystemExit(main())
