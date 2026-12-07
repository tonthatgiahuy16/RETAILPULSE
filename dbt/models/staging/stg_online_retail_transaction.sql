{{ config(
    alias='online_retail_transaction',
    materialized='incremental',
    incremental_strategy='append',
    indexes=[
      {
        'columns': ['source_file_id', 'sheet_name', 'source_row_number'],
        'unique': true
      },
      {
        'columns': ['source_file_id', 'transaction_class']
      }
    ]
) }}

-- This relation is append-only by immutable source snapshot. A snapshot is
-- eligible only after its original ingestion batch is reconciled as SUCCEEDED.
-- Keep parsing self-contained so this model does not depend on migration 002.
with published_source_files as (
    select
        source_file.source_file_id,
        source_file.sha256 as source_sha256,
        source_file.source_retrieved_at,
        ingestion_batch.batch_id as successful_ingestion_batch_id
    from {{ source('ops', 'source_file') }} as source_file
    join {{ source('ops', 'ingestion_batch') }} as ingestion_batch
      on ingestion_batch.source_file_id = source_file.source_file_id
     and ingestion_batch.status = 'SUCCEEDED'
     and ingestion_batch.committed_row_count = source_file.expected_row_count
    {% if is_incremental() %}
      and not exists (
          select 1
          from {{ this }} as existing
          where existing.source_file_id = source_file.source_file_id
      )
    {% endif %}
), raw_rows as (
    select
        raw_line.source_file_id,
        published_source_files.source_sha256,
        published_source_files.source_retrieved_at,
        raw_line.sheet_name,
        raw_line.source_row_number,
        raw_line.first_ingestion_batch_id,
        raw_line.ingested_at,
        raw_line.invoice_no_raw,
        nullif(btrim(raw_line.invoice_no_raw), '') as invoice_no,
        raw_line.stock_code_raw,
        nullif(btrim(raw_line.stock_code_raw), '') as stock_code,
        raw_line.description_raw,
        nullif(btrim(raw_line.description_raw), '') as description,
        raw_line.quantity_raw,
        nullif(btrim(raw_line.quantity_raw), '') as quantity_text,
        raw_line.invoice_date_raw,
        nullif(btrim(raw_line.invoice_date_raw), '') as invoice_date_text,
        raw_line.unit_price_raw,
        nullif(btrim(raw_line.unit_price_raw), '') as unit_price_text,
        raw_line.customer_id_raw,
        nullif(btrim(raw_line.customer_id_raw), '') as customer_id,
        raw_line.country_raw,
        nullif(btrim(raw_line.country_raw), '') as country
    from {{ source('raw', 'online_retail_line') }} as raw_line
    join published_source_files
      on published_source_files.source_file_id = raw_line.source_file_id
     and published_source_files.successful_ingestion_batch_id = raw_line.first_ingestion_batch_id
), typed as (
    select
        raw_rows.*,
        case
            when quantity_text ~ '^[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?$'
                then quantity_text::numeric
        end as quantity,
        case
            when unit_price_text ~ '^[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?$'
                then unit_price_text::numeric
        end as unit_price,
        case
            when invoice_date_text ~ '^(?:(?:[0-9]{4}-(?:(?:01|03|05|07|08|10|12)-(?:0[1-9]|[12][0-9]|3[01])|(?:04|06|09|11)-(?:0[1-9]|[12][0-9]|30)|02-(?:0[1-9]|1[0-9]|2[0-8])))|(?:(?:[0-9]{2}(?:0[48]|[2468][048]|[13579][26])|(?:0[48]|[2468][048]|[13579][26])00)-02-29))[ T](?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](?:\.[0-9]{1,6})?$'
                then invoice_date_text::timestamp without time zone
        end as invoice_at
    from raw_rows
), classified as (
    select
        typed.*,
        (customer_id is null) as is_missing_customer_id,
        (description is null) as is_missing_description,
        (quantity < 0) as is_negative_quantity,
        (unit_price <= 0) as is_nonpositive_unit_price,
        (upper(invoice_no) like 'C%') as is_cancellation_invoice,
        case
            when invoice_no is null
              or quantity is null
              or invoice_at is null
              or unit_price is null
                then 'QUARANTINE'
            when upper(invoice_no) like 'C%'
                then 'CANCELLATION'
            when quantity < 0
                then 'ADJUSTMENT'
            else 'SALE'
        end as transaction_class
    from typed
)
select
    source_file_id,
    source_sha256,
    source_retrieved_at,
    sheet_name,
    source_row_number,
    first_ingestion_batch_id,
    ingested_at,
    invoice_no_raw,
    invoice_no,
    stock_code_raw,
    stock_code,
    description_raw,
    description,
    quantity_raw,
    quantity,
    invoice_date_raw,
    invoice_at,
    unit_price_raw,
    unit_price,
    customer_id_raw,
    customer_id,
    country_raw,
    country,
    is_missing_customer_id,
    is_missing_description,
    is_negative_quantity,
    is_nonpositive_unit_price,
    is_cancellation_invoice,
    transaction_class,
    case
        when transaction_class = 'QUARANTINE' then concat_ws(
            '; ',
            case when invoice_no is null then 'MISSING_OR_INVALID_INVOICE' end,
            case when quantity is null then 'MISSING_OR_INVALID_QUANTITY' end,
            case when invoice_at is null then 'MISSING_OR_INVALID_INVOICE_DATE' end,
            case when unit_price is null then 'MISSING_OR_INVALID_UNIT_PRICE' end
        )
    end as quarantine_reason,
    case
        when is_cancellation_invoice then 'NOT_EVALUATED'
        else 'NOT_APPLICABLE'
    end as cancellation_match_status
from classified
