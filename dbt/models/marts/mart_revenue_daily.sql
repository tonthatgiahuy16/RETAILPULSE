{{ config(
    alias='revenue_daily',
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key=['source_file_id', 'event_date'],
    indexes=[
      {'columns': ['source_file_id', 'event_date'], 'unique': true}
    ]
) }}

-- Event-date transaction revenue by immutable source snapshot, enriched with
-- as-of GBP->USD FX rate (latest rate_date <= event_date for weekends/holidays).
-- This is not accounting revenue and does not match cancellations to sales.
with daily_gbp as (
    select
        stg.source_file_id,
        stg.source_sha256,
        stg.invoice_at::date as event_date,
        sum(case when stg.transaction_class = 'SALE' then stg.quantity * stg.unit_price else 0 end)
            as gross_sales_amount,
        sum(case when stg.transaction_class = 'CANCELLATION' then stg.quantity * stg.unit_price else 0 end)
            as cancellation_signed_amount,
        sum(stg.quantity * stg.unit_price) as net_transaction_amount,
        count(*) as transaction_row_count,
        count(*) filter (where stg.is_missing_customer_id) as missing_customer_id_row_count
    from {{ ref('stg_online_retail_transaction') }} as stg
    where stg.transaction_class in ('SALE', 'CANCELLATION')
    {% if is_incremental() %}
      and not exists (
          select 1
          from {{ this }} as target
          where target.source_file_id = stg.source_file_id
      )
    {% endif %}
    group by
        stg.source_file_id,
        stg.source_sha256,
        stg.invoice_at::date
)
select
    daily_gbp.source_file_id,
    daily_gbp.source_sha256,
    daily_gbp.event_date,
    daily_gbp.gross_sales_amount,
    daily_gbp.cancellation_signed_amount,
    daily_gbp.net_transaction_amount,
    daily_gbp.transaction_row_count,
    daily_gbp.missing_customer_id_row_count,
    fx.rate as fx_rate_gbp_usd,
    fx.rate_date as fx_rate_date,
    round(daily_gbp.gross_sales_amount * fx.rate, 2) as gross_sales_amount_usd,
    round(daily_gbp.cancellation_signed_amount * fx.rate, 2) as cancellation_signed_amount_usd,
    round(daily_gbp.net_transaction_amount * fx.rate, 2) as net_transaction_amount_usd
from daily_gbp
left join lateral (
    select
        fx_rate.rate,
        fx_rate.rate_date
    from {{ ref('stg_fx_rate_daily') }} as fx_rate
    where fx_rate.base_currency = 'GBP'
      and fx_rate.quote_currency = 'USD'
      and fx_rate.rate_date <= daily_gbp.event_date
    order by fx_rate.rate_date desc
    limit 1
) as fx on true
