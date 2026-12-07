with expected as (
    select
        source_file_id,
        source_sha256,
        event_date,
        gross_sales_amount,
        cancellation_signed_amount,
        net_transaction_amount,
        transaction_row_count,
        missing_customer_id_row_count,
        missing_customer_id_row_count::numeric
            / nullif(transaction_row_count, 0) as missing_customer_id_share,
        'EVENT_DATE_TRANSACTION_AMOUNT_NOT_ACCOUNTING_REVENUE'::text
            as revenue_interpretation,
        'CANCELLATION_CANDIDATES_ARE_NOT_CONFIRMED_RETURNS'::text
            as cancellation_interpretation
    from {{ ref('mart_revenue_daily') }}
), actual as (
    select
        source_file_id,
        source_sha256,
        event_date,
        gross_sales_amount,
        cancellation_signed_amount,
        net_transaction_amount,
        transaction_row_count,
        missing_customer_id_row_count,
        missing_customer_id_share,
        revenue_interpretation,
        cancellation_interpretation
    from {{ ref('bi_sales_daily') }}
)
select
    coalesce(expected.source_file_id, actual.source_file_id) as source_file_id,
    coalesce(expected.event_date, actual.event_date) as event_date
from expected
full outer join actual
  using (source_file_id, event_date)
where expected.source_sha256 is distinct from actual.source_sha256
   or expected.gross_sales_amount is distinct from actual.gross_sales_amount
   or expected.cancellation_signed_amount is distinct from actual.cancellation_signed_amount
   or expected.net_transaction_amount is distinct from actual.net_transaction_amount
   or expected.transaction_row_count is distinct from actual.transaction_row_count
   or expected.missing_customer_id_row_count is distinct from actual.missing_customer_id_row_count
   or expected.missing_customer_id_share is distinct from actual.missing_customer_id_share
   or expected.revenue_interpretation is distinct from actual.revenue_interpretation
   or expected.cancellation_interpretation is distinct from actual.cancellation_interpretation
