select source_file_id
from {{ source('ops', 'ingestion_batch') }}
where status = 'SUCCEEDED'
group by 1
having count(*) > 1
