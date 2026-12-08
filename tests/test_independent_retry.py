"""Fault-injection test verifying independent branch retry without retail re-run."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest

from openpyxl import Workbook

from retailpulse.ingestion.fx_loader import fetch_and_land_fx_month, load_fx_month_from_minio
from retailpulse.ingestion.minio_monthly import ingest_minio_retail_month, seed_monthly_batches
from retailpulse.ingestion.raw_loader import EXPECTED_HEADERS
from tests.test_fx_loader import _FakeFxConnection
from tests.test_minio_monthly import FakeS3Client
from tests.test_raw_loader import FakeConnection


class IndependentBranchRetryTests(unittest.TestCase):
    def test_fx_branch_fault_and_retry_does_not_rerun_or_duplicate_retail(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            workbook_path = Path(tmpdir) / "retail_2010_04.xlsx"
            wb = Workbook()
            ws = wb.active
            ws.title = "Year 2009-2010"
            ws.append(list(EXPECTED_HEADERS))
            ws.append(
                [
                    "500001",
                    "85048",
                    "GLASS BALL",
                    4,
                    datetime(2010, 4, 10, 10, 0, 0),
                    Decimal("3.25"),
                    13085,
                    "United Kingdom",
                ]
            )
            wb.save(workbook_path)

            s3 = FakeS3Client()
            seed_monthly_batches(workbook_path, bucket="retailpulse-raw", s3_client=s3)

            retail_conn = FakeConnection()
            fx_conn = _FakeFxConnection()
            retail_calls = 0
            fx_attempts = 0

            def run_retail_branch():
                nonlocal retail_calls
                retail_calls += 1
                return ingest_minio_retail_month(
                    batch_month="2010-04",
                    bucket="retailpulse-raw",
                    s3_client=s3,
                    connection_factory=lambda: retail_conn,
                    source_retrieved_at=datetime(2026, 12, 7, 16, 0, tzinfo=UTC),
                )

            def flaky_http_get(url: str, *, timeout_seconds: float = 30.0) -> tuple[int, bytes]:
                nonlocal fx_attempts
                fx_attempts += 1
                if fx_attempts == 1:
                    raise TimeoutError("simulated transient Frankfurter timeout on attempt 1")
                payload = json.dumps(
                    {
                        "amount": 1.0,
                        "base": "GBP",
                        "rates": {"2010-04-09": {"USD": 1.5350}},
                    }
                ).encode("utf-8")
                return 200, payload

            def run_fx_branch():
                fetch_and_land_fx_month(
                    batch_month="2010-04",
                    bucket="retailpulse-raw",
                    s3_client=s3,
                    http_get=flaky_http_get,
                )
                return load_fx_month_from_minio(
                    batch_month="2010-04",
                    bucket="retailpulse-raw",
                    s3_client=s3,
                    connection_factory=lambda: fx_conn,
                )

            # Attempt 1: retail succeeds, FX fails independently.
            retail_result = run_retail_branch()
            self.assertEqual(retail_result.status, "SUCCEEDED")
            self.assertEqual(retail_result.committed_raw_row_count, 1)

            with self.assertRaises(TimeoutError):
                run_fx_branch()
            self.assertEqual(fx_attempts, 1)
            self.assertEqual(len(fx_conn.rows), 0)

            # Attempt 2: only the failed FX branch retries and succeeds; retail does not re-run.
            fx_result = run_fx_branch()
            self.assertEqual(fx_attempts, 2)
            self.assertEqual(fx_result.affected_row_count, 1)
            self.assertEqual(retail_calls, 1)
            self.assertEqual(len(retail_conn.raw_rows), 1)
            self.assertEqual(
                [b["status"] for b in retail_conn.batches.values()],
                ["SUCCEEDED"],
            )
