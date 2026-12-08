"""Monthly retail CSV partitioning, MinIO seeding, and streaming ingestion."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import csv
from typing import Any, Protocol

from retailpulse.ingestion.raw_loader import (
    EXPECTED_HEADERS,
    DatabaseConnection,
    IngestionResult,
    WorkbookContractError,
    ingest_csv_stream,
    iter_workbook_raw_rows,
    validate_workbook_contract,
)
from retailpulse.ingestion.source_snapshot import compute_sha256


class S3ClientProtocol(Protocol):
    def head_object(self, *, Bucket: str, Key: str) -> Any: ...

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]: ...

    def put_object(self, *, Bucket: str, Key: str, Body: Any, ContentType: str) -> Any: ...


class ImmutableLandingConflictError(ValueError):
    """Raised when attempting to overwrite an existing MinIO key with different bytes."""


@dataclass(frozen=True)
class MonthlySeedRecord:
    batch_month: str
    row_count: int
    csv_sha256: str
    byte_size: int
    csv_key: str
    manifest_key: str
    status: str


def extract_batch_month(invoice_date_raw: str | None) -> str:
    """Extract YYYY-MM from an ISO-formatted InvoiceDate string."""

    if invoice_date_raw is None or not invoice_date_raw.strip():
        raise WorkbookContractError("Cannot partition row with blank InvoiceDate")
    text = invoice_date_raw.strip()
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as error:
        raise WorkbookContractError(f"Invalid InvoiceDate value {text!r}") from error
    return f"{parsed.year:04d}-{parsed.month:02d}"


def _object_exists(s3_client: S3ClientProtocol, *, bucket: str, key: str) -> bool:
    try:
        s3_client.head_object(Bucket=bucket, Key=key)
        return True
    except Exception:
        return False


def _read_existing_manifest(
    s3_client: S3ClientProtocol, *, bucket: str, key: str
) -> dict[str, Any] | None:
    try:
        response = s3_client.get_object(Bucket=bucket, Key=key)
        raw_bytes = response["Body"].read()
        return json.loads(raw_bytes.decode("utf-8"))
    except Exception:
        return None


def seed_monthly_batches(
    workbook_path: Path,
    *,
    bucket: str,
    s3_client: S3ClientProtocol | None,
    months: set[str] | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> list[MonthlySeedRecord]:
    """Split an Online Retail II workbook into deterministic monthly CSVs in MinIO."""

    if not bucket.strip():
        raise ValueError("bucket must not be blank")
    if not dry_run and s3_client is None:
        raise ValueError("s3_client is required unless dry_run=True")

    validate_workbook_contract(workbook_path)
    workbook_sha256 = compute_sha256(workbook_path)
    invoice_date_index = EXPECTED_HEADERS.index("InvoiceDate")

    with tempfile.TemporaryDirectory(prefix="retailpulse-seed-") as temp_dir:
        temp_root = Path(temp_dir)
        writers: dict[str, tuple[Path, Any, Any]] = {}
        row_counts: dict[str, int] = {}

        try:
            for _sheet_name, _row_number, values in iter_workbook_raw_rows(workbook_path):
                batch_month = extract_batch_month(values[invoice_date_index])
                if months is not None and batch_month not in months:
                    continue

                if batch_month not in writers:
                    csv_path = temp_root / f"{batch_month}.csv"
                    handle = csv_path.open("w", encoding="utf-8", newline="")
                    writer = csv.writer(handle, lineterminator="\n")
                    writer.writerow(EXPECTED_HEADERS)
                    writers[batch_month] = (csv_path, handle, writer)
                    row_counts[batch_month] = 0

                _, _, writer = writers[batch_month]
                writer.writerow("" if value is None else value for value in values)
                row_counts[batch_month] += 1
        finally:
            for _, handle, _ in writers.values():
                handle.close()

        records: list[MonthlySeedRecord] = []
        for batch_month in sorted(writers):
            csv_path, _, _ = writers[batch_month]
            csv_sha256 = compute_sha256(csv_path)
            byte_size = csv_path.stat().st_size
            row_count = row_counts[batch_month]
            csv_key = f"retail/month={batch_month}/transactions.csv"
            manifest_key = f"retail/month={batch_month}/manifest.json"

            if dry_run:
                records.append(
                    MonthlySeedRecord(
                        batch_month=batch_month,
                        row_count=row_count,
                        csv_sha256=csv_sha256,
                        byte_size=byte_size,
                        csv_key=csv_key,
                        manifest_key=manifest_key,
                        status="DRY_RUN",
                    )
                )
                continue

            assert s3_client is not None
            existing_manifest = _read_existing_manifest(
                s3_client, bucket=bucket, key=manifest_key
            )
            csv_exists = _object_exists(s3_client, bucket=bucket, key=csv_key)

            if existing_manifest is not None and existing_manifest.get("csv_sha256") != csv_sha256:
                raise ImmutableLandingConflictError(
                    f"Refusing to overwrite {csv_key}: existing csv_sha256 "
                    f"{existing_manifest.get('csv_sha256')!r} differs from {csv_sha256!r}"
                )

            if csv_exists and existing_manifest is None:
                existing_bytes = s3_client.get_object(Bucket=bucket, Key=csv_key)["Body"].read()
                existing_sha = sha256(existing_bytes).hexdigest()
                if existing_sha != csv_sha256:
                    raise ImmutableLandingConflictError(
                        f"Refusing to overwrite {csv_key}: existing object sha256 "
                        f"{existing_sha!r} differs from {csv_sha256!r}"
                    )

            if (
                not force
                and existing_manifest is not None
                and existing_manifest.get("csv_sha256") == csv_sha256
                and existing_manifest.get("row_count") == row_count
                and csv_exists
            ):
                records.append(
                    MonthlySeedRecord(
                        batch_month=batch_month,
                        row_count=row_count,
                        csv_sha256=csv_sha256,
                        byte_size=byte_size,
                        csv_key=csv_key,
                        manifest_key=manifest_key,
                        status="SKIPPED_UNCHANGED",
                    )
                )
                continue

            with csv_path.open("rb") as payload:
                s3_client.put_object(
                    Bucket=bucket,
                    Key=csv_key,
                    Body=payload,
                    ContentType="text/csv",
                )

            manifest_payload = {
                "batch_month": batch_month,
                "source_workbook_sha256": workbook_sha256,
                "csv_sha256": csv_sha256,
                "byte_size": byte_size,
                "row_count": row_count,
                "csv_key": csv_key,
                "seeded_at": datetime.now(UTC).isoformat(),
            }
            s3_client.put_object(
                Bucket=bucket,
                Key=manifest_key,
                Body=json.dumps(manifest_payload, indent=2, sort_keys=True).encode("utf-8"),
                ContentType="application/json",
            )
            records.append(
                MonthlySeedRecord(
                    batch_month=batch_month,
                    row_count=row_count,
                    csv_sha256=csv_sha256,
                    byte_size=byte_size,
                    csv_key=csv_key,
                    manifest_key=manifest_key,
                    status="UPLOADED",
                )
            )

        return records


def ingest_minio_retail_month(
    *,
    batch_month: str,
    bucket: str,
    s3_client: S3ClientProtocol,
    connection_factory: Callable[[], DatabaseConnection],
    source_retrieved_at: datetime | None = None,
) -> IngestionResult:
    """Stream one monthly CSV from MinIO into PostgreSQL raw via COPY."""

    csv_key = f"retail/month={batch_month}/transactions.csv"
    response = s3_client.get_object(Bucket=bucket, Key=csv_key)
    body = response["Body"]
    retrieved_at = source_retrieved_at or datetime.now(UTC)
    return ingest_csv_stream(
        body,
        source_uri=f"s3://{bucket}/{csv_key}",
        original_filename="transactions.csv",
        source_retrieved_at=retrieved_at,
        connection_factory=connection_factory,
        sheet_name=f"month={batch_month}",
    )
