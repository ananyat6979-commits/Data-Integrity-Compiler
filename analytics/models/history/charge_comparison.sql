-- Did the rides that pay the congestion charge develop differently from the rides next door? The
-- charge began on 5 January 2025. The year before tests the method: nothing began then, so a gap of
-- that size says nothing about the charge.
with days as (
    select
        file_month,
        pickup_date,
        sum(rides) as rides,
        median(sum(rides)) over (partition by file_month, dayofweek(pickup_date)) as usual
    from {{ ref('rides_by_day') }}
    where date_trunc('month', pickup_date) = file_month
    group by file_month, pickup_date
),

-- Each day goes with the same date a year before. Both have to be there and complete.
pairs as (
    select
        year(later.pickup_date) as compared_year,
        later.pickup_date as later_day,
        earlier.pickup_date as earlier_day
    from days as later
    inner join days as earlier
        on cast({{ dbt.dateadd('year', -1, 'later.pickup_date') }} as date) = earlier.pickup_date
    where
        later.rides >= 0.2 * later.usual
        and earlier.rides >= 0.2 * earlier.usual
        and dayofyear(later.pickup_date) >= 5
),

compared_days as (
    select compared_year, later_day as pickup_date, true as is_later from pairs
    union all
    select compared_year, earlier_day as pickup_date, false as is_later from pairs
),

zones as (
    select
        compared_days.compared_year,
        rides.booked_by,
        zone_list.area,
        rides.pickup_zone_id,
        sum(case when compared_days.is_later then rides.rides end) as rides_later,
        sum(case when not compared_days.is_later then rides.rides end) as rides_earlier
    from {{ ref('rides_by_day') }} as rides
    inner join compared_days on rides.pickup_date = compared_days.pickup_date
    inner join {{ ref('compared_zones') }} as zone_list on rides.pickup_zone_id = zone_list.zone_id
    -- A ride that starts next door and ends in a charged zone pays too, so it is left out.
    where
        date_trunc('month', rides.pickup_date) = rides.file_month
        and (zone_list.area = 'charged' or rides.route = 'outside')
    group by all
),

areas as (
    select
        compared_year,
        booked_by,
        area,
        count(*) as zone_count,
        sum(rides_later) as rides_later,
        sum(rides_earlier) as rides_earlier,
        avg(100.0 * rides_later / rides_earlier - 100) as growth,
        var_samp(100.0 * rides_later / rides_earlier - 100) / count(*) as growth_error
    from zones
    where rides_earlier > 0
    group by all
)

select
    charged.compared_year,
    charged.booked_by,
    cast(charged.rides_earlier as bigint) as charged_rides_earlier,
    cast(charged.rides_later as bigint) as charged_rides_later,
    cast(next_door.rides_earlier as bigint) as next_door_rides_earlier,
    cast(next_door.rides_later as bigint) as next_door_rides_later,
    round(charged.growth, 1) as charged_growth_percent,
    round(next_door.growth, 1) as next_door_growth_percent,
    round(charged.growth - next_door.growth, 1) as gap_points,
    round(2 * sqrt(charged.growth_error + next_door.growth_error), 1) as margin_points
from areas as charged
inner join areas as next_door
    on charged.compared_year = next_door.compared_year
    and charged.booked_by = next_door.booked_by
where charged.area = 'charged' and next_door.area = 'next door'
