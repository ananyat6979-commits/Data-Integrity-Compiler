-- lag() takes the row before. That is only the day before if no day is missing.
select count(*) as days, min(pickup_date) as first_day, max(pickup_date) as last_day
from {{ ref('daily_trip_comparison') }}
having count(*) <> max(pickup_date) - min(pickup_date) + 1
