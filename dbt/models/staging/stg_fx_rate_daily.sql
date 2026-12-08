{{ config(
    alias='fx_rate_daily',
    materialized='view'
) }}

-- Typed daily FX rates landed from Frankfurter via MinIO.
-- Grain: (base_currency, quote_currency, rate_date).
select
    upper(btrim(base_currency))::text as base_currency,
    upper(btrim(quote_currency))::text as quote_currency,
    rate_date::date as rate_date,
    rate::numeric(18, 8) as rate,
    source_uri,
    request_url,
    raw_sha256,
    fetched_at,
    ingested_at
from {{ source('raw', 'fx_rate_daily') }}
where rate > 0
