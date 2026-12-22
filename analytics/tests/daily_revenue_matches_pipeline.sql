-- Two separate calculations of the same numbers. Any day and zone where they differ is returned.
select
    pickup_date,
    zone_id,
    marts.trip_count as mart_trips,
    pipeline.trip_count as pipeline_trips,
    marts.fare_revenue_usd as mart_revenue,
    pipeline.revenue as pipeline_revenue
from {{ ref('daily_zone_revenue') }} as marts
full outer join (
    select * rename (pickup_zone as zone_id)
    from {{ source('published', 'daily_zone_metrics') }}
) as pipeline using (pickup_date, zone_id)
where
    marts.trip_count is distinct from pipeline.trip_count
    or marts.fare_revenue_usd is distinct from pipeline.revenue
    or marts.average_fare_usd is distinct from pipeline.average_fare
