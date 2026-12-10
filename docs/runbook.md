# Job Radar runbook

What to do when something breaks. Each entry: how you find out, how to check, how to fix.
Every case here has actually happened in this project, except where marked.

All commands run from `~/Projects/job-radar` in the `jobradar` conda environment
(`conda activate jobradar`). AWS commands use `--profile jobradar-admin --region us-west-2`.

## Where things run

| Piece | Where | Schedule |
|---|---|---|
| Daily data run: ingest → Databricks → dbt build → fit scores → rebuild postings → freshness | GitHub Actions `daily.yml` | due 14:17 UTC; GitHub often starts it 5–9 hours late |
| Watchdog: did yesterday's (UTC) run happen, is the data fresh | Lambda `job-radar-watchdog` | 03:47 UTC (7:47 pm PST / 8:47 pm PDT) |
| API | Lambda `job-radar-api`, function URL (`terraform -chdir=infra/terraform output api_url`) | on request |
| Deploy: build image → Lambda → `/health` → roll back on failure | GitHub Actions `deploy.yml` | every merge to `main` that touches the API |
| Alerts | SNS topic `job-radar-alerts` → email | when the watchdog finds a problem or a Lambda keeps erroring |
| Triage digest: today's picks, apply / maybe / skip | `triage` job in `daily.yml` → SNS topic `job-radar-digest` → email | right after a green daily run |

## 1. Email: "No ingest run today" (GitHub skipped the schedule)

GitHub sometimes skips scheduled runs when it is busy (happened Nov 11). Nothing failed;
nothing ran.

```bash
gh run list --workflow daily --limit 3          # confirm there is no run today
gh workflow run daily                            # start it by hand
gh run watch $(gh run list --workflow daily --limit 1 --json databaseId -q '.[0].databaseId')
```

Then rerun the watchdog check (see 6) and expect `"problems": []`.

## 2. Email: "Gold data is stale" or the daily run is red

The run happened but a later step failed: the Databricks job, `dbt build` (a data test
failed) or `dbt source freshness`.

```bash
gh run list --workflow daily --limit 1
gh run view <run-id> --log-failed | tail -60
```

- A dbt test failed: read which test and which rows; the data changed shape, or a rule needs
  updating. Fix in a PR; `dbt-ci` runs the same tests before merge.
- Databricks job failed: open the run link printed in the log; most often a cluster or token
  problem. Rerun with `gh workflow run daily` once fixed.
- Ingest step failed with an AWS error: see 7.

## 3. A deploy failed, or rolled back

`deploy.yml` checks `/health` 5 times after updating Lambda; if it never returns 200 it puts
the previous image back and the run goes red. The API keeps serving the old version.

```bash
gh run view <run-id> --log-failed | tail -40
API=$(terraform -chdir=infra/terraform output -raw api_url); curl -s "${API}health"
aws lambda get-function --function-name job-radar-api --profile jobradar-admin \
  --region us-west-2 --query Code.ImageUri --output text | sed 's/.*://'   # running image tag
```

Find the cause in the Lambda logs (CloudWatch log group `/aws/lambda/job-radar-api`), fix in a
PR, merge; the next deploy ships it. To redeploy the same commit: `gh run rerun <run-id>`.

## 4. Deploy or daily run: "Not authorized to perform sts:AssumeRoleWithWebIdentity"

