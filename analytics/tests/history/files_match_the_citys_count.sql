-- The city also reports how many trips there were. 5% is the gap at which I'd want to know why.
select file_month, rides, city_rides, vs_city_percent
from {{ ref('file_checks') }}
where abs(vs_city_percent) > 5 and file_month not in ({{ known_gaps() }})
