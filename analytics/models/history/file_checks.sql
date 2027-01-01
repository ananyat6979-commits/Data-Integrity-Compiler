with files as (
    select
        file_month,
        sum(file_rows) as file_rows,
        sum(refunds) as refunds,
        sum(rides) as rides,
        sum(rides_by_first_rules) as rides_by_first_rules
    from {{ ref('rides_by_day') }}
    group by file_month
),

days as (
    select file_month, pickup_date, sum(rides) as rides
    from {{ ref('rides_by_day') }}
    where date_trunc('month', pickup_date) = file_month
    group by file_month, pickup_date
),

compared_days as (
    select
        file_month,
        pickup_date,
        100.0 * rides / median(rides) over (
            partition by file_month, dayofweek(pickup_date)
        ) as percent_of_usual
    from days
),

thinnest as (
    select file_month, pickup_date as thinnest_day, percent_of_usual as thinnest_day_percent
    from compared_days
    -- The earlier day wins a tie, so that DuckDB and Snowflake name the same one.
    qualify row_number() over (partition by file_month order by percent_of_usual, pickup_date) = 1
)

select
    files.file_month,
    cast(files.file_rows as bigint) as file_rows,
    cast(files.refunds as bigint) as refunds,
    cast(files.rides as bigint) as rides,
    cast(city.rides_per_day * day(last_day(files.file_month)) as bigint) as city_rides,
    round(100.0 * files.rides / (city.rides_per_day * day(last_day(files.file_month))) - 100, 1)
        as vs_city_percent,
    round(100.0 * files.refunds / files.file_rows, 1) as refund_percent,
    round(100.0 - 100.0 * files.rides_by_first_rules / files.file_rows, 1) as first_rules_lost_percent,
    thinnest.thinnest_day,
    round(thinnest.thinnest_day_percent, 1) as thinnest_day_percent
from files
inner join thinnest on files.file_month = thinnest.file_month
left join {{ ref('city_daily_rides') }} as city on files.file_month = city.file_month
