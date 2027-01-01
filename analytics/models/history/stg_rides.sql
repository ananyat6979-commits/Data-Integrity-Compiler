{{ config(materialized='view') }}

select
    file_name,
    cast(left(right(file_name, 15), 7) || '-01' as date) as file_month,
    cast(tpep_pickup_datetime as date) as pickup_date,
    pulocationid as pickup_zone_id,
    dolocationid as dropoff_zone_id,
    -- Payment type 0 is the city's code for a ride sold in an app at a price fixed beforehand.
    case when payment_type = 0 then 'app' else 'meter' end as booked_by,
    case
        when request_source like 'HV0003%' then 'Uber'
        when request_source like 'HV0005%' then 'Lyft'
        when request_source is not null then 'other'
    end as sent_by,
    -- On the meter, a fare below zero takes back another row. In the apps it was a mistake in the
    -- files of 2025, and the ride took place.
    fare_amount < 0 and coalesce(payment_type, -1) <> 0 as is_refund,
    fare_amount >= 0 and trip_distance > 0 as passes_first_rules,
    coalesce(cbd_congestion_fee, 0) > 0 as paid_charge,
    case when fare_amount >= 0 then cast(fare_amount as decimal(18, 2)) end as fare_usd
from {{ source('raw', 'taxi_rides') }}
