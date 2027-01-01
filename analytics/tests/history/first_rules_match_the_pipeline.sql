-- The rules are written twice, in the pipeline and in stg_rides. Both have to leave the same rows.
select runs.file_month, runs.rows_left, sum(days.rides_by_first_rules) as rows_left_here
from {{ ref('pipeline_runs') }} as runs
inner join {{ ref('rides_by_day') }} as days on runs.file_month = days.file_month
group by runs.file_month, runs.file_rows, runs.rows_left
having runs.rows_left <> sum(days.rides_by_first_rules) or runs.file_rows <> sum(days.file_rows)