GitHub's OIDC pass did not match the AWS role's trust rule (happened on the first deploy:
this repo uses GitHub's immutable subject with owner and repo IDs).

```bash
gh api repos/ajinkyadesai-git/job-radar/actions/oidc/customization/sub   # what GitHub sends
aws cloudtrail lookup-events --profile jobradar-admin --region us-west-2 \
  --lookup-attributes AttributeKey=EventName,AttributeValue=AssumeRoleWithWebIdentity \
  --max-results 3 --query 'Events[].CloudTrailEvent' --output json      # what AWS saw
```

Fix `github_sub_prefix` in `infra/terraform/variables.tf`, `terraform plan` (expect only the
trust policy to change), `apply`, then `gh run rerun <run-id>`.

## 5. CI is red on a PR but tests pass on the laptop

- `ModuleNotFoundError` in CI: CI installs only `.[dev]`. Add the package to the `dev` list in
  `pyproject.toml` (happened with `anthropic`).
- `ruff format` fails: run `make check` before every commit; it runs the same lint, format and
  tests as CI.
- `evals-smoke/safety` fails: a change weakened a safety or honesty answer. Read the job summary
  (scores and the failed question), fix the prompt or tool, push again. Each run costs about
  10 cents.

## 6. Checking the watchdog by hand

```bash
aws lambda invoke --function-name job-radar-watchdog --profile jobradar-admin --region us-west-2 \
  --payload '{"source":"manual"}' --cli-binary-format raw-in-base64-out /tmp/wd.json >/dev/null \
  && cat /tmp/wd.json; echo
```

It checks the last run that should be finished: today's after 16:00 UTC, otherwise
yesterday's (a US-evening check is already tomorrow in UTC; that caused false alarms once).
Problems are also emailed.

## 7. A key or token expired

| Secret | Where it lives | Used by | Renew |
|---|---|---|---|
| Anthropic API key (laptop) | `.env` | `jobradar ask`, `jobradar eval` | console → API keys; update `.env` |
| Anthropic API key (CI) | GitHub secret `ANTHROPIC_API_KEY_CI` | `evals-smoke` | new key `job-radar-ci`; `gh secret set ANTHROPIC_API_KEY_CI` |
| Databricks token | `.env`, GitHub secret `DATABRICKS_TOKEN`, SSM `/job-radar/prod/DATABRICKS_TOKEN` | everything that queries Databricks | new token in Databricks; update all three (`aws ssm put-parameter ... --overwrite`) |
| API key for the API | `.env`, SSM `/job-radar/prod/JOBRADAR_API_KEY` | callers of `/jobs/*`, `/ask` | new random value in both |
| AWS access | none stored: GitHub uses OIDC roles; the laptop uses the admin profile with MFA | | |

Symptoms: 401/403 from the service, `invalid x-api-key`, or Databricks `Invalid access token`.
Check each key's expiry date in the console; renew before it lapses.

## 8. Costs

- AWS: budget alarm emails at 85% and 100% of $10 a month and when the forecast passes $10.
  Normal: about $0 (S3 write requests may exceed the free tier by about a cent).
- Claude API: account limit $10 a month (console → Billing). A full eval run is about $2.40
  on Sonnet 5.5, a safety smoke run about 10 cents, a Haiku run of 15 questions about 2 cents.
- Billing access for IAM users is turned off; checking bills needs the root user (with MFA).
  Known open item: the card on file expired, and the account is billed by AWS India
  (Indian payment methods only).

## 8b. Who starts the daily run

AWS, not GitHub: EventBridge `job-radar-daily-kick` invokes the watchdog Lambda at 14:17 UTC
with `{"action": "kick"}`, and `ops/kick.py` starts `daily.yml` (skipped if a run already did
the work or is running today, Pacific). It retries at 15:17 and 16:17 UTC; each retry does
nothing after a good start. GitHub's own cron is only the fallback: it ran 7-8 hours late
most days and skipped Dec 7.

Each decision is one log line: `kick: started=... reason=...`. Dec 9 lesson: GitHub's
`total_count` reported a run in progress when there was none, so no run started that day.
The kick now reads the runs themselves, ignores "active" runs older than 6 hours, and counts
a success only if it took 2 minutes or more (a gated skip takes seconds); the workflow's gate
uses the same 2-minute rule.

- Token: fine-grained GitHub token, this repo only, Actions read and write, in SSM SecureString
  `/job-radar/ops/github-dispatch-token` (only the watchdog role can read it). **It expires:**
  renew it before the date set on GitHub, then `aws ssm put-parameter ... --overwrite`.
- Test without starting a duplicate (it says "already succeeded" after a good day):
  `aws lambda invoke --function-name job-radar-watchdog --cli-binary-format raw-in-base64-out --payload '{"action":"kick"}' /dev/stdout`
- If the kick fails (expired token, GitHub down), the Lambda errors alarm emails you and
  GitHub's cron still runs later.

## 8c. "Just posted" emails (every 15 minutes, no laptop needed)

EventBridge `job-radar-just-posted` invokes the watchdog Lambda every 15 minutes with
`{"action": "poll"}`. `stream/cloud.py` checks the tier A boards (`tier: A` in
`config/companies.yaml`), compares them with the last state in DynamoDB (table
`job-radar-stream-state`, one item per company; without a table it falls back to the S3 file
`prod/ops/stream/state.json`) and, when at least one new job fits, sends **one email** to the
digest topic (the same address as the morning triage digest). Subject:
`Job Radar: just posted at <companies> (<n>)`. Quiet rounds send nothing.

- **Where to check:** your inbox (and phone). A Gmail filter on `subject:"just posted"` with
  "Never send to Spam" and a star keeps them visible.
- **Is it running?** `aws logs tail /aws/lambda/job-radar-watchdog --since 1h --filter-pattern poll --profile jobradar-admin --region us-west-2`
  shows one `poll: {...}` line per round: companies checked, events, who was emailed,
  boards that failed.
- **First round after deploy** only records the boards (`first_check` lists them): no email.
- **Pause / resume:** `terraform apply -var just_posted_enabled=false` (or `true`) in
  infra/terraform. A board that fails is skipped that round; its memory is kept.
- **Add or remove a company:** change `tier:` in `config/companies.yaml` and merge; the deploy
  ships the list with the image. The first round for a new company only records it.
- **The state table:** DynamoDB console → Tables → `job-radar-stream-state` → Explore items:
  one item per company with its version and `updated_at`. Each write is conditional on the
  version it read (optimistic locking), so two overlapping rounds can't overwrite each other.
  Deleting an item (or the table) is safe: that company's next round only re-records it.

  ![job-radar-stream-state: one item per company, gzipped postings, version](images/dynamodb-items.png)
- Cost: about 2,900 short runs a month, inside the Lambda, DynamoDB (5/5 provisioned units)
  and SNS free tiers.

## 9. Databricks refuses every run (Free Edition lockout)

**Since Dec 7 the pipeline handles this by itself.** When Databricks refuses the run,
`jobradar databricks-run` names the cause on the run page (`Databricks daily limit` or
`Databricks paused`) and records it in `prod/ops/databricks_status/run_date=<UTC day>/`.
A second daily schedule (23:17 UTC, 3:17 pm PST) retries, and skips itself if a run already
succeeded since midnight Pacific. The watchdog email names the cause and the action:

| Email says | Cause | What to do |
|---|---|---|
| "hit its daily usage limit ... Nothing to do" | `FEATURE_DISABLED` | Nothing. The retry or tomorrow's run catches up; raw data is safe in S3. Avoid big dbt test builds that day. |
| "paused the workspace for inactivity" | `INACTIVE` | Sign in to the workspace, then `gh workflow run daily`. |
| Both possibilities | Not recorded (e.g. the warehouse refused, not the job) | Open the red run; its error names which. |

Daily-limit lockouts: Nov 22, Nov 27, Dec 6, each on a day with heavy dbt test builds on the
same free workspace. Keep test builds small: `dbt build --target ci --select <changed models>+`.


Happened Nov 15–17, Nov 22–23 and from Nov 26. Daily run red at "Build the lakehouse in Databricks" with
`FEATURE_DISABLED: Triggering new runs for organization … is currently disabled temporarily`;
the SQL warehouse answers `Cannot create the resource, please try again later`
(`DENY_NEW_AND_EXISTING_RESOURCES`, `denyReason: INACTIVE`). The daily build and the assistant
are down; ingest to S3 keeps working. Since the serving snapshot (Nov 27), Today, Employers,
Insights and resume match keep working from the last snapshot in S3, showing its date, and Ask
answers 503 "paused". Before that, every tab returned 500.

Two causes with the same symptoms:

- **Paused for inactivity** (`denyReason: INACTIVE`; Nov 26–28). Signing in to the workspace
  showed "your workspace was paused while you were away", and signing in woke it. Our daily
  runs don't count as activity. Fix: sign in (a phone browser works), then
  `gh workflow run daily`. Sign in about once a week to avoid it; the watchdog email now says
  this when it sees the error.
- **Quota** (`FEATURE_DISABLED`; Nov 15–17, Nov 22–23): Databricks Free Edition shuts off all
  compute after the account passes its free usage quota (until Nov 27 the website queried the warehouse on every visit, which used most of it), for the rest of the day and "in extreme cases, the rest of the month". Data is kept.
There is no usage meter to check.

```bash
gh run view <run-id> --log-failed | grep -i DatabricksError   # confirm it is this error
```

- Verify identity with LinkedIn in the Databricks header (done Nov 17; raises the limits).
- Wait for the reset, then `gh workflow run daily`; its last step republishes the snapshot. A green `dbt-ci` check on any PR is a
  quick sign compute is back.
- If it lasts into a new month: create a fresh Free Edition workspace and re-point
  `DATABRICKS_*` (see 7); the tables rebuild from S3 with the daily run.
- Before Nov 17 the watchdog crashed instead of emailing in this case; it now connects inside
  its checks, so expect a "Could not check freshness" email.

## 9b. One job board fails (404 board_not_found)

A company moved or removed its job board (Cursor's Ashby board, Nov 30). Since Dec 2 the run
continues when only a few boards fail (up to 10%): the others load, silver never closes the
failed board's jobs, the run page shows a "Board failed" warning, and the watchdog email names
the board. Fix: find the new board (`make verify` checks every token), update `board_token`, or
set `enabled: false` in `config/companies.yaml`, then `python scripts/export_companies_seed.py`
and open a PR. More than 10% failing at once still stops the run: that's an outage.

## 10. Triage digest: missing, wrong, or to pause

The `triage` job runs only after the daily job succeeds, so no digest usually means the
daily run failed (see 2 or 9). If the daily run is green but triage is red:

```bash
gh run view <run-id> --log-failed | tail -40
```

- `no skills`: the `JOBRADAR_SKILLS` secret is missing. Set it from the laptop (prints and
  sends skill names only, never the resume):
  `jobradar skills-profile | gh secret set JOBRADAR_SKILLS`
- Every job "not triaged" with `API error`: the Anthropic key (`ANTHROPIC_API_KEY_CI`) expired
  or the monthly limit was reached (see 7 and 8). Retries already covered short outages.
- Pause it without a code change: `gh variable set JOBRADAR_TRIAGE --body off`
  (`--body on` to resume).
- It stops by itself after **Dec 31, 2026**. To keep it running longer:
  `gh variable set JOBRADAR_TRIAGE_UNTIL --body 2027-01-31` (any date).
- Each run's digest and one trace line per job (inputs, verdict, tokens, cost, retries,
  guardrail flags) are in S3 under `prod/ops/triage/run_date=<day>/` and in the run summary.

Cost: Haiku, at most 10 jobs and $0.05 a run (checked before every call); normal is about
half a cent a day.

## 11. Fit scores: retrain and publish the model

The daily run scores every open job with the model in
`s3://<bucket>/prod/ops/model/fit_model.joblib`. That model uses **skill names only**, never
the resume, which is why it may run in the cloud; `fit-publish` refuses any model that holds
resume text, and so does the cloud scoring step. Labels stay on the laptop.

After labeling more jobs (or changing the skill list):

```bash
pip install -e ".[mlops]"                # once: MLflow, stored in data/mlruns (git-ignored)
jobradar fit-train                       # default --features skills; prints PR-AUC and P@10,
                                         # logs an MLflow run, registers a new version
jobradar fit-models                      # every version, its scores, and which is champion
jobradar fit-publish                     # newest version to S3 for tomorrow's run; it becomes
                                         # the champion and the old champion 'previous'
jobradar fit-publish --version 4         # or ship a specific version
```

A bad model went out? Put the previous one back (no retraining; run it again to roll forward):

```bash
jobradar fit-rollback                    # republishes 'previous'; the two aliases swap
```

The daily scores carry the version that made them (`v4-l250`: registry version 4, 250
labels); models published before MLflow show a file hash instead.

### Drift: is the job market still the one the model was published into?

After scoring, the daily run profiles today's open jobs (role family, seniority, skills
matched, and the scores the model gave). The champion's first day is its reference; each
later day is compared with it by **PSI** (population stability index), one per feature:
under 0.10 stable, 0.10 to 0.25 moderate, 0.25 or more significant. The daily run prints one
line in the "Score open jobs" step and a yellow **Model drift** warning when it's significant;
the triage email adds a "Model check:" line when it's moderate or worse. Only shares are
stored: `ops/model/drift_reference/<version>.json` and `ops/drift/run_date=<day>/drift.json`.

