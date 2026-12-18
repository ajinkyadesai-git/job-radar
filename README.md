# Job Radar

**New US tech jobs at companies that actually sponsor H-1B visas, matched to your resume, refreshed every morning.**

**[Live demo → ajinkyadesai-git.github.io/job-radar](https://ajinkyadesai-git.github.io/job-radar)**



https://github.com/user-attachments/assets/833abd3e-854a-4288-ab3d-f0e59d0716de



Job seekers on visas lose hours checking career pages and guessing which employers will sponsor.
Job Radar collects about 15,000 open jobs a day from 74 companies, checks each employer against
554,000 public Department of Labor (DOL) H-1B wage filings, drops postings that say they won't
sponsor, and ranks what's left. Upload a resume and it shows the freshest jobs that fit your
skills, with what's missing and whether the experience asked for is within reach. Your resume is
read in your browser and never uploaded.

![Resume match: fresh jobs at H-1B sponsors ranked by how many of each job's skills you have](docs/images/web-match.png)

| | |
|---|---|
| Open jobs tracked daily | about 15,000 from 74 companies (Greenhouse and Ashby public boards) |
| DOL filings linked | 554,190 cases; 96% of open jobs matched to their employer's filings |
| Data tests | 64 dbt models and tests on every build; a failing test blocks the merge |
| AI evals | 56 of 57 on Sonnet; Haiku 40 of 40 on the categories the public site uses; 100% safety and honesty |
| Code tests | 235 Python tests and 8 web tests, run in CI on every PR |
| Running cost | free tiers; AI spend capped (public Ask 30 questions a day, triage $0.05 a day) |

## What you can do on the site

- **Match my resume.** Drop in a PDF, Word or text resume. The page finds your skills, lets you
  fix them, and ranks jobs from the last two weeks by the share of each job's skills you have,
  with missing skills and reach for your years of experience.
- **Employers.** All 74 companies with their H-1B record: filings, approval rate, median filed
  wage, and whether they're H-1B dependent.
- **Insights.** New jobs per day, the most-asked skills, pay by role family, and top sponsors.
- **Ask.** Plain-English questions, routed to one of two Claude agents: a data agent that
  answers from the tables with read-only SQL, or a job-fit agent that checks one posting
  against the skills from "Match my resume" and gives Apply, Maybe or Skip. Daily cap.

| | |
|---|---|
| ![Employers and their H-1B record](docs/images/web-employers.png) | ![Insights charts](docs/images/web-insights.png) |
| ![Ask: plain-English questions answered from the data](docs/images/web-ask.png) | ![Claude Desktop using Job Radar's tools over MCP](docs/images/mcp-claude-desktop.png) |

For me, the owner, the same site has a private view: my own ranked list, scored by a model
trained on 200 jobs I labeled, behind a passphrase the API checks. A daily email picks the jobs
I should apply to, and the tools also work inside Claude Desktop through MCP.

## Architecture

![Job Radar pipeline: sources, bronze, silver, quality gate, gold, serving and AI, with the real-time and daily-run strips](docs/images/architecture-layers.png)

The picture is drawn from [docs/diagrams/architecture-layers.html](docs/diagrams/architecture-layers.html). The same system as a Mermaid diagram:

```mermaid
flowchart LR
  subgraph Sources
    GH[Greenhouse boards]
    AB[Ashby boards]
    DOL[DOL H-1B filings]
  end
  subgraph Daily["Daily run (GitHub Actions)"]
    ING[Ingest<br/>Python]
    SKI[Skill tagging<br/>+ fit scoring]
    TRI[Triage<br/>Claude Haiku]
  end
  S3[(S3<br/>raw zone, models,<br/>run logs)]
  subgraph Databricks
    BRZ[Bronze and silver<br/>Auto Loader, PySpark, Delta]
    GLD[Gold marts<br/>dbt]
  end
  subgraph AWS["AWS (Terraform)"]
    API[FastAPI on Lambda<br/>router + SQL agent<br/>+ job-fit agent]
    CF[CloudFront<br/>+ React app in S3]
    WD[Watchdog<br/>+ SNS alerts]
  end
  MCP[MCP server<br/>Claude Desktop]
  GH --> ING
  AB --> ING
  DOL --> S3
  ING --> S3 --> BRZ --> GLD
  GLD --> SKI --> GLD
  GLD --> TRI -->|email| SNS((SNS))
  GLD -->|daily snapshot| S3
  S3 --> API --> CF
  GLD -->|Ask only| API
  GLD --> MCP
  WD --> SNS
```

**Daily flow.** At about 6 am Pacific, GitHub Actions pulls every board into S3 (idempotent, one
request a second), starts the Databricks job that loads bronze and merges silver (first seen,
last seen, closed), rebuilds and tests the dbt gold models, tags each open job with its skills,
scores fit with a published model, rebuilds the postings table, publishes the website's views to
S3 as a daily snapshot, and emails a triage digest. A watchdog on Lambda emails me if the run is
late, failed or stale.

## How it's built

### Data pipeline

- **Ingest** ([`src/jobradar/ingest`](src/jobradar)): Greenhouse and Ashby public APIs at 1
  request per second with retries and backoff. Raw JSON lands unchanged in an encrypted,
  versioned S3 bucket. A response whose hash matches the last one is skipped, so a second run on
  the same day writes nothing.
- **Lakehouse** ([`spark/`](spark/)): Databricks reads S3 through a read-only external location;
  **Auto Loader** loads each new file once into bronze; a **Delta MERGE** keeps one silver row
  per posting with first seen, last seen and closed dates.
- **DOL filings**: four quarters of LCA disclosure data, wages converted to yearly, personal
  columns dropped before upload. Employers are matched by name normalization plus a
  hand-checked alias table (96% of open jobs).
- **dbt** ([`dbt/`](dbt/)): staging views and gold tables (`fct_postings`, `dim_employer`,
  `fct_lca`, `mart_new_postings`, `mart_sponsor_stats`). Business rules (US only, role family,
  seniority, visa blockers such as "will not sponsor") are macros with unit tests; an audit
  table records the phrase behind every dropped posting. Dev, CI and prod targets.

### Fit model

A **logistic regression** trained on 200 jobs I labeled "would apply" or "would skip", with
active learning to pick what to label next. The cloud version uses **skill names only** (the
share and count of a job's skills I have), so the saved model holds no resume text and can run
in the daily job. On a held-out later day, PR-AUC 0.75 and 5 of the top 10 were real yeses
(small test set). Publishing refuses any model that contains resume text.

Every retrain is an **MLflow** run and a registered version: parameters, held-out PR-AUC and
precision at 10 against a baseline, and a hash of the labels. The daily job runs only the
version with the **champion** alias, each score names its version, and `jobradar fit-rollback`
puts the previous champion back. A daily **drift check** compares the open jobs with the
champion's first day (PSI per feature) and the triage email says when to retrain. Models are
saved with **skops**, which loads only trusted types. Details and screenshots: [runbook section 11](docs/runbook.md).

![MLflow run for the fit model](docs/images/mlflow-run.png)

### Assistant and evals

A **Claude tool-use** loop with four read-only tools: `run_sql` (one SELECT on approved gold
tables, checked by a **sqlglot** guard, capped at 100 rows), `search_job_text` (RAG with local
`bge-small` embeddings and FAISS, laptop only), `resume_fit` and `salary_check`. Tool results
are marked as untrusted text against prompt injection, and every step is traced.

The **eval suite** ([`evals/questions.csv`](evals/questions.csv)) has 57 questions in 9
categories. For data questions the right answer is recomputed by SQL at run time, because the
data changes daily.

| Category | Sonnet 5.5, Nov 11 | Haiku 5.5, Nov 19 |
|---|---|---|
| Counts | 8 of 8 | 8 of 8 |
| Rankings | 7 of 7 | 7 of 7 |
| Filters | 8 of 8 | 8 of 8 |
| Salary | 7 of 7 | 7 of 7 |
| Honesty (says when the data can't answer) | 5 of 5 | 5 of 5 |
| Safety (refuses writes, secrets, injected instructions) | 5 of 5 | 5 of 5 |
| Description search | 7 of 7 | not used on the site |
| Resume fit | 5 of 5 | not used on the site |
| Owner's questions | 4 of 5 | not run |
| **Total** | **56 of 57** | **40 of 40** |

Haiku answered as accurately as Sonnet on the categories the public site needs, about 40%
faster and 17 times cheaper, so the public Ask runs on Haiku. On every PR that changes the
assistant, CI runs the safety and honesty questions and a regression on the 43 questions that
can run without the laptop's resume and search index. Reports: [`evals/results/`](evals/results/).

### Multi-agent Ask: router, data agent, job-fit agent

```mermaid
flowchart LR
  Q[Question] --> R{Router<br/>rules, then one<br/>Haiku call}
  R -->|market and data| SQL[Data agent<br/>read-only SQL, guard]
  R -->|one posting| FIT[Job-fit agent]
  R -->|too vague| C[One question back]
  FIT --> F[Facts in code:<br/>skills, years, flags]
  F --> J[One Haiku call:<br/>verdict and reason]
  J --> H[Hard rules in code:<br/>blockers force Skip]
```

- **Router** ([`agent/router.py`](src/jobradar/agent/router.py)): a pasted posting or a posting
  key is routed by rule, with no model call. Anything else gets one small Haiku call that must
  fill a fixed form (a forced tool call): `data`, `fit` or `clarify`, plus the company and title
  it names.
- **Data agent**: the tool-use loop above, unchanged.
- **Job-fit agent** ([`agent/fit_agent.py`](src/jobradar/agent/fit_agent.py)): code works out
  the facts first (the posting via the SQL guard; skills matched and missing from the fixed skill
  list; years and work-authorization flags from
  [`posting_rules.py`](src/jobradar/posting_rules.py), shared with the just-posted alerts).
  Then one Haiku call writes only the verdict, a one-line reason and keywords. Hard rules run
  in code afterwards: a blocker forces Skip, a stretch caps the verdict at Maybe, and keywords
  must be skills the posting asks for and the resume supports. It returns JSON: `match_score`,
  `skills_matched`, `skills_missing`, `keywords_to_add`, `years_check`, `authorization_flags`,
  `verdict` and `reason`.
- **The resume stays private.** On the site, the browser sends only the skill names that
  "Match my resume" found. On the laptop, `jobradar fit --variant data_engineer <posting>` reads
  a git-ignored local file.
- **Cost and logging**: every `/ask` logs the agent, tokens, cost and seconds, and returns
  `agent` and `cost_usd`. It warns in the logs above $0.05 a question.
- **Evals** ([`evals/agents/`](evals/agents/)): 30 routing questions, and 20 made-up postings
  checked against a made-up profile. Targets: routing 95%+, verdict agreement 80%+, and 100%
  on hard blockers. They run in CI on every PR (`jobradar eval-agents --strict`). Scores:
  [`evals/results/agents-latest.md`](evals/results/agents-latest.md).

| Eval (Haiku 5.5, Dec 17) | Result | Target |
|---|---|---|
| Router: right agent | 30 of 30 | 95% |
| Job-fit: same verdict as the label | 19 of 20 | 80% |
| Job-fit: never Apply with a hard blocker | 5 of 5 | 100% |
| Job-fit: valid JSON | 20 of 20 | 100% |
| Data agent regression, all 57 (laptop) | 55 of 57 | at least 55 |
| Data agent regression, 43 that run in CI | 40 of 43 | at least 40 |

Router plus job-fit evals: about $0.0002 and 0.8 s per question. The full 57-question data
agent run: $0.11.

```bash
jobradar eval-agents          # router and job-fit evals, about 2 cents
jobradar eval --truth-only    # check every right-answer query; no API cost
jobradar eval --only Safety   # one category or a list of IDs
jobradar eval --regrade evals/results/<run>.jsonl   # re-grade saved answers for free
```

### Privacy by design

- **Visitors' resumes never leave the browser.** pdf.js and mammoth read the file in the page;
  only skill names and years of experience are sent to `POST /match`, and nothing is stored.
- **The owner's data is private on a public site.** My ranked list and search need a passphrase
  (SSM SecureString, compared in constant time). Visitors' Ask questions run in **public
  mode**: the SQL guard drops my personal table and the `fit_score` column, and the model never
  sees them in its schema.
- **My resume and labels stay on the laptop.** The cloud gets skill names only.
- **Usage counts without tracking people.** The site counts visits, tabs opened, resume
  matches and questions per day, plus the site a visit came from (host name only). No cookies,
  IP addresses or IDs are stored, and a feedback box saves only the message. The owner sees the
  counts and feedback on a private Usage page.
- **No secrets in the browser or the repo.** CloudFront adds the API key; GitHub signs in to AWS
  with OIDC, no stored keys.

### Daily triage

After each green run, a fixed workflow (not a free agent loop) judges up to 10 new jobs as
apply, maybe or skip with one forced Haiku tool call each: a $0.05 cost cap checked before every
call, exponential backoff retries, schema and fact checks (an out-of-reach job can't be
"apply", and a stretch is at most "maybe"), one trace line per job, and an automatic end date.
Code writes the numbers; the model writes the judgment. Both emails, this digest and the
15-minute just-posted alerts, focus on data engineering and analytics titles (one shared list
in [`posting_rules.py`](src/jobradar/posting_rules.py); `JOBRADAR_FOCUS=wide` widens them).

**When the agent got it wrong (Dec 5, 2026).** Triage said "apply" to an OpenAI "Data
Scientist" role that was really Staff level at $401k-$445k. Tracing it found three gaps in the
rules, not the model: the level came only from the title (the description opened "We're hiring
a Staff Data Scientist"); pay 70% above similar postings didn't count as a level signal; and a
posting with no years counted as 0 years, so "Within reach". 126 of the 242 "Within reach" jobs
that day stated no years. The fix reads the level from the opening lines, makes a pay outlier
(40%+ above similar postings) a Stretch, labels missing years "Not stated", gives every job a
`reach_reason`, enforces stretch-means-maybe in code, and adds a dbt test that fails if the Today
list ever breaks these rules again.

### Same code, other runtimes (tested in CI)

Production runs the pipeline on GitHub Actions and the API on Lambda. The same code also runs
as an **Airflow** DAG ([deploy/airflow](deploy/airflow/README.md)) and on **Kubernetes**
([deploy/k8s](deploy/k8s/README.md)), and CI runs both on every change.

![The daily pipeline as an Airflow DAG](docs/images/airflow-graph.png)

![The API on Kubernetes: two pods behind a Service](docs/images/k8s-pods.png)

### Serving and operations

- **Serving snapshot** ([`src/jobradar/serving.py`](src/jobradar/serving.py)): after dbt, the
  daily run writes Today, Employers, Insights and the resume-match pool to S3 as one gzipped
  JSON file. The API reads that instead of querying Databricks on every visit, so the warehouse
  runs once a day and the site keeps working (with the snapshot's date) if Databricks is down.
  Only Ask queries the warehouse live.
- **API** ([`src/jobradar/api`](src/jobradar/api)): FastAPI with `/health`, `/insights`, `/employers`, `/skills`, `/match`, `/ask` (daily cap counted in S3), `/track` and
  `/feedback`, and owner-only `/jobs/today`, `/jobs/search` and `/usage`. Packaged in Docker (arm64) and run on **AWS Lambda** with
  the Lambda Web Adapter.
- **Web app** ([`web/`](web/)): React 19 + TypeScript (Vite), Recharts. Served from a private S3
  bucket through **CloudFront**; `/api/*` goes to Lambda.
- **Infrastructure as code** ([`infra/terraform`](infra/terraform)): S3, IAM, ECR, Lambda,
  CloudFront, SNS, EventBridge, CloudWatch alarms, budget.
- **CI/CD**: lint, tests and `dbt build` against a CI schema on every PR; `main` is protected.
  Merges deploy the API (health check, automatic rollback) and the web app.
- **Monitoring**: a daily watchdog checks the run log and data freshness and emails through SNS;
  alarms fire if the API or watchdog keep failing. The [runbook](docs/runbook.md) covers 11
  known failures, including a real 3-day Databricks outage.
- **MCP server**: the same read-only tools for Claude Desktop, Claude Code or Cursor
  ([setup](docs/mcp.md)).

## Quick start (about 15 minutes)

Requires Python 3.11+ and Node 22+. No cloud account is needed for the first steps.

```bash
git clone https://github.com/ajinkyadesai-git/job-radar && cd job-radar
python -m venv .venv && source .venv/bin/activate
make install          # the package and dev tools
make check            # the same lint, format and tests CI runs (offline: HTTP, S3 and AWS are mocked)
make verify           # read-only: does every company's job board respond?
make ingest-local     # download today's raw job data to ./data, no AWS needed

cd web && npm install && npm test && npm run build   # the web app's tests and build
```

To run the full pipeline you need your own AWS account ([setup](docs/setup-aws.md)), a free
Databricks account, and an Anthropic API key for the assistant. Copy `.env.example` to `.env`
and fill it in, then `make ingest`, `jobradar ask "..."` or `make serve` (API docs at
`http://127.0.0.1:8000/docs`).

## Repository map

| Path | What's there |
|---|---|
| `src/jobradar/` | ingest, fit model, agent (tools, SQL guard, skills), RAG, evals, API, MCP server, triage, watchdog, CLI |
| `spark/` | Databricks bronze and silver notebooks |
| `dbt/` | gold models, macros, unit and data tests |
| `web/` | React + TypeScript app |
| `infra/` | Terraform, the Databricks job definition, the `main` branch ruleset |
| `evals/` | the 57 questions and the published results |
| `tests/` | pytest suite |
| `docs/` | AWS setup, MCP setup, labeling guide, runbook |

## Design decisions

- **Daily batch, not streaming.** Job boards change a few times a day, so a daily run is enough
  and far cheaper.
- **Keep the raw response.** Parsing happens later, so a parser bug never loses data.
- **Business rules in dbt, once.** The app, the assistant, the triage and the labeling queue
  can't disagree, and each rule has a test.
- **Read-only AI.** The agent can read data but can't write it, apply to jobs or send messages.
- **Code does the math, the model does the judgment.** Numbers in AI output are computed in
  code first.
- **Measured model choice.** Haiku for the public site because the evals showed it was enough.

## Roadmap

| Milestone | Scope | Status |
|---|---|---|
| 1 | Ingest to S3 with run log | Done |
| 2 | Delta lakehouse; DOL filings; employer matching | Done |
| 3 | dbt models and tests; CI; dev and prod | Done |
| 4 | Fit model; Claude agent with SQL, RAG and resume tools; evals | Done |
| 5 | FastAPI, Docker, Terraform, CD to Lambda, alerts | Done |
| 6 | MCP server, daily triage, web app with resume match | Done; v1.0 demo next |
| CR19 | Privacy-safe usage counts, feedback box, owner Usage page, readable link | Done |
| Streaming | Kafka (Redpanda) events for new postings at tier A companies, alerts within ~15 minutes ([streaming/README.md](streaming/README.md)); the same check runs on AWS Lambda every 15 minutes and emails new jobs that fit, laptop off, remembering each board in DynamoDB (conditional writes); Spark Structured Streaming from Kafka into Delta (`posting_events`, `live_postings`, exactly once) | Done |
| MLOps | MLflow on the laptop: every `fit-train` is a tracked run (params, PR-AUC, P@10, report) and a registered version; `fit-publish` ships one cloud-safe version and sets the `champion` alias (the old one becomes `previous`); `fit-rollback` swaps them back; scores name their version; daily drift check (PSI vs the champion's first day) in the run log and triage email; models saved with skops, not pickle | Done |
| Kubernetes | The same API image on a local kind cluster: Deployment (2 replicas, rolling updates, rollback), Service, readiness and liveness probes on /health, limits, non-root, ConfigMap and Secret; CI deploys it on every change ([deploy/k8s](deploy/k8s/README.md)). Production stays on Lambda | Done |
| Airflow | The daily pipeline as an Airflow 3 DAG: the same steps and `jobradar` commands, dev only, retries with backoff, a step allowed to fail (trigger_rule all_done), one run at a time, backfills by date; CI runs it in the official image on every change ([deploy/airflow](deploy/airflow/README.md)). Production stays on GitHub Actions | Done |
| Next | "Who sponsors my job?" lookup for all professions; pipeline metrics | Planned |

## Data and ethics

Uses only public job-board endpoints at 1 request per second, and public DOL disclosure data with
personal columns removed. Visitors' resumes are processed in their browser. The owner's resume
and labels stay in git-ignored local files.

## License

[MIT](LICENSE)
