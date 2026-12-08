-- One row per posting, with the business rules applied once.
select
    concat(source, ':', posting_id)                       as posting_key,
    source,
    posting_id,
    company,
    title,
    department,
    team,
    location,
    is_remote,
    workplace_type,
    employment_type,
    url,
    published_at,
    description_text,
    salary_min,
    salary_max,
    salary_currency,
    salary_interval,
    salary_source,
    first_seen,
    last_seen,
    -- A board we no longer pull can't close its jobs, so they stop counting as open.
    is_open and board_enabled                             as is_open,
    -- ...and count as closed on the last day we saw them.
    case when board_enabled then closed_on else coalesce(closed_on, last_seen) end as closed_on,
    {{ is_us_location('location') }}                      as is_us,
    {{ role_family('title') }}                            as role_family,
    -- The title's level; when the title gives none, the level the opening lines state.
    case
        when {{ seniority('title') }} <> 'Mid or not stated' then {{ seniority('title') }}
        when level_hit rlike '(?i)\\b(staff|principal)\\b' then 'Staff / principal'
        when level_hit <> '' then 'Senior'
        else 'Mid or not stated'
    end                                                   as seniority,
    case
        when {{ seniority('title') }} <> 'Mid or not stated' then 'title'
        when level_hit <> '' then 'description'
    end                                                   as seniority_source,
    nullif(level_hit, '')                                 as level_in_description,
    {{ is_intern('title', 'employment_type') }}           as is_intern,
    {{ is_target_level('title') }}
        and not level_hit rlike '(?i)\\b(staff|principal)\\b' as is_target_level,
    {{ years_required('description_text') }}              as years_required,
    {{ with_context('description_text', 'visa_hit') }}    as visa_blocker_match,
    visa_hit <> ''                                        as has_visa_blocker,
    {{ with_context('description_text', 'perm_hit') }}    as perm_ad_match,
    perm_hit <> ''                                        as is_perm_style_ad,
    coalesce(employment_type, 'FullTime') in ('FullTime', 'Contract')
        and not {{ is_intern('title', 'employment_type') }} as is_fte_or_contract,
    -- Yearly USD salary where the board gives one; hourly is scaled by 2,080 hours.
    case
        when coalesce(salary_currency, 'USD') <> 'USD' then null
        when upper(salary_interval) in ('YEAR', 'YEARLY', 'ANNUAL') then salary_min
        when upper(salary_interval) in ('HOUR', 'HOURLY') then salary_min * 2080
    end                                                   as salary_min_yearly_usd,
    case
        when coalesce(salary_currency, 'USD') <> 'USD' then null
        when upper(salary_interval) in ('YEAR', 'YEARLY', 'ANNUAL') then salary_max
        when upper(salary_interval) in ('HOUR', 'HOURLY') then salary_max * 2080
    end                                                   as salary_max_yearly_usd,
    datediff(coalesce(closed_on, last_seen), first_seen)  as days_open
from (
    -- Each regex runs once per posting.
    select
        p.*,
        coalesce(c.enabled, true)                                                      as board_enabled,
        regexp_extract(coalesce(description_text, ''), {{ visa_blocker_regex() }}, 1) as visa_hit,
        regexp_extract(coalesce(description_text, ''), {{ perm_ad_regex() }}, 1)       as perm_hit,
        regexp_extract(substring(coalesce(description_text, ''), 1, 500),
                       {{ description_level_regex() }}, 0)                             as level_hit
    from {{ source('silver', 'postings') }} as p
    left join {{ ref('companies') }} as c on c.slug = p.company
)
