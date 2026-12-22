select
    source_row_ordinal as trip_id,
    pickup_date,
    pickup_zone as zone_id,
    fare_decimal as fare_usd
from {{ source('published', 'trip_enriched') }}
