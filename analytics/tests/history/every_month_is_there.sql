select min(file_month) as first_month, max(file_month) as last_month, count(*) as files
from {{ ref('file_checks') }}
having count(*) <> {{ dbt.datediff('min(file_month)', 'max(file_month)', 'month') }} + 1
