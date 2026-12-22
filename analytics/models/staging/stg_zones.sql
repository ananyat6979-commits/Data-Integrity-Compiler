select
    cast("LocationID" as integer) as zone_id,
    "Zone" as zone_name,
    "Borough" as borough
from {{ source('tlc', 'taxi_zone_lookup') }}