What to do on "significant": label a day or two of recent jobs (`jobradar fit-queue`), then
`jobradar fit-train`, compare with `jobradar fit-models`, and `jobradar fit-publish` if it's
better. A new champion starts its own reference the next morning.

### Seeing it in the MLflow UI

```bash
export PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python   # Anaconda's old protobuf crashes the UI
mlflow ui --backend-store-uri sqlite:///data/mlruns/mlflow.db --port 5050
```

Open http://127.0.0.1:5050 (not 5000: on a Mac, AirPlay Receiver owns port 5000 and answers
403). Switch the toggle at the top left from **GenAI** to **Model training**.

**A run:** job-radar-fit → Training runs → the run (named `fit-<features>-l<labels>`). The
metrics are on the held-out day, against the role-family baseline; the parameters include a
hash of the labels file, so a run can be reproduced; the `cloud_safe` tag is what
`fit-publish` checks.

![An MLflow run: held-out metrics vs the baseline, parameters, cloud_safe tag](images/mlflow-run.png)

**The registry:** Model registry (left menu) → job-radar-fit. The **Aliased versions** column
shows which version is `@champion` (what the daily run uses) and, after a second publish,
`@previous` (what `fit-rollback` would restore).

![The model registry: job-radar-fit, version 1 is the champion](images/mlflow-registry.png)

Symptoms of trouble: the triage digest says "N of them have no fit score yet", or the daily
run's "Score open jobs" step is orange (it is allowed to fail so the data still lands).
`jobradar fit-score` on the laptop scores everything immediately; gold picks the scores up
at the next dbt build.

## 12. Changing infrastructure

Never in the AWS Console. Edit `infra/terraform/*.tf` on a branch, then:

```bash
cd infra/terraform && terraform fmt && terraform plan -out=x.tfplan
# read the plan: only what you expect to add / change, never an unexpected destroy
terraform apply x.tfplan && rm x.tfplan
```

Commit the `.tf` change in a PR. `terraform.tfvars` (alert emails) and state stay on the
laptop, git-ignored.
