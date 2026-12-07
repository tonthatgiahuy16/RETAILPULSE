"""Reproducible benchmark comparing dbt staging append vs delete+insert on 1M+ rows."""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import statistics
import time
from pathlib import Path
from typing import Any

import psycopg
from dbt.cli.main import dbtRunner


PROJECT_ROOT = Path(__file__).resolve().parents[1]
STAGING_MODEL_REL = Path("models/staging/stg_online_retail_transaction.sql")


def _build_temp_dbt_project(
    work_dir: Path,
    *,
    schema_name: str,
    strategy: str,
    unique_key: list[str] | None,
) -> Path:
    if work_dir.exists():
        shutil.rmtree(work_dir)
    shutil.copytree(PROJECT_ROOT / "dbt", work_dir, ignore=shutil.ignore_patterns("target", "logs", "dbt_packages"))

    dbt_project_path = work_dir / "dbt_project.yml"
    dbt_project_text = dbt_project_path.read_text(encoding="utf-8")
    dbt_project_path.write_text(
        dbt_project_text.replace("+schema: staging", f"+schema: {schema_name}"),
        encoding="utf-8",
    )

    model_path = work_dir / STAGING_MODEL_REL
    sql = model_path.read_text(encoding="utf-8")
    if strategy == "delete+insert":
        assert unique_key is not None
        sql = sql.replace(
            "incremental_strategy='append',",
            f"incremental_strategy='delete+insert',\n    unique_key={unique_key!r},",
        )
    model_path.write_text(sql, encoding="utf-8")
    return work_dir


def _run_dbt_staging(dbt_dir: Path, profiles_dir: Path) -> float:
    started = time.perf_counter()
    result = dbtRunner().invoke(
        [
            "run",
            "--project-dir",
            str(dbt_dir),
            "--profiles-dir",
            str(profiles_dir),
            "--select",
            "stg_online_retail_transaction",
        ]
    )
    elapsed = time.perf_counter() - started
    if not result.success:
        raise RuntimeError(f"dbt run failed in {dbt_dir}")
    return elapsed


def _read_wal_position(cursor: psycopg.Cursor[Any]) -> tuple[int, str]:
    cursor.execute("select wal_bytes, pg_current_wal_lsn()::text from pg_stat_wal")
    row = cursor.fetchone()
    assert row is not None
    return int(row[0]), str(row[1])


def _prepare_seed_state(
    conn: psycopg.Connection[Any],
    *,
    full_schema: str,
    target_schema: str,
    target_source_file_id: int,
) -> None:
    """Reset target table to contain only non-target snapshots + both indexes."""
    with conn.cursor() as cur:
        cur.execute(f"drop table if exists {target_schema}.online_retail_transaction cascade")
        cur.execute(
            f"""
            create table {target_schema}.online_retail_transaction as
            select *
            from {full_schema}.online_retail_transaction
            where source_file_id <> %s
            """,
            (target_source_file_id,),
        )
        cur.execute(
            f"""
            create unique index if not exists ux_{target_schema}_lineage
            on {target_schema}.online_retail_transaction (source_file_id, sheet_name, source_row_number)
            """
        )
        cur.execute(
            f"""
            create index if not exists ix_{target_schema}_class
            on {target_schema}.online_retail_transaction (source_file_id, transaction_class)
            """
        )
        cur.execute(f"analyze {target_schema}.online_retail_transaction")
    conn.commit()


def _reconcile_tables(conn: psycopg.Connection[Any], schema_a: str, schema_b: str) -> int:
    with conn.cursor() as cur:
        cur.execute(
            f"""
            select
                (select count(*) from (
                    select * from {schema_a}.online_retail_transaction
                    except
                    select * from {schema_b}.online_retail_transaction
                ) a_minus_b)
                +
                (select count(*) from (
                    select * from {schema_b}.online_retail_transaction
                    except
                    select * from {schema_a}.online_retail_transaction
                ) b_minus_a)
            """
        )
        return int(cur.fetchone()[0])


