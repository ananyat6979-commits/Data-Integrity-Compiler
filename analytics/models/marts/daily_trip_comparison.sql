with days as (
    select
        pickup_date,
        dayname(pickup_date) as weekday,
        cast(sum(trip_count) as bigint) as trip_count
    from {{ ref('daily_zone_revenue') }}
    where in_source_month
    group by pickup_date
),

compared as (
    select
        *,
        lag(trip_count) over (order by pickup_date) as day_before,
        avg(trip_count) over (
            partition by weekday
            rows between unbounded preceding and unbounded following
            exclude current row
        ) as usual
    from days
)

select
    pickup_date,
    weekday,
    trip_count,
    round(100.0 * trip_count / day_before - 100, 1) as vs_day_before_percent,
    round(100.0 * trip_count / usual - 100, 1) as vs_usual_percent
from compared
