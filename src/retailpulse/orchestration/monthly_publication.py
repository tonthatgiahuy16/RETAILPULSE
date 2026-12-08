"""Monthly publication gate verifying retail + FX + dbt readiness before publishing."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from retailpulse.ingestion.raw_loader import DatabaseConnection


class MonthlyGateError(RuntimeError):
    """Raised when a monthly batch fails reconciliation or dbt publication gates."""


@dataclass(frozen=True)
class MonthlyPublicationResult:
    batch_month: str
    retail_source_file_id: int
    fx_raw_sha256: str
    status: str
    retail_row_count: int
    fx_rate_count: int
    dbt_mart_row_count: int


def publish_monthly_batch(
    *,
    batch_month: str,
    retail_source_file_id: int,
    fx_raw_sha256: str,
    dag_run_id: str,
    connection_factory: Callable[[], DatabaseConnection],
) -> MonthlyPublicationResult:
    """Verify retail, FX, and dbt gates for a month, then record PUBLISHED."""

    connection = connection_factory()
    retail_row_count = 0
    fx_rate_count = 0
    dbt_mart_row_count = 0

    try:
        cursor = connection.cursor()
        try:
            # Gate 1: retail source_file has reconciled SUCCEEDED batch & matching raw count.
            cursor.execute(
                """
                select
                    sf.expected_row_count,
                    exists (
                        select 1
                        from ops.ingestion_batch as ib
                        where ib.source_file_id = sf.source_file_id
                          and ib.status = 'SUCCEEDED'
                          and ib.committed_row_count = sf.expected_row_count
                    ) as has_succeeded_batch,
                    (
                        select count(*)
                        from raw.online_retail_line as raw_line
                        where raw_line.source_file_id = sf.source_file_id
                    ) as raw_count
                from ops.source_file as sf
                where sf.source_file_id = %s
                """,
                (retail_source_file_id,),
            )
            retail_row = cursor.fetchone()
            if retail_row is None:
                raise MonthlyGateError(f"Unknown retail source_file_id {retail_source_file_id}")
            expected_rows, has_succeeded_batch, actual_raw_count = (
                int(retail_row[0]),
                bool(retail_row[1]),
                int(retail_row[2]),
            )
            if not has_succeeded_batch or actual_raw_count != expected_rows or expected_rows <= 0:
                raise MonthlyGateError(
                    f"Retail gate failed for source_file_id={retail_source_file_id}: "
                    f"expected={expected_rows}, raw={actual_raw_count}, succeeded={has_succeeded_batch}"
                )
            retail_row_count = actual_raw_count

            # Gate 2: FX raw rows exist for this month's payload hash.
            cursor.execute(
                "select count(*) from raw.fx_rate_daily where raw_sha256 = %s",
                (fx_raw_sha256,),
            )
            fx_rate_count = int(cursor.fetchone()[0])
            if fx_rate_count <= 0:
                raise MonthlyGateError(
                    f"FX gate failed for batch_month={batch_month}: no rows for raw_sha256={fx_raw_sha256}"
                )

            # Gate 3: dbt staging, revenue mart, and BI projection exist with USD coverage.
            cursor.execute(
                "select count(*) from analytics_staging.online_retail_transaction where source_file_id = %s",
                (retail_source_file_id,),
            )
            staging_row_count = int(cursor.fetchone()[0])
            if staging_row_count != retail_row_count:
                raise MonthlyGateError(
                    f"dbt staging gate failed for source_file_id={retail_source_file_id}: "
                    f"staging={staging_row_count} != raw={retail_row_count}"
                )

            cursor.execute(
                """
                select
                    count(*),
                    count(*) filter (where fx_rate_gbp_usd is null or fx_rate_date > event_date)
                from analytics_bi.sales_daily
                where source_file_id = %s
                """,
                (retail_source_file_id,),
            )
            mart_row = cursor.fetchone()
            dbt_mart_row_count = int(mart_row[0])
            missing_fx_days = int(mart_row[1])
            if dbt_mart_row_count <= 0 or missing_fx_days > 0:
                raise MonthlyGateError(
                    f"dbt BI/FX gate failed for source_file_id={retail_source_file_id}: "
                    f"mart_rows={dbt_mart_row_count}, missing_fx_days={missing_fx_days}"
                )

            # Record ops.dbt_snapshot_publication idempotently.
            cursor.execute(
                """
                select 1
                from ops.dbt_snapshot_publication
                where source_file_id = %s and status = 'PUBLISHED'
                """,
                (retail_source_file_id,),
            )
            if cursor.fetchone() is None:
                cursor.execute(
                    """
                    insert into ops.dbt_snapshot_publication (
                        source_file_id, dbt_run_id, status,
                        staging_row_count, revenue_mart_row_count, published_at
                    ) values (%s, %s, 'PUBLISHED', %s, %s, now())
                    """,
                    (
                        retail_source_file_id,
                        dag_run_id,
                        staging_row_count,
                        dbt_mart_row_count,
                    ),
                )

            # Record ops.monthly_batch_publication idempotently.
            cursor.execute(
                """
                select status, retail_source_file_id, fx_raw_sha256
                from ops.monthly_batch_publication
                where batch_month = %s and status = 'PUBLISHED'
                """,
                (batch_month,),
            )
            existing_pub = cursor.fetchone()
            if existing_pub is None:
                cursor.execute(
                    """
                    insert into ops.monthly_batch_publication (
                        batch_month, retail_source_file_id, fx_raw_sha256, dag_run_id,
                        status, retail_row_count, fx_rate_count, dbt_mart_row_count, published_at
                    ) values (%s, %s, %s, %s, 'PUBLISHED', %s, %s, %s, now())
                    """,
                    (
                        batch_month,
                        retail_source_file_id,
                        fx_raw_sha256,
                        dag_run_id,
                        retail_row_count,
                        fx_rate_count,
                        dbt_mart_row_count,
                    ),
                )
            elif int(existing_pub[1]) != retail_source_file_id or str(existing_pub[2]) != fx_raw_sha256:
                raise MonthlyGateError(
                    f"batch_month={batch_month} is already PUBLISHED with a different snapshot "
                    f"(existing source_file_id={existing_pub[1]}, incoming={retail_source_file_id})"
                )
        finally:
            cursor.close()
        connection.commit()
        return MonthlyPublicationResult(
            batch_month=batch_month,
            retail_source_file_id=retail_source_file_id,
            fx_raw_sha256=fx_raw_sha256,
            status="PUBLISHED",
            retail_row_count=retail_row_count,
            fx_rate_count=fx_rate_count,
            dbt_mart_row_count=dbt_mart_row_count,
        )
    except Exception as error:
        connection.rollback()
        try:
            err_cursor = connection.cursor()
            try:
                err_cursor.execute(
                    """
                    insert into ops.monthly_batch_publication (
                        batch_month, retail_source_file_id, fx_raw_sha256, dag_run_id,
                        status, retail_row_count, fx_rate_count, dbt_mart_row_count,
                        published_at, failure_reason
                    ) values (%s, %s, %s, %s, 'FAILED', %s, %s, %s, null, %s)
                    """,
                    (
                        batch_month,
                        retail_source_file_id,
                        fx_raw_sha256,
                        dag_run_id,
                        retail_row_count,
                        fx_rate_count,
                        dbt_mart_row_count,
                        f"{type(error).__name__}: {error}",
                    ),
                )
            finally:
                err_cursor.close()
            connection.commit()
        except Exception:
            connection.rollback()
        raise
    finally:
        close_fn = getattr(connection, "close", None)
        if callable(close_fn):
            close_fn()
