-- Slice 3C: cut over bi.sales_daily from migration 003 mart.revenue_daily to
-- the dbt-owned projection analytics_bi.sales_daily, gated by
-- ops.dbt_snapshot_publication.status = 'PUBLISHED'.
-- Migration 003 (mart.revenue_daily) remains intact for reconciliation and
-- instant rollback until a later retirement slice.

create schema if not exists analytics_marts;
create schema if not exists analytics_bi;

do $$
begin
    if to_regclass('analytics_marts.revenue_daily') is null then
        execute $bootstrap_mart$
            create view analytics_marts.revenue_daily as
            select
                source_file_id,
                source_sha256,
                event_date,
                gross_sales_amount,
                cancellation_signed_amount,
                net_transaction_amount,
                transaction_row_count,
                missing_customer_id_row_count
            from mart.revenue_daily
            where false
        $bootstrap_mart$;
    end if;

    if to_regclass('analytics_bi.sales_daily') is null then
        execute $bootstrap$
            create view analytics_bi.sales_daily as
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
            from mart.revenue_daily
            where false
        $bootstrap$;
    end if;
end
$$;

create or replace view bi.sales_daily as
select
    daily.source_file_id,
    daily.source_sha256,
    daily.event_date,
    daily.gross_sales_amount,
    daily.cancellation_signed_amount,
    daily.net_transaction_amount,
    daily.transaction_row_count,
    daily.missing_customer_id_row_count,
    daily.missing_customer_id_share,
    daily.revenue_interpretation,
    daily.cancellation_interpretation
from analytics_bi.sales_daily as daily
where exists (
    select 1
    from ops.dbt_snapshot_publication as pub
    where pub.source_file_id = daily.source_file_id
      and pub.status = 'PUBLISHED'
);
