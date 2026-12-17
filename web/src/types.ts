export type Reach = "Within reach" | "Stretch" | "Not stated";

export interface Job {
  posting_key: string;
  company_name: string;
  title: string;
  location: string | null;
  url: string;
  role_family: string | null;
  seniority: string | null;
  years_required: number | null;
  reach: Reach | null;
  reach_reason?: string | null;
  salary_min_yearly_usd: number | null;
  salary_max_yearly_usd: number | null;
  first_seen: string;
  company_lca_filings: number | null;
  company_median_filed_wage: number | null;
  fit_score: number | null;
}

export interface Employer {
  company: string;
  company_name: string;
  board_source: string;
  open_us_postings: number;
  filings: number;
  certified_rate: number | null;
  median_filed_wage: number | null;
  is_h1b_dependent_employer: boolean;
}

export interface Insights {
  as_of?: string | null;
  built_at?: string | null;
  jobs_by_family: { role_family: string; open_jobs: number; good_fit: number }[];
  new_per_day: { day: string; new_jobs: number }[];
  pay_by_family: { role_family: string; with_salary: number; median_posted_midpoint: number }[];
  top_sponsors: {
    company_name: string;
    filings: number;
    certified_rate: number | null;
    median_filed_wage: number | null;
    open_us_postings: number;
  }[];
}

export interface FitVerdict {
  verdict: "Apply" | "Maybe" | "Skip";
  reason: string;
  match_score: number | null;
  skills_matched: string[];
  skills_missing: string[];
  keywords_to_add: string[];
  authorization_flags: string[];
}

export interface AskResult {
  answer: string;
  agent: "sql" | "fit" | "router";
  fit: FitVerdict | null;
  model: string;
  tools: string[];
  seconds: number;
  cost_usd: number;
  questions_left_today: number | null;
}

export interface MatchJob {
  posting_key: string;
  company_name: string;
  title: string;
  location: string | null;
  url: string;
  role_family: string | null;
  years_required: number | null;
  salary_min_yearly_usd: number | null;
  salary_max_yearly_usd: number | null;
  company_lca_filings: number | null;
  first_seen: string;
  match_pct: number;
  matched: string[];
  missing: string[];
  reach: "Within reach" | "Stretch" | "Not stated";
}

export interface UsageDay {
  day: string;
  events: Record<string, number>;
  referrers: Record<string, number>;
}

export interface FeedbackItem {
  at: string;
  page: string | null;
  message: string;
}
