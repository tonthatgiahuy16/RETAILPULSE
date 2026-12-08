"""Opt-in PostgreSQL + dbt integration tests for Slice 3 FX + USD marts."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from retailpulse.ingestion.fx_loader import fetch_and_land_fx_month, load_fx_month_from_minio
from retailpulse.ingestion.raw_loader import EXPECTED_HEADERS, connect_psycopg, ingest_csv_stream
from retailpulse.pipeline_runner import apply_migrations, connect_from_dsn
from tests.test_minio_monthly import FakeS3Client


PROJECT_ROOT = Path(__file__).resolve().parents[1]
INTEGRATION_ENABLED = (
    os.environ.get("RETAILPULSE_INTEGRATION_TEST") == "1"
    and bool(os.environ.get("RETAILPULSE_INTEGRATION_DSN"))
)


@unittest.skipUnless(
    INTEGRATION_ENABLED,
    "set RETAILPULSE_INTEGRATION_TEST=1 and RETAILPULSE_INTEGRATION_DSN for PostgreSQL tests",
)
class FxPostgresDbtIntegrationTests(unittest.TestCase):
    dsn = os.environ.get("RETAILPULSE_INTEGRATION_DSN", "")

    def setUp(self) -> None:
        self._reset_database()
        conn = connect_from_dsn(self.dsn)
        try:
            apply_migrations(conn, PROJECT_ROOT / "migrations")
        finally:
            conn.close()

    def tearDown(self) -> None:
        self._reset_database()

    def _reset_database(self) -> None:
        conn = connect_from_dsn(self.dsn)
        try:
            with conn.cursor() as cursor:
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
            conn.commit()
        finally:
            conn.close()

    def test_fx_idempotent_load_weekend_asof_join_and_dbt_build(self) -> None:
        # 1. Load retail CSV containing Friday (2010-02-05) and Sunday (2010-02-07).
        csv_bytes = (
            ",".join(EXPECTED_HEADERS)
            + "\n490001,85048,FRIDAY SALE,2,2010-02-05T10:00:00,10.00,13085,United Kingdom\n"
            + "490002,85048,SUNDAY SALE,1,2010-02-07T12:00:00,25.00,13085,United Kingdom\n"
        ).encode("utf-8")
        ingest_csv_stream(
            io.BytesIO(csv_bytes),
            source_uri="s3://retailpulse-raw/retail/month=2010-02/transactions.csv",
            original_filename="transactions.csv",
            source_retrieved_at=datetime(2026, 12, 7, 15, 0, tzinfo=UTC),
            connection_factory=lambda: connect_psycopg(self.dsn),
            sheet_name="month=2010-02",
        )

        # 2. Land & load FX with Friday rate only (no weekend rate).
        fx_payload = json.dumps(
            {
                "amount": 1.0,
                "base": "GBP",
                "rates": {"2010-02-05": {"USD": 1.56}},
            }
        ).encode("utf-8")
        s3 = FakeS3Client()
        fetch_and_land_fx_month(
            batch_month="2010-02",
            bucket="retailpulse-raw",
            s3_client=s3,
            http_get=lambda url, *, timeout_seconds=30.0: (200, fx_payload),
        )
        first_fx = load_fx_month_from_minio(
            batch_month="2010-02",
            bucket="retailpulse-raw",
            s3_client=s3,
            connection_factory=lambda: connect_psycopg(self.dsn),
        )
        self.assertEqual(first_fx.affected_row_count, 1)

        second_fx = load_fx_month_from_minio(
            batch_month="2010-02",
            bucket="retailpulse-raw",
            s3_client=s3,
            connection_factory=lambda: connect_psycopg(self.dsn),
        )
        self.assertEqual(second_fx.affected_row_count, 0)

        # 3. Run dbt build against the integration Postgres (supports URI and libpq service= DSNs).
        info_conn = connect_from_dsn(self.dsn)
        try:
            info = info_conn.info
            pg_host = info.host or "127.0.0.1"
            pg_port = info.port or 5432
            pg_user = info.user or "postgres"
            pg_password = info.password or ""
            pg_dbname = info.dbname or "retailpulse_test"
        finally:
            info_conn.close()

        with tempfile.TemporaryDirectory() as profile_dir:
            profiles_yml = Path(profile_dir) / "profiles.yml"
            profiles_yml.write_text(
                "\n".join(
                    [
                        "retailpulse:",
                        "  target: dev",
                        "  outputs:",
                        "    dev:",
                        "      type: postgres",
                        f"      host: {pg_host}",
                        f"      port: {pg_port}",
                        f"      user: {pg_user}",
                        f'      password: "{pg_password}"',
                        f"      dbname: {pg_dbname}",
                        "      schema: analytics",
                        "      threads: 2",
                    ]
                ),
                encoding="utf-8",
            )
            result = subprocess.run(
                [
                    os.sys.executable,
                    "-m",
                    "dbt.cli.main",
                    "build",
                    "--project-dir",
                    str(PROJECT_ROOT / "dbt"),
                    "--profiles-dir",
                    profile_dir,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                result.returncode,
                0,
                f"dbt build failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}",
            )

        # 4. Verify Sunday 2010-02-07 resolved Friday 2010-02-05 rate (1.56) -> 39.00 USD.
        conn = connect_from_dsn(self.dsn)
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    select event_date, net_transaction_amount, fx_rate_gbp_usd,
                           fx_rate_date, net_transaction_amount_usd
                    from analytics_bi.sales_daily
                    order by event_date asc
                    """
                )
                rows = cursor.fetchall()
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[0][0], date(2010, 2, 5))
                self.assertEqual(rows[0][4], Decimal("31.20"))
                self.assertEqual(rows[1][0], date(2010, 2, 7))
                self.assertEqual(rows[1][2], Decimal("1.56000000"))
                self.assertEqual(rows[1][3], date(2010, 2, 5))
                self.assertEqual(rows[1][4], Decimal("39.00"))
        finally:
            conn.close()
