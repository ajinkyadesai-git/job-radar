-- The Today list's reach must follow the evidence (the Dec 2026 fix, after an OpenAI Staff
-- role at $401k-$445k showed as "Within reach"): a job that states no years is never Within
-- reach, a pay outlier is always a Stretch, and nothing Staff / principal is on the list,
-- whether the level came from the title or the opening lines. Returns the rows that break it.
select posting_key, title, seniority, years_required, pay_vs_similar_pct, reach
from {{ ref('mart_new_postings') }}
where (years_required is null and reach = 'Within reach')
   or (pay_vs_similar_pct >= {{ var('pay_stretch_pct') }} and reach <> 'Stretch')
   or seniority in ('Staff / principal', 'Director+')
