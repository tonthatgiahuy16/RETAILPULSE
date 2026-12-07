-- A published source snapshot has one original successful ingestion batch.
-- This makes dbt's direct snapshot-to-batch join deterministic.
create unique index if not exists ux_ingestion_batch_one_successful_per_source
    on ops.ingestion_batch (source_file_id)
    where status = 'SUCCEEDED';
