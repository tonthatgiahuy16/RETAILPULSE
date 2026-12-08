{{ config(
    alias='sales_daily',
    materialized='view'
) }}

-- Thin BI daily projection over the dbt-owned incremental revenue mart.
-- Does not re-aggregate revenue; preserves interpretation guardrails.
select
    revenue.source_file_id,
    revenue.source_sha256,
    revenue.event_date,
    revenue.gross_sales_amount,
    revenue.cancellation_signed_amount,
    revenue.net_transaction_amount,
    revenue.transaction_row_count,
    revenue.missing_customer_id_row_count,
    revenue.missing_customer_id_row_count::numeric
        / nullif(revenue.transaction_row_count, 0) as missing_customer_id_share,
    revenue.fx_rate_gbp_usd,
    revenue.fx_rate_date,
    revenue.gross_sales_amount_usd,
    revenue.cancellation_signed_amount_usd,
    revenue.net_transaction_amount_usd,
    'EVENT_DATE_TRANSACTION_AMOUNT_NOT_ACCOUNTING_REVENUE'::text
        as revenue_interpretation,
    'CANCELLATION_CANDIDATES_ARE_NOT_CONFIRMED_RETURNS'::text
        as cancellation_interpretation
from {{ ref('mart_revenue_daily') }} as revenue
