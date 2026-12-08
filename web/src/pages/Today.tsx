import { useState } from "react";
import { api, ApiError } from "../api";
import { clearOwnerKey } from "../owner";
import { payRange, plural, shortDay } from "../format";
import { AsOf, Status } from "../Status";
import { useLoad } from "../useLoad";
import type { MatchJob } from "../types";
import { FitMeter } from "./FitMeter";
import { MatchList, ResumeMatch } from "./ResumeMatch";

const FAMILIES = [
  "Data / BI / AI",
  "Software",
  "Integration / solutions",
  "Business systems / ERP",
  "Technical program / product",
];

export default function Today({
  owner,
  onLocked = () => {},
}: {
  owner: boolean;
  onLocked?: () => void;
}) {
  const [matches, setMatches] = useState<MatchJob[] | null>(null);
  if (matches && matches.length) {
    return (
      <MatchList
        jobs={matches}
        onBack={() => setMatches(null)}
        backLabel={owner ? "Back to my list" : "Start over"}
      />
    );
  }
  return owner ? <MyList onMatches={setMatches} onLocked={onLocked} /> : <Visitor onMatches={setMatches} />;
}

/** What visitors see: their own resume match, open from the start. */
function Visitor({ onMatches }: { onMatches: (jobs: MatchJob[] | null) => void }) {
  return (
    <section aria-labelledby="visitor-title">
      <h2 id="visitor-title" className="lede">
        Find fresh tech jobs at visa sponsors that match your resume.
      </h2>
      <p className="sub">
        Jobs from the last two weeks at companies that sponsor visas, open in the US, with no
        "won't sponsor" wording. Ranked by the share of each job's skills you have.
      </p>
      <ResumeMatch onResults={onMatches} startOpen />
    </section>
  );
}

function MyList({
  onMatches,
  onLocked,
}: {
  onMatches: (jobs: MatchJob[] | null) => void;
  onLocked: () => void;
}) {
  const [reach, setReach] = useState("");
  const [family, setFamily] = useState("");
  const { data, error, loading } = useLoad(
    () =>
      api
        .today({ reach: reach || undefined, role_family: family || undefined, limit: 50 })
        .catch((e: unknown) => {
          // A changed or wrong passphrase: forget it and show the visitor view.
          if (e instanceof ApiError && e.status === 401) {
            clearOwnerKey();
            onLocked();
          }
          throw e;
        }),
    [reach, family],
  );
  const jobs = data?.jobs ?? [];
  const sponsors = new Set(jobs.map((j) => j.company_name)).size;

  return (
    <section aria-labelledby="today-title">
      <h2 id="today-title" className="lede">
        {data
          ? `The ${plural(jobs.length, "best-fitting new job")} at ${plural(sponsors, "company", "companies")} that sponsor visas.`
          : "New jobs at companies that sponsor visas, best fit first."}
      </h2>
      <p className="sub">
        At my level: up to 5 years of experience asked. Fit comes from a model trained on 200 jobs
        I labeled; reach compares the years a posting asks for with my 3.
      </p>

      <ResumeMatch onResults={onMatches} />

      <div className="filters" role="group" aria-label="Filter jobs">
        <label>
          Reach
          <select value={reach} onChange={(e) => setReach(e.target.value)}>
            <option value="">Any</option>
            <option>Within reach</option>
            <option>Stretch</option>
            <option>Not stated</option>
          </select>
        </label>
        <label>
          Role family
          <select value={family} onChange={(e) => setFamily(e.target.value)}>
            <option value="">Any</option>
            {FAMILIES.map((f) => (
              <option key={f}>{f}</option>
            ))}
          </select>
        </label>
      </div>

      <Status loading={loading} error={error} what="today's jobs" />
      <AsOf date={data?.as_of} builtAt={data?.built_at} />
      {data && jobs.length === 0 && (
        <p className="status">No jobs match these filters. Set both to Any to see the full list.</p>
      )}

      {jobs.length > 0 && (
        <ol className="jobs">
          {jobs.map((j) => (
            <li key={j.posting_key} className="job">
              <div className="job-main">
                <a className="job-title" href={j.url} target="_blank" rel="noreferrer">
                  {j.title}
                </a>
                <span className="job-where">
                  <strong>{j.company_name}</strong>
                  {j.location ? `, ${j.location}` : ""}
                </span>
              </div>
              <dl className="job-facts">
                <div>
                  <dt>Reach</dt>
                  <dd
                    className={j.reach === "Within reach" ? "reach-in" : "reach-stretch"}
                    title={j.reach_reason ?? undefined}
                  >
                    {j.reach ?? "Not stated"}
                    {j.reach_reason ? ` (${j.reach_reason})` : ""}
                  </dd>
                </div>
                <div>
                  <dt>Posted pay</dt>
                  <dd>{payRange(j.salary_min_yearly_usd, j.salary_max_yearly_usd)}</dd>
                </div>
                <div>
                  <dt>Visa filings</dt>
                  <dd>{j.company_lca_filings?.toLocaleString("en-US") ?? "None found"}</dd>
                </div>
                <div>
                  <dt>First seen</dt>
                  <dd>{shortDay(String(j.first_seen).slice(0, 10))}</dd>
                </div>
                <div>
                  <dt>Fit</dt>
                  <dd>
                    <FitMeter score={j.fit_score} />
                  </dd>
                </div>
              </dl>
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}
