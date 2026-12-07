{{ config(
    alias='eligible_sale_line',
    materialized='view'
) }}

-- SALE-only intermediate view for downstream customer and sales-line analysis.
-- Revenue marts must NOT read from this view because they also require
-- CANCELLATION rows.
select
    source_file_id,
    source_sha256,
    sheet_name,
    source_row_number,
    invoice_no,
    stock_code,
    customer_id,
    is_missing_customer_id,
    invoice_at,
    invoice_at::date as event_date,
    quantity,
    unit_price,
    quantity * unit_price as sales_amount,
    transaction_class
from {{ ref('stg_online_retail_transaction') }}
where transaction_class = 'SALE'
