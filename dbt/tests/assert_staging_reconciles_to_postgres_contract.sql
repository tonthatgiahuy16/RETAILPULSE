with expected as (
    select
        source_file_id,
        sheet_name,
        source_row_number,
        quantity,
        invoice_at,
        unit_price,
        transaction_class,
        quarantine_reason,
        cancellation_match_status
    from {{ source('postgres_staging_contract', 'online_retail_transaction') }}
), actual as (
    select
        source_file_id,
        sheet_name,
        source_row_number,
        quantity,
        invoice_at,
        unit_price,
        transaction_class,
        quarantine_reason,
        cancellation_match_status
    from {{ ref('stg_online_retail_transaction') }}
)
select
    coalesce(expected.source_file_id, actual.source_file_id) as source_file_id,
    coalesce(expected.sheet_name, actual.sheet_name) as sheet_name,
    coalesce(expected.source_row_number, actual.source_row_number) as source_row_number
from expected
full outer join actual
  using (source_file_id, sheet_name, source_row_number)
where expected.quantity is distinct from actual.quantity
   or expected.invoice_at is distinct from actual.invoice_at
   or expected.unit_price is distinct from actual.unit_price
   or expected.transaction_class is distinct from actual.transaction_class
   or expected.quarantine_reason is distinct from actual.quarantine_reason
   or expected.cancellation_match_status is distinct from actual.cancellation_match_status
