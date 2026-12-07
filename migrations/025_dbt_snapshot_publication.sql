-- Slice 3B: explicit dbt snapshot publication gate.
-- Raw ingestion SUCCEEDED does not prove dbt staging, revenue mart, and BI
-- projections succeeded and reconciled. BI cutover views must gate on
-- status = 'PUBLISHED' in this table.

create table if not exists ops.dbt_snapshot_publication (
    publication_id bigint generated always as identity primary key,
    source_file_id bigint not null references ops.source_file(source_file_id),
    dbt_run_id text not null,
    status text not null check (status in ('PUBLISHED', 'FAILED')),
    staging_row_count bigint not null check (staging_row_count >= 0),
    revenue_mart_row_count bigint not null check (revenue_mart_row_count >= 0),
    published_at timestamptz,
    recorded_at timestamptz not null default now(),
    failure_reason text,
    check (
        (status = 'PUBLISHED' and published_at is not null)
        or (status = 'FAILED' and published_at is null)
    )
);

create unique index if not exists ux_dbt_snapshot_publication_one_published_per_source
    on ops.dbt_snapshot_publication (source_file_id)
    where status = 'PUBLISHED';
