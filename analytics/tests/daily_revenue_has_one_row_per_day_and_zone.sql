select pickup_date, zone_id, count(*) as copies
from {{ ref('daily_zone_revenue') }}
group by pickup_date, zone_id
having count(*) > 1
