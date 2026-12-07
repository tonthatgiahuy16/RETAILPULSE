"""Default task handlers, each reusing the existing governed entry points."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

from retailpulse.orchestration.config import PipelineConfig, validate_config
from retailpulse.orchestration.dag import TaskContext


def _path(config: PipelineConfig, value: Path) -> Path:
    return value if value.is_absolute() else config.project_root / value


def _run(command: list[str], config: PipelineConfig) -> subprocess.CompletedProcess[str]:
    try:
        completed = subprocess.run(
            command,
            cwd=config.project_root,
            capture_output=True,
            text=True,
            timeout=config.command_timeout_seconds,
            check=False,
        )
    except FileNotFoundError as error:
        raise RuntimeError(
            f"command not found: {command[0]}; install it or disable this task"
        ) from error
    if completed.returncode != 0:
        combined = (completed.stdout + completed.stderr).strip().splitlines()
        tail = "\n".join(combined[-20:])
        raise RuntimeError(
            f"{' '.join(command)} exited with {completed.returncode}\n{tail}"
        )
    return completed


def validate_inputs(context: TaskContext) -> Mapping[str, Any]:
    errors = validate_config(context.config, context.environ)
    if errors:
        raise ValueError("; ".join(errors))
    config = context.config
    return {
        "dsn_env": config.dsn_env,
        "workbook": None if config.workbook is None else str(config.workbook),
        "with_dbt": config.with_dbt,
        "train_model": config.train_model,
        "powerbi_evidence": None
        if config.powerbi_evidence is None
        else str(config.powerbi_evidence),
    }


def migrate(context: TaskContext) -> Mapping[str, Any]:
    from retailpulse.pipeline_runner import apply_migrations, connect_from_dsn

    config = context.config
    connection = connect_from_dsn(context.dsn())
    try:
        outcome = apply_migrations(connection, config.project_root / "migrations")
    finally:
        connection.close()
    return {
        "applied": list(outcome.applied),
        "already_applied": list(outcome.already_applied),
    }


def ingest(context: TaskContext) -> Mapping[str, Any]:
    from retailpulse.ingestion.raw_loader import ingest_workbook
    from retailpulse.pipeline_runner import (
        connect_from_dsn,
        refresh_ingestion_materializations,
    )

    config = context.config
    if config.workbook is None:
        return {"skipped": True, "reason": "no workbook supplied"}
    if config.source_uri is None or config.source_retrieved_at is None:
        raise RuntimeError("workbook ingestion requires source_uri and retrieved_at")

    connection = connect_from_dsn(context.dsn())
    try:
        result = ingest_workbook(
            _path(config, config.workbook),
            source_uri=config.source_uri,
            source_retrieved_at=config.source_retrieved_at,
            connection_factory=lambda: connection,
        )
        materialized_timings: list[dict[str, Any]] = []
        materialized = (
            refresh_ingestion_materializations(
                connection, timings=materialized_timings
            )
            if config.refresh_materializations
            else ()
        )
    finally:
        connection.close()
    return {
        "batch_id": str(result.batch_id),
        "status": result.status,
        "source_file_id": result.source_file_id,
        "source_row_count": result.source_row_count,
        "committed_raw_row_count": result.committed_raw_row_count,
        "materialized_views": list(materialized),
        "materialized_view_timings": materialized_timings,
        "refresh_skipped": not config.refresh_materializations,
    }


def sql_gates(context: TaskContext) -> Mapping[str, Any]:
    from retailpulse.pipeline_runner import connect_from_dsn, run_sql_checks

    config = context.config
    checks = sorted((config.project_root / "tests" / "sql").glob("*.sql"))
    if not checks:
        raise RuntimeError("no SQL gates found under tests/sql")
    connection = connect_from_dsn(context.dsn())
    try:
        gate_timings: list[dict[str, Any]] = []
        executed = run_sql_checks(connection, checks, timings=gate_timings)
    finally:
        connection.close()
    return {
        "executed": list(executed),
        "count": len(executed),
        "timings": gate_timings,
    }


def _record_dbt_publication_failure(
    context: TaskContext,
    *,
    dbt_run_id: str,
    reason: str,
) -> None:
    """Best-effort durable FAILED audit row when dbt build or validation fails."""

    from retailpulse.pipeline_runner import connect_from_dsn

    try:
        connection = connect_from_dsn(context.dsn())
    except Exception:  # noqa: BLE001 - never mask the primary task failure
        return
    try:
        cursor = connection.cursor()
        try:
            target_ids = _target_source_file_ids(cursor, context)
            for source_file_id in target_ids:
                cursor.execute(
                    """
                    insert into ops.dbt_snapshot_publication (
                        source_file_id,
                        dbt_run_id,
                        status,
                        staging_row_count,
                        revenue_mart_row_count,
                        published_at,
                        failure_reason
                    ) values (%s, %s, 'FAILED', 0, 0, null, %s)
                    """,
                    (source_file_id, dbt_run_id, reason[:1000]),
                )
        finally:
            cursor.close()
        connection.commit()
    except Exception:  # noqa: BLE001 - never mask the primary task failure
        try:
            connection.rollback()
        except Exception:  # noqa: BLE001
            pass
    finally:
        connection.close()


def dbt_build(context: TaskContext) -> Mapping[str, Any]:
    config = context.config
    if not config.with_dbt:
        return {
            "skipped": True,
            "reason": "dbt disabled; pass --with-dbt",
            "publishable": False,
        }
    profiles = config.dbt_profiles_dir or (config.project_root / "dbt")
    command = (
        [config.dbt_executable]
        if config.dbt_executable
        else [sys.executable, "-c", "from dbt.cli.main import cli; cli()"]
    )
    command.extend(
        [
            "build",
            "--project-dir",
            str(config.project_root / "dbt"),
            "--profiles-dir",
            str(profiles),
        ]
    )
    dbt_run_id = str(uuid4())
    try:
        completed = _run(command, config)
    except Exception as error:
        _record_dbt_publication_failure(
            context,
            dbt_run_id=dbt_run_id,
            reason=f"dbt_build: {type(error).__name__}: {error}",
        )
        raise
    tail = completed.stdout.strip().splitlines()[-5:]
    return {
        "returncode": completed.returncode,
        "dbt_run_id": dbt_run_id,
        "publishable": True,
        "tail": tail,
    }


def _target_source_file_ids(cursor: Any, context: TaskContext) -> list[int]:
    ingest_artifact = context.artifacts.get("ingest", {})
    ingested_id = ingest_artifact.get("source_file_id")
    if ingested_id is not None and not ingest_artifact.get("skipped"):
        return [int(ingested_id)]
    if context.config.source_file_id is not None:
        return [int(context.config.source_file_id)]
    cursor.execute(
        """
        select source_file.source_file_id
        from ops.source_file as source_file
        where exists (
            select 1
            from ops.ingestion_batch as batch
            where batch.source_file_id = source_file.source_file_id
              and batch.status = 'SUCCEEDED'
              and batch.committed_row_count = source_file.expected_row_count
        )
        order by source_file.source_file_id
        """
    )
    return [int(row[0]) for row in cursor.fetchall()]


def _validate_snapshot_reconciliation(
    cursor: Any, source_file_id: int
) -> dict[str, int]:
    cursor.execute(
        """
        select source_file.expected_row_count
        from ops.source_file as source_file
        where source_file.source_file_id = %s
          and exists (
              select 1
              from ops.ingestion_batch as batch
              where batch.source_file_id = source_file.source_file_id
                and batch.status = 'SUCCEEDED'
                and batch.committed_row_count = source_file.expected_row_count
          )
        """,
        (source_file_id,),
    )
    row = cursor.fetchone()
    if row is None:
        raise RuntimeError(
            f"source_file_id {source_file_id} has no reconciled SUCCEEDED ingestion batch"
        )
    expected_row_count = int(row[0])

    cursor.execute(
        "select count(*) from analytics_staging.online_retail_transaction where source_file_id = %s",
        (source_file_id,),
    )
    staging_row_count = int(cursor.fetchone()[0])
    if staging_row_count != expected_row_count:
        raise RuntimeError(
            f"dbt staging count mismatch for source_file_id {source_file_id}: "
            f"expected {expected_row_count}, got {staging_row_count}"
        )

    cursor.execute(
        """
        with dbt_mart as (
            select
                source_file_id,
                source_sha256,
                event_date,
                gross_sales_amount,
                cancellation_signed_amount,
                net_transaction_amount,
                transaction_row_count,
                missing_customer_id_row_count
            from analytics_marts.revenue_daily
            where source_file_id = %s
        ), legacy_mart as (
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
            where source_file_id = %s
        )
        select count(*)
        from dbt_mart
        full outer join legacy_mart
          using (source_file_id, event_date)
        where dbt_mart.source_sha256 is distinct from legacy_mart.source_sha256
           or dbt_mart.gross_sales_amount is distinct from legacy_mart.gross_sales_amount
           or dbt_mart.cancellation_signed_amount is distinct from legacy_mart.cancellation_signed_amount
           or dbt_mart.net_transaction_amount is distinct from legacy_mart.net_transaction_amount
           or dbt_mart.transaction_row_count is distinct from legacy_mart.transaction_row_count
           or dbt_mart.missing_customer_id_row_count is distinct from legacy_mart.missing_customer_id_row_count
        """,
        (source_file_id, source_file_id),
    )
    mart_mismatches = int(cursor.fetchone()[0])
    if mart_mismatches != 0:
        raise RuntimeError(
            f"dbt revenue mart daily reconciliation mismatch for source_file_id {source_file_id}: "
            f"{mart_mismatches} mismatched daily rows against mart.revenue_daily"
        )

    cursor.execute(
        """
        with mart as (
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
            from analytics_marts.revenue_daily
            where source_file_id = %s
        ), bi as (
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
            from analytics_bi.sales_daily
            where source_file_id = %s
        )
        select
            (select count(*) from mart),
            (select count(*) from bi),
            (
                select count(*)
                from mart
                full outer join bi
                  using (source_file_id, event_date)
                where mart.source_sha256 is distinct from bi.source_sha256
                   or mart.gross_sales_amount is distinct from bi.gross_sales_amount
                   or mart.cancellation_signed_amount is distinct from bi.cancellation_signed_amount
                   or mart.net_transaction_amount is distinct from bi.net_transaction_amount
                   or mart.transaction_row_count is distinct from bi.transaction_row_count
                   or mart.missing_customer_id_row_count is distinct from bi.missing_customer_id_row_count
                   or mart.missing_customer_id_share is distinct from bi.missing_customer_id_share
                   or mart.revenue_interpretation is distinct from bi.revenue_interpretation
                   or mart.cancellation_interpretation is distinct from bi.cancellation_interpretation
            )
        """,
        (source_file_id, source_file_id),
    )
    dbt_mart_count, bi_row_count, bi_mismatches = (int(v) for v in cursor.fetchone())
    if bi_mismatches != 0:
        raise RuntimeError(
            f"dbt BI projection reconciliation mismatch for source_file_id {source_file_id}: "
            f"{bi_mismatches} mismatched daily rows against analytics_marts.revenue_daily"
        )

    return {
        "source_file_id": source_file_id,
        "staging_row_count": staging_row_count,
        "revenue_mart_row_count": dbt_mart_count,
        "bi_row_count": bi_row_count,
    }


def dbt_publish_validation(context: TaskContext) -> Mapping[str, Any]:
    from retailpulse.pipeline_runner import connect_from_dsn

    config = context.config
    if not config.with_dbt:
        return {
            "skipped": True,
            "reason": "dbt disabled; run is not publishable",
            "publishable": False,
        }

    dbt_artifact = context.artifacts.get("dbt_build", {})
    dbt_run_id = str(dbt_artifact.get("dbt_run_id") or uuid4())
    connection = connect_from_dsn(context.dsn())
    try:
        cursor = connection.cursor()
        try:
            target_ids = _target_source_file_ids(cursor, context)
            if not target_ids:
                return {
                    "skipped": True,
                    "reason": "no published raw snapshot to validate",
                    "publishable": False,
                }
            validated = [
                _validate_snapshot_reconciliation(cursor, source_file_id)
                for source_file_id in target_ids
            ]
        finally:
            cursor.close()
        connection.rollback()
    except Exception as error:
        _record_dbt_publication_failure(
            context,
            dbt_run_id=dbt_run_id,
            reason=f"dbt_publish_validation: {type(error).__name__}: {error}",
        )
        raise
    finally:
        connection.close()

    return {
        "publishable": True,
        "dbt_run_id": dbt_run_id,
        "validated_snapshots": validated,
    }


def mark_dbt_snapshot_published(context: TaskContext) -> Mapping[str, Any]:
    from retailpulse.pipeline_runner import connect_from_dsn

    config = context.config
    if not config.with_dbt:
        return {
            "skipped": True,
            "reason": "dbt disabled; run is not publishable",
            "publishable": False,
        }

    validation = context.artifacts.get("dbt_publish_validation", {})
    validated = validation.get("validated_snapshots") or []
    if not validated:
        return {
            "skipped": True,
            "reason": "no validated snapshots to publish",
            "publishable": False,
        }

    dbt_run_id = str(validation.get("dbt_run_id") or uuid4())
    connection = connect_from_dsn(context.dsn())
    inserted_ids: list[int] = []
    published_ids: list[int] = []
    try:
        cursor = connection.cursor()
        try:
            for item in validated:
                source_file_id = int(item["source_file_id"])
                cursor.execute(
                    """
                    insert into ops.dbt_snapshot_publication (
                        source_file_id,
                        dbt_run_id,
                        status,
                        staging_row_count,
                        revenue_mart_row_count,
                        published_at
                    ) values (%s, %s, 'PUBLISHED', %s, %s, now())
                    on conflict (source_file_id) where status = 'PUBLISHED' do nothing
                    returning source_file_id
                    """,
                    (
                        source_file_id,
                        dbt_run_id,
                        int(item["staging_row_count"]),
                        int(item["revenue_mart_row_count"]),
                    ),
                )
                if cursor.fetchone() is not None:
                    inserted_ids.append(source_file_id)
                published_ids.append(source_file_id)
            cursor.execute(
                """
                select exists (
                    select 1
                    from ops.schema_migration
                    where filename = '026_cutover_bi_sales_daily_to_dbt.sql'
                )
                """
            )
            has_cutover = bool(cursor.fetchone()[0])
            if has_cutover:
                # dbt-postgres drops and recreates view relations with CASCADE,
                # which drops downstream views such as bi.sales_daily.
                cursor.execute(
                    """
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
                    )
                    """
                )
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
        connection.commit()
    finally:
        connection.close()

    return {
        "publishable": True,
        "dbt_run_id": dbt_run_id,
        "published_source_file_ids": published_ids,
        "inserted_source_file_ids": inserted_ids,
    }


def train_model(context: TaskContext) -> Mapping[str, Any]:
    import sys

    config = context.config
    if not config.train_model:
        return {"skipped": True, "reason": "model training disabled; pass --train-model"}
    output = _path(config, config.model_output)
    command = [
        sys.executable,
        str(config.project_root / "scripts" / "train_repurchase_model.py"),
        "--dsn-env",
        config.dsn_env,
        "--output",
        str(output),
    ]
    if config.source_file_id is not None:
        command.extend(["--source-file-id", str(config.source_file_id)])
    if config.model_markdown_output is not None:
        command.extend(
            ["--markdown-output", str(_path(config, config.model_markdown_output))]
        )
    completed = _run(command, config)
    return {
        "returncode": completed.returncode,
        "output": str(output),
        "stdout": completed.stdout.strip(),
    }


def powerbi_refresh(context: TaskContext) -> Mapping[str, Any]:
    config = context.config
    if not config.with_dbt:
        raise RuntimeError(
            "cannot record Power BI refresh for a non-publishable (--without-dbt) run"
        )
    manual_action = (
        "Open powerbi/RetailPulse.pbip in Power BI Desktop, refresh the Import "
        "model for the selected snapshot, then record refreshed_at and "
        "source_file_id in a JSON file and pass --powerbi-evidence."
    )
    if config.powerbi_evidence is None:
        return {"manual_action": manual_action}

    path = _path(config, config.powerbi_evidence)
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not {
        "refreshed_at",
        "source_file_id",
    } <= set(payload):
        raise ValueError(
            "Power BI evidence must be a JSON object with refreshed_at and source_file_id"
        )
    return {
        "verified_evidence": str(path),
        "refreshed_at": payload["refreshed_at"],
        "source_file_id": payload["source_file_id"],
        "note": "static evidence only; this task does not refresh Power BI",
    }
