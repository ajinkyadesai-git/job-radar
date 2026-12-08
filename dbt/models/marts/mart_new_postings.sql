-- The "Today" list: open US full-time or contract roles at your level (no interns, nothing
-- Staff / principal or above, from the title or the posting's opening lines) at companies
-- that sponsor, first seen in the last 7 days. Postings that say they won't sponsor, or read
-- like green-card (PERM) ads, are left out; gold.audit_dropped_postings lists them with the
-- phrase that matched. Jobs asking more than my_years_experience + stretch_years
-- (dbt_project.yml) are left out.
--
-- reach, and reach_reason saying why:
--   Stretch       asks more years than I have; or pays pay_stretch_pct% or more above
--                 similar postings (pay is a level signal); or is Senior and states no years
--   Not stated    the posting gives no years: unknown is not a pass
--   Within reach  asks at most my_years_experience
-- Before Dec 2026 a missing figure counted as 0 years, so half the list read "Within reach"
-- on no evidence (an OpenAI Staff role at $401k-$445k among them).
-- The first load day is left out: everything was "new" that day.
with first_load as (
    select min(first_seen) as day from {{ ref('stg_postings') }}
),

-- Median posted midpoint of open US postings by role family and level: the same peers and
-- the same midpoint as the salary_check tool.
peers as (
    select
        role_family,
        seniority,
        percentile_approx(
            (salary_min_yearly_usd + coalesce(salary_max_yearly_usd, salary_min_yearly_usd)) / 2,
            0.5
        )        as median_midpoint,
        count(*) as postings_with_salary
    from {{ ref('fct_postings') }}
    where is_open and is_us and salary_min_yearly_usd is not null
    group by role_family, seniority
    having count(*) >= {{ var('pay_peer_min') }}
),

today as (
    select
        p.*,
        round(100 * (
            (p.salary_min_yearly_usd + coalesce(p.salary_max_yearly_usd, p.salary_min_yearly_usd))
            / 2 / pe.median_midpoint - 1
        ))       as pay_vs_similar_pct
    from {{ ref('fct_postings') }} as p
    cross join first_load
    left join peers as pe
        on pe.role_family = p.role_family and pe.seniority = p.seniority
    where p.is_open
      and p.is_us
      and p.is_fte_or_contract
      and p.is_target_level
      and not p.has_visa_blocker
      and not p.is_perm_style_ad
      and coalesce(p.years_required, 0) <= {{ var('my_years_experience') }} + {{ var('stretch_years') }}
      and p.is_sponsor
      and p.first_seen > first_load.day
      and p.first_seen >= date_sub(current_date(), 7)
)

select
    p.posting_key,
    p.source,
    p.posting_id,
    p.company,
    p.company_name,
    p.title,
    p.location,
    p.url,
    p.role_family,
    p.seniority,
    p.years_required,
    case
        when p.years_required > {{ var('my_years_experience') }}        then 'Stretch'
        when p.pay_vs_similar_pct >= {{ var('pay_stretch_pct') }}       then 'Stretch'
        when p.years_required is null and p.seniority = 'Senior'        then 'Stretch'
        when p.years_required is null                                   then 'Not stated'
        else 'Within reach'
    end                                as reach,
    case
        when p.years_required > {{ var('my_years_experience') }}
            then concat('asks ', cast(p.years_required as string), ' years')
        when p.pay_vs_similar_pct >= {{ var('pay_stretch_pct') }}
            then concat('pays ', cast(cast(p.pay_vs_similar_pct as int) as string),
                        '% above similar postings')
        when p.years_required is null and p.seniority = 'Senior'
            then concat('Senior level (from the ', p.seniority_source, '); no years stated')
        when p.years_required is null then 'no years stated'
        else concat('asks ', cast(p.years_required as string), ' years')
    end                                as reach_reason,
    p.pay_vs_similar_pct,
    p.seniority_source,
    p.employment_type,
    p.salary_min_yearly_usd,
    p.salary_max_yearly_usd,
    p.first_seen,
    p.company_lca_filings,
    p.company_certified_rate,
    p.company_median_filed_wage,
    p.fit_score
from today as p
