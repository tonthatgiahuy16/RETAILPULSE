-- Slice 4: monthly batch publication gate tracking retail + FX + dbt gates.

create schema if not exists ops;

create table if not exists ops.monthly_batch_publication (
    publication_id bigint generated always as identity primary key,
    batch_month text not null check (batch_month ~ '^[0-9]{4}-[0-9]{2}$'),
    retail_source_file_id bigint not null references ops.source_file(source_file_id),
    fx_raw_sha256 char(64) not null,
    dag_run_id text not null,
    status text not null check (status in ('PUBLISHED', 'FAILED')),
    retail_row_count bigint not null check (retail_row_count >= 0),
    fx_rate_count bigint not null check (fx_rate_count >= 0),
    dbt_mart_row_count bigint not null check (dbt_mart_row_count >= 0),
    published_at timestamptz,
    recorded_at timestamptz not null default now(),
    failure_reason text,
    check (
        (status = 'PUBLISHED' and published_at is not null)
        or (status = 'FAILED' and published_at is null)
    )
);

create unique index if not exists ux_monthly_batch_publication_one_published_per_month
    on ops.monthly_batch_publication (batch_month)
    where status = 'PUBLISHED';
