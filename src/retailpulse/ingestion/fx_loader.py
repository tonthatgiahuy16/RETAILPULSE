"""Monthly Frankfurter FX client, MinIO raw JSON/metadata landing, and Postgres loader."""

from __future__ import annotations

import calendar
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from typing import Any, Protocol
import urllib.request

from retailpulse.ingestion.minio_monthly import ImmutableLandingConflictError, S3ClientProtocol
from retailpulse.ingestion.raw_loader import DatabaseConnection


DEFAULT_FRANKFURTER_BASE_URL = "https://api.frankfurter.dev/v1"


class HttpGetProtocol(Protocol):
    def __call__(self, url: str, *, timeout_seconds: float = 30.0) -> tuple[int, bytes]: ...


@dataclass(frozen=True)
class FxRateRow:
    base_currency: str
    quote_currency: str
    rate_date: date
    rate: Decimal


@dataclass(frozen=True)
class FxLandingResult:
    batch_month: str
    rates_key: str
    metadata_key: str
    payload_sha256: str
    rate_count: int
    status: str


@dataclass(frozen=True)
class FxLoadResult:
    batch_month: str
    source_uri: str
    raw_sha256: str
    parsed_rate_count: int
    affected_row_count: int


def default_http_get(url: str, *, timeout_seconds: float = 30.0) -> tuple[int, bytes]:
    """Fetch a URL using stdlib urllib with a clear User-Agent."""

    request = urllib.request.Request(
        url,
        headers={"User-Agent": "RetailPulse/0.1 (+https://github.com/tonthatgiahuy16/RETAILPULSE)"},
    )
    with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
        return int(response.status), response.read()


def month_fetch_window(batch_month: str, *, lookback_days: int = 7) -> tuple[date, date]:
    """Return (lookback_start, month_end) for YYYY-MM so month-start weekends have a prior rate."""

    if lookback_days < 0:
        raise ValueError("lookback_days must be non-negative")
    parts = batch_month.strip().split("-")
    if len(parts) != 2:
        raise ValueError(f"batch_month must be YYYY-MM, got {batch_month!r}")
    year, month = int(parts[0]), int(parts[1])
    month_start = date(year, month, 1)
    last_day = calendar.monthrange(year, month)[1]
    month_end = date(year, month, last_day)
    return month_start - timedelta(days=lookback_days), month_end


def build_frankfurter_url(
    batch_month: str,
    *,
    base_currency: str = "GBP",
    quote_currency: str = "USD",
    base_url: str = DEFAULT_FRANKFURTER_BASE_URL,
    lookback_days: int = 7,
) -> tuple[str, date, date]:
    start_date, end_date = month_fetch_window(batch_month, lookback_days=lookback_days)
    url = (
        f"{base_url.rstrip('/')}/{start_date.isoformat()}..{end_date.isoformat()}"
        f"?base={base_currency}&symbols={quote_currency}"
    )
    return url, start_date, end_date


def parse_frankfurter_payload(
    payload_bytes: bytes,
    *,
    expected_base: str = "GBP",
    expected_quote: str = "USD",
) -> list[FxRateRow]:
    """Parse and validate a Frankfurter time-series JSON payload."""

    data = json.loads(payload_bytes.decode("utf-8"))
    base = str(data.get("base", "")).upper()
    if base != expected_base.upper():
        raise ValueError(f"Expected base currency {expected_base!r}, got {base!r}")

    rates_by_date = data.get("rates")
    if not isinstance(rates_by_date, dict) or not rates_by_date:
        raise ValueError("Frankfurter payload contains no rates")

    rows: list[FxRateRow] = []
    quote_upper = expected_quote.upper()
    for rate_date_str in sorted(rates_by_date):
        day_rates = rates_by_date[rate_date_str]
        if not isinstance(day_rates, dict) or quote_upper not in day_rates:
            raise ValueError(f"Missing quote currency {quote_upper!r} on {rate_date_str}")
        parsed_date = date.fromisoformat(rate_date_str)
        parsed_rate = Decimal(str(day_rates[quote_upper]))
        if parsed_rate <= 0:
            raise ValueError(f"FX rate must be positive, got {parsed_rate} on {rate_date_str}")
        rows.append(
            FxRateRow(
                base_currency=base,
                quote_currency=quote_upper,
                rate_date=parsed_date,
                rate=parsed_rate,
            )
        )
    return rows


def _read_json_if_exists(s3_client: S3ClientProtocol, *, bucket: str, key: str) -> dict[str, Any] | None:
    try:
        raw = s3_client.get_object(Bucket=bucket, Key=key)["Body"].read()
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return None


def _object_exists(s3_client: S3ClientProtocol, *, bucket: str, key: str) -> bool:
    try:
        s3_client.head_object(Bucket=bucket, Key=key)
        return True
    except Exception:
        return False


