with source_month as (
    -- One run reads one monthly file, so the month with the most trips is the file's month.
    select date_trunc('month', pickup_date) as month_start
    from {{ ref('stg_trips') }}
    group by 1
    order by count(*) desc, 1
    limit 1
)

select
    trips.pickup_date,
    trips.zone_id,
    zones.zone_name,
    zones.borough,
    count(*) as trip_count,
    cast(sum(trips.fare_usd) as decimal(18, 2)) as fare_revenue_usd,
    cast(avg(trips.fare_usd) as decimal(18, 6)) as average_fare_usd,
    date_trunc('month', trips.pickup_date) = source_month.month_start as in_source_month
from {{ ref('stg_trips') }} as trips
inner join {{ ref('stg_zones') }} as zones on trips.zone_id = zones.zone_id
cross join source_month
group by all
