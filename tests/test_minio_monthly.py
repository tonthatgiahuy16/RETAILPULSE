"""Tests for Slice 2 monthly MinIO seeding and streaming CSV COPY ingestion."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
import io
import json
from pathlib import Path
import tempfile
import unittest

from openpyxl import Workbook

from retailpulse.ingestion.minio_monthly import (
    ImmutableLandingConflictError,
    ingest_minio_retail_month,
    seed_monthly_batches,
)
from retailpulse.ingestion.raw_loader import (
    EXPECTED_HEADERS,
    WorkbookContractError,
    ingest_csv_stream,
)
from tests.test_raw_loader import FakeConnection


class _FakeBody:
    def __init__(self, data: bytes) -> None:
        self._stream = io.BytesIO(data)

    def read(self, amt: int | None = None) -> bytes:
        return self._stream.read() if amt is None else self._stream.read(amt)


class FakeS3Client:
    """In-memory S3/MinIO double that tracks put_object calls."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}
        self.put_calls: list[tuple[str, str]] = []

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, int]:
        if (Bucket, Key) not in self.objects:
            raise KeyError(f"Missing {Bucket}/{Key}")
        return {"ContentLength": len(self.objects[(Bucket, Key)])}

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, _FakeBody]:
        if (Bucket, Key) not in self.objects:
            raise KeyError(f"Missing {Bucket}/{Key}")
        return {"Body": _FakeBody(self.objects[(Bucket, Key)])}

    def put_object(self, *, Bucket: str, Key: str, Body: object, ContentType: str) -> None:
        if hasattr(Body, "read"):
            data = Body.read()
        elif isinstance(Body, (bytes, bytearray)):
            data = bytes(Body)
        else:
            raise TypeError(f"Unsupported Body type: {type(Body)!r}")
        self.objects[(Bucket, Key)] = data
        self.put_calls.append((Bucket, Key))


def _build_multi_month_workbook(path: Path) -> None:
    workbook = Workbook()
    sheet1 = workbook.active
    sheet1.title = "Year 2009-2010"
    sheet1.append(list(EXPECTED_HEADERS))
    sheet1.append(
        [
            "489434",
            "85048",
            "15CM CHRISTMAS GLASS BALL 20 LIGHTS",
            12,
            datetime(2010, 1, 15, 9, 30, 0),
            Decimal("6.95"),
            13085,
            "United Kingdom",
        ]
    )
    sheet1.append(
        [
            "489435",
            "22086",
            None,
            -2,
            datetime(2010, 2, 3, 14, 15, 0),
            Decimal("2.55"),
            None,
            "United Kingdom",
        ]
    )

    sheet2 = workbook.create_sheet("Year 2010-2011")
    sheet2.append(list(EXPECTED_HEADERS))
    sheet2.append(
        [
            "489436",
            "21232",
            "STRAWBERRY CERAMIC TRINKET BOX",
            6,
            datetime(2010, 1, 20, 11, 0, 0),
            Decimal("1.25"),
            17850,
            "France",
        ]
    )
    workbook.save(path)


