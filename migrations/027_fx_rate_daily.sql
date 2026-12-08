-- Slice 3: raw daily FX rates landed from Frankfurter via MinIO.
-- Grain: one (base_currency, quote_currency, rate_date) rate row.

create schema if not exists raw;

create table if not exists raw.fx_rate_daily (
    base_currency text not null,
    quote_currency text not null,
    rate_date date not null,
    rate numeric(18, 8) not null check (rate > 0),
    source_uri text not null,
    request_url text not null,
    raw_sha256 char(64) not null,
    fetched_at timestamptz not null,
    ingested_at timestamptz not null default now(),
    primary key (base_currency, quote_currency, rate_date)
);

create index if not exists ix_raw_fx_rate_daily_lookup
    on raw.fx_rate_daily (base_currency, quote_currency, rate_date desc);
