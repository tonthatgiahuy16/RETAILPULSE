"""Reproducible benchmark comparing raw ingestion executemany vs PostgreSQL COPY FROM STDIN."""

from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from retailpulse.ingestion.raw_loader import (  # noqa: E402
    iter_workbook_raw_rows,
    validate_workbook_contract,
)
from retailpulse.ingestion.source_snapshot import materialized_snapshot  # noqa: E402
from retailpulse.pipeline_runner import apply_migrations  # noqa: E402

INSERT_SQL = """
    insert into raw.online_retail_line (
        source_file_id, sheet_name, source_row_number, first_ingestion_batch_id,
        invoice_no_raw, stock_code_raw, description_raw, quantity_raw, invoice_date_raw,
        unit_price_raw, customer_id_raw, country_raw
    ) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""

COPY_SQL = """
    copy raw.online_retail_line (
        source_file_id, sheet_name, source_row_number, first_ingestion_batch_id,
        invoice_no_raw, stock_code_raw, description_raw, quantity_raw, invoice_date_raw,
        unit_price_raw, customer_id_raw, country_raw
    ) from stdin
"""


def _reset_database(conn: psycopg.Connection[Any]) -> None:
    with conn.cursor() as cur:
        for schema in (
            "ops",
            "raw",
            "stg",
            "int",
            "mart",
            "dw",
            "decision",
            "bi",
            "analytics",
            "analytics_staging",
            "analytics_intermediate",
            "analytics_marts",
            "analytics_bi",
        ):
            cur.execute(f"drop schema if exists {schema} cascade")
    conn.commit()
    apply_migrations(conn, PROJECT_ROOT / "migrations")


def _run_once(
    conn: psycopg.Connection[Any],
    workbook: Path,
    *,
    mode: str,
    batch_size: int,
) -> dict[str, Any]:
    _reset_database(conn)
    batch_id = uuid4()
    with conn.cursor() as cur:
        cur.execute("select pg_current_wal_lsn()::text")
        lsn_before = str(cur.fetchone()[0])
        cur.execute(
            "insert into ops.ingestion_batch (batch_id, status) values (%s, 'STARTED')",
            (batch_id,),
        )
    conn.commit()

    t0 = time.perf_counter()
    with materialized_snapshot(workbook, source_uri="benchmark-local") as snap:
        t1 = time.perf_counter()
        validate_workbook_contract(snap.local_path)
        t2 = time.perf_counter()

        with conn.cursor() as cur:
            cur.execute(
                """
                insert into ops.source_file (
                    sha256, source_uri, original_filename, byte_size,
                    source_retrieved_at, expected_row_count
                ) values (%s, %s, %s, %s, %s, 0)
                returning source_file_id
                """,
                (
                    snap.sha256_hex,
                    snap.source_uri,
                    snap.original_filename,
                    snap.byte_size,
                    datetime.now(UTC),
                ),
            )
            source_file_id = int(cur.fetchone()[0])

            row_count = 0
            iter_s = 0.0
            db_write_s = 0.0
            db_copy_exit_s = 0.0
            iterator = iter(iter_workbook_raw_rows(snap.local_path))

            if mode == "executemany":
                pending: list[tuple[Any, ...]] = []
                while True:
                    ti0 = time.perf_counter()
                    try:
                        sheet_name, row_num, vals = next(iterator)
                    except StopIteration:
                        iter_s += time.perf_counter() - ti0
                        break
                    iter_s += time.perf_counter() - ti0
                    pending.append((source_file_id, sheet_name, row_num, batch_id, *vals))
                    row_count += 1
                    if len(pending) == batch_size:
                        td0 = time.perf_counter()
                        cur.executemany(INSERT_SQL, pending)
                        db_write_s += time.perf_counter() - td0
                        pending.clear()
                if pending:
                    td0 = time.perf_counter()
                    cur.executemany(INSERT_SQL, pending)
                    db_write_s += time.perf_counter() - td0
                    pending.clear()
            elif mode == "copy":
                tc0 = time.perf_counter()
                with cur.copy(COPY_SQL) as copy:
                    db_write_s += time.perf_counter() - tc0
                    while True:
                        ti0 = time.perf_counter()
                        try:
                            sheet_name, row_num, vals = next(iterator)
                        except StopIteration:
                            iter_s += time.perf_counter() - ti0
                            break
                        iter_s += time.perf_counter() - ti0
                        td0 = time.perf_counter()
                        copy.write_row((source_file_id, sheet_name, row_num, batch_id, *vals))
                        db_write_s += time.perf_counter() - td0
                        row_count += 1
                    te0 = time.perf_counter()
                db_copy_exit_s = time.perf_counter() - te0
                db_write_s += db_copy_exit_s
            else:
                raise ValueError(f"Unsupported mode: {mode}")

            t3 = time.perf_counter()
            cur.execute(
                "select count(*) from raw.online_retail_line where source_file_id = %s",
                (source_file_id,),
            )
            committed = int(cur.fetchone()[0])
            cur.execute(
                "update ops.source_file set expected_row_count = %s where source_file_id = %s",
                (row_count, source_file_id),
            )
            cur.execute(
                """
                update ops.ingestion_batch
                set source_file_id = %s, status = 'SUCCEEDED', completed_at = now(), committed_row_count = %s
                where batch_id = %s
                """,
                (source_file_id, committed, batch_id),
            )
        conn.commit()
        t4 = time.perf_counter()

    with conn.cursor() as cur:
        cur.execute("select pg_current_wal_lsn()::text")
        lsn_after = str(cur.fetchone()[0])
        cur.execute(
            "select pg_wal_lsn_diff(%s::pg_lsn, %s::pg_lsn)",
            (lsn_after, lsn_before),
        )
        wal_bytes = int(cur.fetchone()[0])

    copy_and_hash_s = t1 - t0
    validate_pass_s = t2 - t1
    reconcile_commit_s = t4 - t3
    total_e2e_s = t4 - t0
    other_overhead_s = total_e2e_s - (
        copy_and_hash_s + validate_pass_s + iter_s + db_write_s + reconcile_commit_s
    )

    return {
        "mode": mode,
        "source_sha256": snap.sha256_hex,
        "source_row_count": row_count,
        "committed_raw_row_count": committed,
        "reconciled": row_count == committed,
        "copy_and_hash_s": round(copy_and_hash_s, 3),
        "validate_pass_s": round(validate_pass_s, 3),
        "openpyxl_iter_s": round(iter_s, 3),
        "db_write_s": round(db_write_s, 3),
        "db_copy_exit_s": round(db_copy_exit_s, 3),
        "reconcile_commit_s": round(reconcile_commit_s, 3),
        "other_overhead_s": round(other_overhead_s, 3),
        "total_e2e_s": round(total_e2e_s, 3),
        "wal_lsn_before": lsn_before,
        "wal_lsn_after": lsn_after,
        "wal_bytes": wal_bytes,
    }


def _summarize(items: list[dict[str, Any]]) -> dict[str, Any]:
    def stats(key: str, *, as_int: bool = False) -> dict[str, Any]:
        vals = [item[key] for item in items]
        med = statistics.median(vals)
        lo, hi = min(vals), max(vals)
        if as_int:
            return {"median": int(med), "min": int(lo), "max": int(hi)}
        return {"median": round(med, 3), "min": round(lo, 3), "max": round(hi, 3)}

    return {
        "total_e2e_s": stats("total_e2e_s"),
        "db_write_s": stats("db_write_s"),
        "openpyxl_iter_s": stats("openpyxl_iter_s"),
        "wal_bytes": stats("wal_bytes", as_int=True),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn-env", default="RETAILPULSE_INTEGRATION_DSN")
    parser.add_argument(
        "--workbook",
        type=Path,
        default=PROJECT_ROOT / "data/raw/online_retail_ii/online_retail_II.xlsx",
    )
    parser.add_argument("--batch-size", type=int, default=1_000)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    conn = psycopg.connect(os.environ[args.dsn_env])
    with conn.cursor() as cur:
        cur.execute("select version()")
        pg_version = str(cur.fetchone()[0])

    runs: dict[str, list[dict[str, Any]]] = {"executemany": [], "copy": []}
    schedule: list[tuple[int, str]] = []
    for run_idx in range(1, args.runs + 1):
        schedule.append((run_idx, "executemany"))
        schedule.append((run_idx, "copy"))

    try:
        for run_idx, mode in schedule:
            res = _run_once(conn, args.workbook, mode=mode, batch_size=args.batch_size)
            res["run"] = run_idx
            runs[mode].append(res)
    finally:
        conn.close()

    summary = {
        "postgresql_version": pg_version,
        "platform": platform.platform(),
        "python_version": platform.python_version(),
        "workbook": str(args.workbook),
        "execution_order": [f"{mode}#{run_idx}" for run_idx, mode in schedule],
        "final_db_state": f"left in last run state ({schedule[-1][1]}#{schedule[-1][0]})",
        "runs": runs,
        "summary": {
            mode: _summarize(items) for mode, items in runs.items()
        },
    }
    text = json.dumps(summary, indent=2)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