class MinioMonthlySliceTests(unittest.TestCase):
    def test_seed_is_deterministic_and_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            workbook_path = Path(tmpdir) / "retail.xlsx"
            _build_multi_month_workbook(workbook_path)
            s3 = FakeS3Client()

            dry_records = seed_monthly_batches(
                workbook_path, bucket="retailpulse-raw", s3_client=None, dry_run=True
            )
            self.assertEqual([r.batch_month for r in dry_records], ["2010-01", "2010-02"])
            self.assertEqual([r.row_count for r in dry_records], [2, 1])
            self.assertTrue(all(r.status == "DRY_RUN" for r in dry_records))

            first = seed_monthly_batches(workbook_path, bucket="retailpulse-raw", s3_client=s3)
            self.assertEqual([r.status for r in first], ["UPLOADED", "UPLOADED"])
            self.assertEqual(
                [r.csv_sha256 for r in first], [r.csv_sha256 for r in dry_records]
            )
            self.assertEqual(len(s3.put_calls), 4)  # 2 CSVs + 2 manifests

            # Re-running on unchanged workbook must not re-upload or alter hashes.
            second = seed_monthly_batches(workbook_path, bucket="retailpulse-raw", s3_client=s3)
            self.assertEqual(
                [r.status for r in second], ["SKIPPED_UNCHANGED", "SKIPPED_UNCHANGED"]
            )
            self.assertEqual(len(s3.put_calls), 4)

            # Removing the CSV object while manifest remains triggers clean re-upload.
            del s3.objects[("retailpulse-raw", "retail/month=2010-02/transactions.csv")]
            third = seed_monthly_batches(workbook_path, bucket="retailpulse-raw", s3_client=s3)
            self.assertEqual([r.status for r in third], ["SKIPPED_UNCHANGED", "UPLOADED"])
            manifest_2010_01 = json.loads(
                s3.objects[("retailpulse-raw", "retail/month=2010-01/manifest.json")].decode(
                    "utf-8"
                )
            )
            self.assertEqual(manifest_2010_01["row_count"], 2)

            # force=True with identical bytes is allowed, but different hash must fail.
            forced_same = seed_monthly_batches(
                workbook_path, bucket="retailpulse-raw", s3_client=s3, force=True
            )
            self.assertEqual([r.status for r in forced_same], ["UPLOADED", "UPLOADED"])

            workbook_modified = Path(tmpdir) / "retail_modified.xlsx"
            wb = Workbook()
            ws = wb.active
            ws.append(list(EXPECTED_HEADERS))
            ws.append(
                [
                    "999999",
                    "85048",
                    "CHANGED ROW",
                    1,
                    datetime(2010, 1, 15, 9, 30, 0),
                    Decimal("9.99"),
                    13085,
                    "United Kingdom",
                ]
            )
            wb.save(workbook_modified)

            with self.assertRaises(ImmutableLandingConflictError):
                seed_monthly_batches(
                    workbook_modified, bucket="retailpulse-raw", s3_client=s3, force=True
                )

    def test_ingest_minio_retail_month_and_reingest_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            workbook_path = Path(tmpdir) / "retail.xlsx"
            _build_multi_month_workbook(workbook_path)
            s3 = FakeS3Client()
            seed_monthly_batches(workbook_path, bucket="retailpulse-raw", s3_client=s3)

            conn = FakeConnection()
            retrieved_at = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)

            first = ingest_minio_retail_month(
                batch_month="2010-01",
                bucket="retailpulse-raw",
                s3_client=s3,
                connection_factory=lambda: conn,
                source_retrieved_at=retrieved_at,
            )
            self.assertEqual(first.status, "SUCCEEDED")
            self.assertEqual(first.source_row_count, 2)
            self.assertEqual(first.committed_raw_row_count, 2)
            self.assertEqual(len(conn.raw_rows), 2)
            self.assertEqual(conn.raw_rows[0][1], "month=2010-01")
            self.assertEqual(conn.raw_rows[0][2], 2)
            self.assertEqual(conn.raw_rows[1][2], 3)

            # Re-ingesting the same month skips without duplicating raw rows.
            second = ingest_minio_retail_month(
                batch_month="2010-01",
                bucket="retailpulse-raw",
                s3_client=s3,
                connection_factory=lambda: conn,
                source_retrieved_at=retrieved_at,
            )
            self.assertEqual(second.status, "SKIPPED_ALREADY_LOADED")
            self.assertEqual(second.source_file_id, first.source_file_id)
            self.assertEqual(len(conn.raw_rows), 2)

            # Ingesting a second month preserves NULLs and adds only that month's rows.
            third = ingest_minio_retail_month(
                batch_month="2010-02",
                bucket="retailpulse-raw",
                s3_client=s3,
                connection_factory=lambda: conn,
                source_retrieved_at=retrieved_at,
            )
            self.assertEqual(third.status, "SUCCEEDED")
            self.assertEqual(third.committed_raw_row_count, 1)
            self.assertEqual(len(conn.raw_rows), 3)
            self.assertIsNone(conn.raw_rows[2][6])  # Description is NULL
            self.assertIsNone(conn.raw_rows[2][10])  # Customer ID is NULL

    def test_ingest_csv_stream_rejects_bad_header_and_empty_stream(self) -> None:
        conn = FakeConnection()
        retrieved_at = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)

        with self.assertRaises(WorkbookContractError):
            ingest_csv_stream(
                io.BytesIO(b"Wrong,Header\n1,2\n"),
                source_uri="s3://retailpulse-raw/retail/month=2010-01/transactions.csv",
                original_filename="transactions.csv",
                source_retrieved_at=retrieved_at,
                connection_factory=lambda: conn,
                sheet_name="month=2010-01",
            )
        self.assertEqual(len(conn.raw_rows), 0)
        self.assertEqual(list(conn.batches.values())[-1]["status"], "FAILED")

        with self.assertRaises(ValueError):
            ingest_csv_stream(
                io.BytesIO(b""),
                source_uri="s3://retailpulse-raw/retail/month=2010-01/transactions.csv",
                original_filename="transactions.csv",
                source_retrieved_at=retrieved_at,
                connection_factory=lambda: conn,
                sheet_name="month=2010-01",
            )
        self.assertEqual(len(conn.raw_rows), 0)
