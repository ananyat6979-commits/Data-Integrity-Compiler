-- A few trips in the TLC files carry a wrong or neighbouring date. Worth seeing, not worth stopping for.
{{ config(severity='warn') }}

select pickup_date, zone_id, trip_count
from {{ ref('daily_zone_revenue') }}
where not in_source_month