def fetch_and_land_fx_month(
    *,
    batch_month: str,
    bucket: str,
    s3_client: S3ClientProtocol,
    base_currency: str = "GBP",
    quote_currency: str = "USD",
    base_url: str = DEFAULT_FRANKFURTER_BASE_URL,
    lookback_days: int = 7,
    http_get: HttpGetProtocol = default_http_get,
) -> FxLandingResult:
    """Fetch monthly FX rates from Frankfurter and land raw JSON + metadata in MinIO."""

    request_url, start_date, end_date = build_frankfurter_url(
        batch_month,
        base_currency=base_currency,
        quote_currency=quote_currency,
        base_url=base_url,
        lookback_days=lookback_days,
    )
    http_status, payload_bytes = http_get(request_url)
    if http_status != 200:
        raise RuntimeError(f"Frankfurter request failed with HTTP {http_status}: {request_url}")

    rows = parse_frankfurter_payload(
        payload_bytes,
        expected_base=base_currency,
        expected_quote=quote_currency,
    )
    payload_sha256 = sha256(payload_bytes).hexdigest()
    rates_key = f"fx/month={batch_month}/rates.json"
    metadata_key = f"fx/month={batch_month}/metadata.json"

    existing_meta = _read_json_if_exists(s3_client, bucket=bucket, key=metadata_key)
    rates_exist = _object_exists(s3_client, bucket=bucket, key=rates_key)

    if existing_meta is not None and existing_meta.get("payload_sha256") != payload_sha256:
        raise ImmutableLandingConflictError(
            f"Refusing to overwrite {rates_key}: existing payload_sha256 "
            f"{existing_meta.get('payload_sha256')!r} differs from {payload_sha256!r}"
        )

    if (
        existing_meta is not None
        and existing_meta.get("payload_sha256") == payload_sha256
        and rates_exist
    ):
        return FxLandingResult(
            batch_month=batch_month,
            rates_key=rates_key,
            metadata_key=metadata_key,
            payload_sha256=payload_sha256,
            rate_count=len(rows),
            status="SKIPPED_UNCHANGED",
        )

    fetched_at = datetime.now(UTC).isoformat()
    metadata = {
        "batch_month": batch_month,
        "base_currency": base_currency.upper(),
        "quote_currency": quote_currency.upper(),
        "lookback_start_date": start_date.isoformat(),
        "month_end_date": end_date.isoformat(),
        "request_url": request_url,
        "http_status": http_status,
        "fetched_at": fetched_at,
        "payload_sha256": payload_sha256,
        "rate_count": len(rows),
        "rates_key": rates_key,
    }
    s3_client.put_object(
        Bucket=bucket,
        Key=rates_key,
        Body=payload_bytes,
        ContentType="application/json",
    )
    s3_client.put_object(
        Bucket=bucket,
        Key=metadata_key,
        Body=json.dumps(metadata, indent=2, sort_keys=True).encode("utf-8"),
        ContentType="application/json",
    )
    return FxLandingResult(
        batch_month=batch_month,
        rates_key=rates_key,
        metadata_key=metadata_key,
        payload_sha256=payload_sha256,
        rate_count=len(rows),
        status="UPLOADED",
    )


def load_fx_month_from_minio(
    *,
    batch_month: str,
    bucket: str,
    s3_client: S3ClientProtocol,
    connection_factory: Callable[[], DatabaseConnection],
    base_currency: str = "GBP",
    quote_currency: str = "USD",
) -> FxLoadResult:
    """Load landed FX JSON + metadata from MinIO into raw.fx_rate_daily idempotently."""

    rates_key = f"fx/month={batch_month}/rates.json"
    metadata_key = f"fx/month={batch_month}/metadata.json"

    payload_bytes = s3_client.get_object(Bucket=bucket, Key=rates_key)["Body"].read()
    metadata_bytes = s3_client.get_object(Bucket=bucket, Key=metadata_key)["Body"].read()
    metadata = json.loads(metadata_bytes.decode("utf-8"))

    payload_sha256 = sha256(payload_bytes).hexdigest()
    if metadata.get("payload_sha256") != payload_sha256:
        raise ValueError(
            f"FX payload checksum mismatch for {rates_key}: "
            f"manifest={metadata.get('payload_sha256')!r}, actual={payload_sha256!r}"
        )

    rows = parse_frankfurter_payload(
        payload_bytes,
        expected_base=base_currency,
        expected_quote=quote_currency,
    )
    source_uri = f"s3://{bucket}/{rates_key}"
    request_url = str(metadata["request_url"])
    fetched_at = datetime.fromisoformat(str(metadata["fetched_at"]))

    connection = connection_factory()
    affected = 0
    try:
        cursor = connection.cursor()
        try:
            for row in rows:
                cursor.execute(
                    """
                    select rate
                    from raw.fx_rate_daily
                    where base_currency = %s
                      and quote_currency = %s
                      and rate_date = %s
                    """,
                    (row.base_currency, row.quote_currency, row.rate_date),
                )
                existing = cursor.fetchone() if hasattr(cursor, "fetchone") else None
                if existing is not None:
                    existing_rate = Decimal(str(existing[0]))
                    if existing_rate != row.rate:
                        raise ImmutableLandingConflictError(
                            f"FX rate revision detected for {row.base_currency}/{row.quote_currency} "
                            f"on {row.rate_date}: existing={existing_rate}, incoming={row.rate}. "
                            "Historical FX rates are immutable; revision requires explicit "
                            "reload and dbt --full-refresh."
                        )
                    continue

                cursor.execute(
                    """
                    insert into raw.fx_rate_daily (
                        base_currency, quote_currency, rate_date, rate,
                        source_uri, request_url, raw_sha256, fetched_at
                    ) values (%s, %s, %s, %s, %s, %s, %s, %s)
                    on conflict (base_currency, quote_currency, rate_date) do nothing
                    """,
                    (
                        row.base_currency,
                        row.quote_currency,
                        row.rate_date,
                        row.rate,
                        source_uri,
                        request_url,
                        payload_sha256,
                        fetched_at,
                    ),
                )
                affected += getattr(cursor, "rowcount", 0) or 0
        finally:
            cursor.close()
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        close_fn = getattr(connection, "close", None)
        if callable(close_fn):
            close_fn()

    return FxLoadResult(
        batch_month=batch_month,
        source_uri=source_uri,
        raw_sha256=payload_sha256,
        parsed_rate_count=len(rows),
        affected_row_count=affected,
    )
