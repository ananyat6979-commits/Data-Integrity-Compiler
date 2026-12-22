select
    cast(date_trunc('month', pickup_date) as date) as month_start,
    borough,
    cast(sum(trip_count) as bigint) as trip_count,
    cast(sum(fare_revenue_usd) as decimal(18, 2)) as fare_revenue_usd,
    cast(sum(fare_revenue_usd) / sum(trip_count) as decimal(18, 2)) as average_fare_usd,
    cast(
        100 * sum(fare_revenue_usd) / nullif(sum(sum(fare_revenue_usd)) over (), 0)
        as decimal(5, 2)
    ) as revenue_share_percent
from {{ ref('daily_zone_revenue') }}
where in_source_month
group by 1, 2