def _explain_plans(
    conn: psycopg.Connection[Any],
    *,
    append_schema: str,
    delins_schema: str,
    target_source_file_id: int,
) -> dict[str, list[str]]:
    plans: dict[str, list[str]] = {}
    with conn.cursor() as cur:
        cur.execute(
            f"""
            explain (analyze, buffers, wal)
            select
                source_file.source_file_id,
                source_file.sha256 as source_sha256,
                source_file.source_retrieved_at,
                ingestion_batch.batch_id as successful_ingestion_batch_id
            from ops.source_file as source_file
            join ops.ingestion_batch as ingestion_batch
              on ingestion_batch.source_file_id = source_file.source_file_id
             and ingestion_batch.status = 'SUCCEEDED'
             and ingestion_batch.committed_row_count = source_file.expected_row_count
             and not exists (
                 select 1
                 from {append_schema}.online_retail_transaction as existing
                 where existing.source_file_id = source_file.source_file_id
             )
            """
        )
        plans["append_source_selection_anti_join"] = [str(r[0]) for r in cur.fetchall()]

        cur.execute(
            f"""
            create temp table tmp_bench_delins_keys on commit drop as
            select source_file_id, sheet_name, source_row_number
            from {delins_schema}.online_retail_transaction
            where source_file_id = %s
            """,
            (target_source_file_id,),
        )
        cur.execute("analyze tmp_bench_delins_keys")
        cur.execute(
            f"""
            explain (analyze, buffers, wal)
            delete from {delins_schema}.online_retail_transaction as target
            using tmp_bench_delins_keys as tmp
            where target.source_file_id = tmp.source_file_id
              and target.sheet_name = tmp.sheet_name
              and target.source_row_number = tmp.source_row_number
            """
        )
        plans["delete_insert_delete_using_temp"] = [str(r[0]) for r in cur.fetchall()]
    conn.rollback()
    return plans


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn-env", default="DATABASE_URL")
    parser.add_argument("--source-file-id", type=int, default=1)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    dsn = os.environ[args.dsn_env]
    conn = psycopg.connect(dsn)
    os.environ.setdefault("DBT_HOST", conn.info.host or "127.0.0.1")
    os.environ.setdefault("DBT_PORT", str(conn.info.port or 5432))
    os.environ.setdefault("DBT_USER", conn.info.user or "postgres")
    os.environ.setdefault("DBT_PASSWORD", conn.info.password or "pgpass")
    os.environ.setdefault("DBT_DATABASE", conn.info.dbname or "retailpulse")
    with conn.cursor() as cur:
        cur.execute("select version()")
        pg_version = str(cur.fetchone()[0])
        cur.execute(
            "select expected_row_count from ops.source_file where source_file_id = %s",
            (args.source_file_id,),
        )
        target_rows = int(cur.fetchone()[0])

    # dbt prepends target.schema ('analytics') + '_' + custom schema
    append_custom = "bench_append"
    delins_custom = "bench_delins"
    append_pg_schema = f"analytics_{append_custom}"
    delins_pg_schema = f"analytics_{delins_custom}"
    source_full_schema = "analytics_staging"

    bench_root = PROJECT_ROOT / ".test-tmp" / "bench-dbt"
    append_dir = _build_temp_dbt_project(
        bench_root / "append",
        schema_name=append_custom,
        strategy="append",
        unique_key=None,
    )
    delins_dir = _build_temp_dbt_project(
        bench_root / "delins",
        schema_name=delins_custom,
        strategy="delete+insert",
        unique_key=["source_file_id", "sheet_name", "source_row_number"],
    )
    profiles_dir = PROJECT_ROOT / "dbt"

    with conn.cursor() as cur:
        cur.execute(f"create schema if not exists {append_pg_schema}")
        cur.execute(f"create schema if not exists {delins_pg_schema}")
    conn.commit()

    results: dict[str, list[dict[str, Any]]] = {"append": [], "delete+insert": []}
    try:
        for strategy, dbt_dir, pg_schema in (
            ("append", append_dir, append_pg_schema),
            ("delete+insert", delins_dir, delins_pg_schema),
        ):
            for run_idx in range(1, args.runs + 1):
                _prepare_seed_state(
                    conn,
                    full_schema=source_full_schema,
                    target_schema=pg_schema,
                    target_source_file_id=args.source_file_id,
                )
                with conn.cursor() as cur:
                    wal_before, lsn_before = _read_wal_position(cur)
                conn.commit()

                elapsed = _run_dbt_staging(dbt_dir, profiles_dir)

                with conn.cursor() as cur:
                    wal_after, lsn_after = _read_wal_position(cur)
                    cur.execute(
                        "select pg_wal_lsn_diff(%s::pg_lsn, %s::pg_lsn)",
                        (lsn_after, lsn_before),
                    )
                    lsn_diff = int(cur.fetchone()[0])
                    cur.execute(f"select count(*) from {pg_schema}.online_retail_transaction")
                    total_rows = int(cur.fetchone()[0])
                conn.commit()

                results[strategy].append(
                    {
                        "run": run_idx,
                        "elapsed_seconds": round(elapsed, 3),
                        "pg_stat_wal_bytes_delta": wal_after - wal_before,
                        "pg_wal_lsn_diff_bytes": lsn_diff,
                        "total_rows": total_rows,
                    }
                )

        mismatch_count = _reconcile_tables(conn, append_pg_schema, delins_pg_schema)
        plans = _explain_plans(
            conn,
            append_schema=append_pg_schema,
            delins_schema=delins_pg_schema,
            target_source_file_id=args.source_file_id,
        )
    finally:
        with conn.cursor() as cur:
            cur.execute(f"drop schema if exists {append_pg_schema} cascade")
            cur.execute(f"drop schema if exists {delins_pg_schema} cascade")
        conn.commit()
        conn.close()

    summary = {
        "postgresql_version": pg_version,
        "platform": platform.platform(),
        "python_version": platform.python_version(),
        "target_source_file_id": args.source_file_id,
        "target_snapshot_rows": target_rows,
        "runs": results,
        "medians": {
            strategy: {
                "elapsed_seconds": round(
                    statistics.median(r["elapsed_seconds"] for r in items), 3
                ),
                "pg_wal_lsn_diff_bytes": int(
                    statistics.median(r["pg_wal_lsn_diff_bytes"] for r in items)
                ),
                "pg_stat_wal_bytes_delta": int(
                    statistics.median(r["pg_stat_wal_bytes_delta"] for r in items)
                ),
            }
            for strategy, items in results.items()
        },
        "reconciliation_mismatch_rows": mismatch_count,
        "explain_plans": plans,
    }
    text = json.dumps(summary, indent=2)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
