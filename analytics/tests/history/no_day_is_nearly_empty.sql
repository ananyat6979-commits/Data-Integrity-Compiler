-- The blizzard of 23 February 2026 left 26% of a usual Monday, and Christmas about 40%. Below 20%,
-- rides are missing from the file.
select file_month, thinnest_day, thinnest_day_percent
from {{ ref('file_checks') }}
where thinnest_day_percent < 20 and file_month not in ({{ known_gaps() }})
