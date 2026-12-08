"""Opt-in PostgreSQL + MinIO integration tests for Slice 2 monthly ingestion."""

from __future__ import annotations

from datetime import UTC, datetime
import json
import os
from pathlib import Path
import tempfile
import unittest

from retailpulse.ingestion.minio_monthly import ingest_minio_retail_month
from retailpulse.ingestion.raw_loader import (
    EXPECTED_HEADERS,
    WorkbookContractError,
    connect_psycopg,
    ingest_csv_stream,
)
from retailpulse.pipeline_runner import (
    apply_migrations,
    connect_from_dsn,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
INTEGRATION_ENABLED = (
    os.environ.get("RETAILPULSE_INTEGRATION_TEST") == "1"
    and bool(os.environ.get("RETAILPULSE_INTEGRATION_DSN"))
)
MINIO_INTEGRATION_ENABLED = os.environ.get("RETAILPULSE_MINIO_INTEGRATION") == "1"


def _minio_client():
    import boto3

    return boto3.client(
        "s3",
        endpoint_url=os.environ.get("MINIO_ENDPOINT", "http://127.0.0.1:19000"),
        aws_access_key_id=os.environ.get("MINIO_ACCESS_KEY", "minioadmin"),
        aws_secret_access_key=os.environ.get("MINIO_SECRET_KEY", "minioadmin"),
    )


@unittest.skipUnless(
    INTEGRATION_ENABLED,
    "set RETAILPULSE_INTEGRATION_TEST=1 and RETAILPULSE_INTEGRATION_DSN for PostgreSQL tests",
)
class MinioMonthlyPostgresIntegrationTests(unittest.TestCase):
    dsn = os.environ.get("RETAILPULSE_INTEGRATION_DSN", "")
    bucket = os.environ.get("MINIO_BUCKET", "retailpulse-raw")

    def setUp(self) -> None:
        self._reset_database()
        connection = connect_from_dsn(self.dsn)
        try:
            apply_migrations(connection, PROJECT_ROOT / "migrations")
        finally:
            connection.close()

    def tearDown(self) -> None:
        self._reset_database()

    def _reset_database(self) -> None:
        connection = connect_from_dsn(self.dsn)
        try:
            with connection.cursor() as cursor:
                for schema in (
                    "analytics_bi",
                    "analytics_marts",
                    "analytics_int",
                    "analytics_staging",
                    "bi",
                    "dw",
                    "decision",
                    "mart",
                    "int",
                    "stg",
                    "raw",
                    "ops",
                ):
                    cursor.execute(f"drop schema if exists {schema} cascade")
            connection.commit()
        finally:
            connection.close()

    @unittest.skipUnless(
        MINIO_INTEGRATION_ENABLED,
        "set RETAILPULSE_MINIO_INTEGRATION=1 when a seeded MinIO instance is running",
    )
    def test_ingest_minio_month_reconciles_and_skips_on_rerun(self) -> None:
        s3 = _minio_client()
        batch_month = "2010-02"
        manifest_obj = s3.get_object(
            Bucket=self.bucket, Key=f"retail/month={batch_month}/manifest.json"
        )
        manifest = json.loads(manifest_obj["Body"].read().decode("utf-8"))

        retrieved_at = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)
        first = ingest_minio_retail_month(
            batch_month=batch_month,
            bucket=self.bucket,
            s3_client=s3,
            connection_factory=lambda: connect_psycopg(self.dsn),
            source_retrieved_at=retrieved_at,
        )
        self.assertEqual(first.status, "SUCCEEDED")
        self.assertEqual(first.source_row_count, manifest["row_count"])
        self.assertEqual(first.committed_raw_row_count, manifest["row_count"])

        # Re-run the exact same month against real PostgreSQL.
        second = ingest_minio_retail_month(
            batch_month=batch_month,
            bucket=self.bucket,
            s3_client=s3,
            connection_factory=lambda: connect_psycopg(self.dsn),
            source_retrieved_at=retrieved_at,
        )
        self.assertEqual(second.status, "SKIPPED_ALREADY_LOADED")
        self.assertEqual(second.source_file_id, first.source_file_id)
        self.assertEqual(second.committed_raw_row_count, manifest["row_count"])

        conn = connect_from_dsn(self.dsn)
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "select sha256, byte_size, expected_row_count from ops.source_file where source_file_id = %s",
                    (first.source_file_id,),
                )
                sha, byte_size, expected_rows = cursor.fetchone()
                self.assertEqual(sha, manifest["csv_sha256"])
                self.assertEqual(byte_size, manifest["byte_size"])
                self.assertEqual(expected_rows, manifest["row_count"])

                cursor.execute(
                    "select count(*), count(*) filter (where customer_id_raw is null) "
                    "from raw.online_retail_line where source_file_id = %s and sheet_name = %s",
                    (first.source_file_id, f"month={batch_month}"),
                )
                raw_count, null_customer_count = cursor.fetchone()
                self.assertEqual(raw_count, manifest["row_count"])
                self.assertGreater(null_customer_count, 0)

                cursor.execute(
                    "select status, committed_row_count from ops.ingestion_batch "
                    "where source_file_id = %s order by attempted_at asc",
                    (first.source_file_id,),
                )
                batches = cursor.fetchall()
                self.assertEqual(
                    batches,
                    [("SUCCEEDED", manifest["row_count"]), ("SKIPPED_ALREADY_LOADED", 0)],
                )
        finally:
            conn.close()

    def test_stream_failure_and_bad_row_roll_back_and_clean_temp_files(self) -> None:
        temp_dir = Path(tempfile.gettempdir())
        before_temps = {p.name for p in temp_dir.glob("retailpulse-csv-*.csv")}

        def failing_stream():
            yield (",".join(EXPECTED_HEADERS) + "\n").encode("utf-8")
            raise RuntimeError("simulated mid-stream network failure")

        with self.assertRaisesRegex(RuntimeError, "simulated mid-stream network failure"):
            ingest_csv_stream(
                failing_stream(),
                source_uri="s3://retailpulse-raw/retail/month=2010-02/transactions.csv",
                original_filename="transactions.csv",
                source_retrieved_at=datetime(2026, 12, 7, 15, 0, tzinfo=UTC),
                connection_factory=lambda: connect_psycopg(self.dsn),
                sheet_name="month=2010-02",
            )

        # Also verify malformed row mid-COPY rolls back ops.source_file and raw.online_retail_line.
        bad_csv = (
            ",".join(EXPECTED_HEADERS)
            + "\n489434,85048,DESC,1,2010-02-01T09:00:00,1.50,13085,UK\n"
            + "489435,BAD_ROW_ONLY_TWO_COLS\n"
        ).encode("utf-8")
        with self.assertRaises(WorkbookContractError):
            ingest_csv_stream(
                [bad_csv],
                source_uri="s3://retailpulse-raw/retail/month=2010-02/transactions.csv",
                original_filename="transactions.csv",
                source_retrieved_at=datetime(2026, 12, 7, 15, 0, tzinfo=UTC),
                connection_factory=lambda: connect_psycopg(self.dsn),
                sheet_name="month=2010-02",
            )

        after_temps = {p.name for p in temp_dir.glob("retailpulse-csv-*.csv")}
        self.assertEqual(after_temps - before_temps, set())

        conn = connect_from_dsn(self.dsn)
        try:
            with conn.cursor() as cursor:
                cursor.execute("select count(*) from ops.source_file")
                self.assertEqual(cursor.fetchone()[0], 0)
                cursor.execute("select count(*) from raw.online_retail_line")
                self.assertEqual(cursor.fetchone()[0], 0)
                cursor.execute(
                    "select status from ops.ingestion_batch order by attempted_at asc"
                )
                self.assertEqual(cursor.fetchall(), [("FAILED",), ("FAILED",)])
        finally:
            conn.close()
