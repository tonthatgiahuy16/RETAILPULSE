"""Seed monthly retail CSV partitions from the Online Retail II workbook to MinIO."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from retailpulse.ingestion.minio_monthly import seed_monthly_batches


def _build_s3_client(endpoint_url: str, access_key: str, secret_key: str):
    import boto3

    return boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Seed deterministic monthly retail CSVs from XLSX into MinIO."
    )
    parser.add_argument(
        "--workbook",
        type=Path,
        default=Path("data/raw/online_retail_ii/online_retail_II.xlsx"),
        help="Path to the Online Retail II workbook.",
    )
    parser.add_argument(
        "--bucket",
        default=os.environ.get("MINIO_BUCKET", "retailpulse-raw"),
        help="Target MinIO bucket name.",
    )
    parser.add_argument(
        "--endpoint",
        default=os.environ.get("MINIO_ENDPOINT", "http://127.0.0.1:19000"),
        help="MinIO S3 endpoint URL.",
    )
    parser.add_argument(
        "--months",
        default="",
        help="Optional comma-separated list of YYYY-MM months to seed.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Upload even if manifest csv_sha256 already matches.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute monthly row counts and SHA-256 without uploading to MinIO.",
    )
    args = parser.parse_args()

    selected_months = {m.strip() for m in args.months.split(",") if m.strip()} or None
    s3_client = None
    if not args.dry_run:
        access_key = os.environ.get("MINIO_ACCESS_KEY", "minioadmin")
        secret_key = os.environ.get("MINIO_SECRET_KEY", "minioadmin")
        s3_client = _build_s3_client(args.endpoint, access_key, secret_key)

    records = seed_monthly_batches(
        args.workbook,
        bucket=args.bucket,
        s3_client=s3_client,
        months=selected_months,
        force=args.force,
        dry_run=args.dry_run,
    )

    total_rows = sum(record.row_count for record in records)
    uploaded = sum(record.status == "UPLOADED" for record in records)
    skipped = sum(record.status == "SKIPPED_UNCHANGED" for record in records)
    for record in records:
        print(
            f"{record.batch_month}  rows={record.row_count:>7}  "
            f"bytes={record.byte_size:>9}  sha256={record.csv_sha256[:12]}  {record.status}"
        )
    print(
        f"Summary: months={len(records)} total_rows={total_rows} "
        f"uploaded={uploaded} skipped_unchanged={skipped}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
