with months as (
    select
        file_month,
        sum(rides) as rides,
        sum(case when booked_by = 'meter' then rides else 0 end) as meter_rides,
        sum(case when booked_by = 'app' then rides else 0 end) as app_rides,
        sum(case when sent_by = 'Uber' then rides else 0 end) as uber_rides,
        sum(case when sent_by = 'Lyft' then rides else 0 end) as lyft_rides,
        count(sent_by) > 0 as sender_known
    from {{ ref('rides_by_day') }}
    group by file_month
)

select
    file_month,
    cast(rides as bigint) as rides,
    cast(meter_rides as bigint) as meter_rides,
    cast(app_rides as bigint) as app_rides,
    round(100.0 * app_rides / rides, 1) as app_share_percent,
    round(100.0 * rides / lag(rides, 12) over (order by file_month) - 100, 1) as rides_vs_year_before,
    round(100.0 * meter_rides / lag(meter_rides, 12) over (order by file_month) - 100, 1)
        as meter_vs_year_before,
    -- The city has recorded which company sent a ride since June 2026.
    case when sender_known then cast(uber_rides as bigint) end as uber_rides,
    case when sender_known then cast(lyft_rides as bigint) end as lyft_rides
from months
