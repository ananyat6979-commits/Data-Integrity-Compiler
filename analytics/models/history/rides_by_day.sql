{{ config(materialized='incremental', incremental_strategy='append') }}

-- A new month reads only its own file. The name has to be written into the query, because Snowflake
-- can't skip data for a value that it only finds out while the query runs.
{% if is_incremental() %}
    {% set last_file = run_query('select max(file_name) from ' ~ this).columns[0].values()[0] %}
{% endif %}

select
    rides.file_name,
    rides.file_month,
    rides.pickup_date,
    rides.pickup_zone_id,
    case
        when start_zone.zone_id is not null and end_zone.zone_id is not null then 'inside'
        when start_zone.zone_id is not null or end_zone.zone_id is not null then 'across'
        else 'outside'
    end as route,
    rides.booked_by,
    rides.sent_by,
    count(*) as file_rows,
    count_if(rides.is_refund) as refunds,
    count_if(not rides.is_refund) as rides,
    count_if(rides.passes_first_rules) as rides_by_first_rules,
    count_if(rides.paid_charge and not rides.is_refund) as charged_rides,
    cast(sum(rides.fare_usd) as decimal(18, 2)) as fares_usd
from {{ ref('stg_rides') }} as rides
left join {{ ref('compared_zones') }} as start_zone
    on rides.pickup_zone_id = start_zone.zone_id and start_zone.area = 'charged'
left join {{ ref('compared_zones') }} as end_zone
    on rides.dropoff_zone_id = end_zone.zone_id and end_zone.area = 'charged'
{% if is_incremental() %}
where rides.file_name > '{{ last_file }}'
{% endif %}
group by all
