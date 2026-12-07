{{ config(
    alias='revenue_daily',
    materialized='incremental',
    incremental_strategy='delete+insert',
    unique_key=['source_file_id', 'event_date'],
    indexes=[
      {'columns': ['source_file_id', 'event_date'], 'unique': true}
    ]
) }}

-- Event-date transaction revenue by immutable source snapshot.
-- This is not accounting revenue and does not match cancellations to sales.
-- Limitation: if a source snapshot contains only QUARANTINE/ADJUSTMENT rows and
-- no SALE/CANCELLATION rows, no mart row is emitted and subsequent incremental
-- runs will re-check that snapshot until a mart build manifest exists.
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
