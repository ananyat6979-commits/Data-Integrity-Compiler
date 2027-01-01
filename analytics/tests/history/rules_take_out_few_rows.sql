-- The rules of January 2024 took out 3% of that file and 11% of November 2025, and nothing said so.
select file_month, file_rows, refunds, refund_percent
from {{ ref('file_checks') }}
where refund_percent > 5
