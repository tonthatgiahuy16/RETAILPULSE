"""Transactional PostgreSQL ingestion for immutable Online Retail II snapshots."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
import csv
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
import io
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import IO, Any, Protocol
from uuid import UUID, uuid4

from openpyxl import load_workbook

from retailpulse.ingestion.source_snapshot import SourceSnapshot, materialized_snapshot


EXPECTED_HEADERS = (
    "Invoice",
    "StockCode",
    "Description",
    "Quantity",
    "InvoiceDate",
    "Price",
    "Customer ID",
    "Country",
)


class CopyWriter(Protocol):
    def write_row(self, row: Sequence[Any]) -> Any: ...


class DatabaseCursor(Protocol):
    def execute(self, query: str, parameters: tuple[Any, ...] | None = None) -> Any: ...

    def copy(self, statement: str) -> AbstractContextManager[CopyWriter]: ...

    def fetchone(self) -> tuple[Any, ...] | None: ...

    def close(self) -> None: ...


class DatabaseConnection(Protocol):
    def cursor(self) -> DatabaseCursor: ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...


class WorkbookContractError(ValueError):
    """Raised when the source is not the workbook covered by this slice."""


class ReconciliationError(RuntimeError):
    """Raised when the database row count differs from the source count."""


@dataclass(frozen=True)
class IngestionResult:
    batch_id: UUID
    status: str
    source_file_id: int | None
    source_row_count: int
    committed_raw_row_count: int


@contextmanager
def _cursor(connection: DatabaseConnection) -> Iterator[DatabaseCursor]:
    cursor = connection.cursor()
    try:
        yield cursor
    finally:
        cursor.close()


def _normalise_raw_value(value: Any) -> str | None:
    """Represent a workbook cell without assigning it a business meaning."""

    if value is None:
        return None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value)


def validate_workbook_contract(workbook_path: Path) -> None:
    """Reject missing, empty, or header-incompatible workbooks before raw writes."""

    if not workbook_path.is_file():
        raise FileNotFoundError(f"Workbook does not exist or is not a file: {workbook_path}")

    workbook = load_workbook(workbook_path, read_only=True, data_only=False)
    try:
        if not workbook.worksheets:
            raise WorkbookContractError("Workbook has no worksheets")
        for sheet in workbook.worksheets:
            header = next(sheet.iter_rows(min_row=1, max_row=1, values_only=True), None)
            normalised_header = tuple(_normalise_raw_value(value) for value in header or ())
            if normalised_header != EXPECTED_HEADERS:
                raise WorkbookContractError(
                    f"Sheet {sheet.title!r} header does not match the Online Retail II contract: "
                    f"{normalised_header!r}"
                )
    finally:
        workbook.close()


def iter_workbook_raw_rows(workbook_path: Path) -> Iterator[tuple[str, int, tuple[str | None, ...]]]:
    """Yield every physical data row with its immutable sheet/row lineage."""

    workbook = load_workbook(workbook_path, read_only=True, data_only=False)
    try:
        for sheet in workbook.worksheets:
            for source_row_number, values in enumerate(
                sheet.iter_rows(min_row=2, values_only=True), start=2
            ):
                if len(values) != len(EXPECTED_HEADERS):
                    raise WorkbookContractError(
                        f"Sheet {sheet.title!r}, row {source_row_number} has {len(values)} columns; "
                        f"expected {len(EXPECTED_HEADERS)}"
                    )
                yield (
                    sheet.title,
                    source_row_number,
                    tuple(_normalise_raw_value(value) for value in values),
                )
    finally:
        workbook.close()


def _record_started_batch(connection: DatabaseConnection, batch_id: UUID) -> None:
    with _cursor(connection) as cursor:
        cursor.execute(
            """
            insert into ops.ingestion_batch (batch_id, status)
            values (%s, 'STARTED')
            """,
            (batch_id,),
        )
    connection.commit()


def _record_failed_batch(
    connection: DatabaseConnection, batch_id: UUID, error: Exception
) -> None:
    with _cursor(connection) as cursor:
        cursor.execute(
            """
            update ops.ingestion_batch
            set status = 'FAILED', failure_reason = %s
            where batch_id = %s
            """,
            (f"{type(error).__name__}: {error}", batch_id),
        )
    connection.commit()


def _advisory_lock(cursor: DatabaseCursor, sha256_hex: str) -> None:
    """Serialize attempts for one payload without blocking unrelated snapshots."""

    cursor.execute(
        "select pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (sha256_hex,),
    )


def _stream_raw_rows(
    cursor: DatabaseCursor,
    workbook_path: Path,
    *,
    source_file_id: int,
    batch_id: UUID,
) -> int:
    return _copy_raw_rows(
        cursor,
        iter_workbook_raw_rows(workbook_path),
        source_file_id=source_file_id,
        batch_id=batch_id,
    )


def _copy_raw_rows(
    cursor: DatabaseCursor,
    rows: Iterable[tuple[str, int, tuple[str | None, ...]]],
    *,
    source_file_id: int,
    batch_id: UUID,
) -> int:
    copy_sql = """
        copy raw.online_retail_line (
            source_file_id, sheet_name, source_row_number, first_ingestion_batch_id,
            invoice_no_raw, stock_code_raw, description_raw, quantity_raw, invoice_date_raw,
            unit_price_raw, customer_id_raw, country_raw
        ) from stdin
    """
    source_row_count = 0
    rows_iter = iter(rows)
    try:
        with cursor.copy(copy_sql) as copy:
            for sheet_name, source_row_number, values in rows_iter:
                copy.write_row((source_file_id, sheet_name, source_row_number, batch_id, *values))
                source_row_count += 1
    finally:
        close_fn = getattr(rows_iter, "close", None)
        if callable(close_fn):
            close_fn()

    return source_row_count


def _normalise_csv_cell(value: str) -> str | None:
    return None if value == "" else value


def validate_csv_contract(csv_path: Path) -> None:
    """Reject missing, empty, or header-incompatible CSV payloads before raw writes."""

    if not csv_path.is_file():
        raise FileNotFoundError(f"CSV file does not exist or is not a file: {csv_path}")

    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        header = next(reader, None)
        if header is None:
            raise WorkbookContractError("CSV stream has no header row")
        if tuple(header) != EXPECTED_HEADERS:
            raise WorkbookContractError(
                f"CSV header does not match the Online Retail II contract: {tuple(header)!r}"
            )


def iter_csv_raw_rows(
    csv_path: Path, *, sheet_name: str
) -> Iterator[tuple[str, int, tuple[str | None, ...]]]:
    """Yield every physical CSV data row with 1-based file line lineage (starting at 2)."""

    if not sheet_name.strip():
        raise ValueError("sheet_name must not be blank")

    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        header = next(reader, None)
        if header is None or tuple(header) != EXPECTED_HEADERS:
            raise WorkbookContractError(
                f"CSV header does not match the Online Retail II contract: {tuple(header or ())!r}"
            )
        for source_row_number, row in enumerate(reader, start=2):
            if len(row) != len(EXPECTED_HEADERS):
                raise WorkbookContractError(
                    f"CSV {sheet_name!r}, row {source_row_number} has {len(row)} columns; "
                    f"expected {len(EXPECTED_HEADERS)}"
                )
            yield (
                sheet_name,
                source_row_number,
                tuple(_normalise_csv_cell(cell) for cell in row),
            )


@contextmanager
def _materialized_csv_stream(
    csv_stream: IO[bytes] | Iterable[bytes],
    *,
    chunk_size: int = 1_048_576,
) -> Iterator[tuple[Path, int, str]]:
    """Spool a byte stream to a temporary file while computing byte size and SHA-256."""

    with NamedTemporaryFile(prefix="retailpulse-csv-", suffix=".csv", delete=False) as temp_file:
        temp_path = Path(temp_file.name)
        digest = sha256()
        byte_size = 0

        try:
            if hasattr(csv_stream, "read"):
                read_fn = csv_stream.read
                while chunk := read_fn(chunk_size):
                    temp_file.write(chunk)
                    digest.update(chunk)
                    byte_size += len(chunk)
            else:
                for chunk in csv_stream:
                    if not chunk:
                        continue
                    temp_file.write(chunk)
                    digest.update(chunk)
                    byte_size += len(chunk)
        except Exception:
            temp_file.close()
            temp_path.unlink(missing_ok=True)
            raise

    if byte_size == 0:
        temp_path.unlink(missing_ok=True)
        raise ValueError("CSV stream is empty")

    try:
        yield temp_path, byte_size, digest.hexdigest()
    finally:
        temp_path.unlink(missing_ok=True)


def _ingest_validated_payload(
    connection: DatabaseConnection,
    *,
    batch_id: UUID,
    sha256_hex: str,
    source_uri: str,
    original_filename: str,
    byte_size: int,
    source_retrieved_at: datetime,
    row_iterator_factory: Callable[[], Iterable[tuple[str, int, tuple[str | None, ...]]]],
) -> IngestionResult:
    """Shared transactional ingestion path for workbooks and monthly CSV streams."""

    with _cursor(connection) as cursor:
        _advisory_lock(cursor, sha256_hex)
        cursor.execute(
            """
            select
                source_file.source_file_id,
                source_file.expected_row_count,
                exists (
                    select 1
                    from ops.ingestion_batch as successful_batch
                    where successful_batch.source_file_id = source_file.source_file_id
                      and successful_batch.status = 'SUCCEEDED'
                      and successful_batch.committed_row_count = source_file.expected_row_count
                ) as has_successful_batch
            from ops.source_file as source_file
            where source_file.sha256 = %s
            """,
            (sha256_hex,),
        )
        existing = cursor.fetchone()

        if existing is not None:
            source_file_id, expected_row_count, has_successful_batch = (
                int(existing[0]),
                int(existing[1]),
                bool(existing[2]),
            )
            cursor.execute(
                "select count(*) from raw.online_retail_line where source_file_id = %s",
                (source_file_id,),
            )
            raw_row_count = int(cursor.fetchone()[0])
            if raw_row_count != expected_row_count:
                raise ReconciliationError(
                    f"Existing source_file_id {source_file_id} records {expected_row_count} "
                    f"rows but raw contains {raw_row_count}"
                )
            if not has_successful_batch:
                raise ReconciliationError(
                    f"Existing source_file_id {source_file_id} has no reconciled SUCCEEDED batch"
                )
            cursor.execute(
                """
                update ops.ingestion_batch
                set source_file_id = %s,
                    status = 'SKIPPED_ALREADY_LOADED',
                    completed_at = now(),
                    committed_row_count = 0
                where batch_id = %s
                """,
                (source_file_id, batch_id),
            )
            connection.commit()
            return IngestionResult(
                batch_id=batch_id,
                status="SKIPPED_ALREADY_LOADED",
                source_file_id=source_file_id,
                source_row_count=expected_row_count,
                committed_raw_row_count=raw_row_count,
            )

        cursor.execute(
            """
            insert into ops.source_file (
                sha256, source_uri, original_filename, byte_size,
                source_retrieved_at, expected_row_count
            ) values (%s, %s, %s, %s, %s, %s)
            returning source_file_id
            """,
            (
                sha256_hex,
                source_uri,
                original_filename,
                byte_size,
                source_retrieved_at.astimezone(UTC),
                0,
            ),
        )
        source_file_id = int(cursor.fetchone()[0])
        source_row_count = _copy_raw_rows(
            cursor,
            row_iterator_factory(),
            source_file_id=source_file_id,
            batch_id=batch_id,
        )
        cursor.execute(
            "select count(*) from raw.online_retail_line where source_file_id = %s",
            (source_file_id,),
        )
        committed_raw_row_count = int(cursor.fetchone()[0])
        if committed_raw_row_count != source_row_count:
            raise ReconciliationError(
                f"Source contains {source_row_count} rows but raw has {committed_raw_row_count}"
            )
        cursor.execute(
            """
            update ops.source_file
            set expected_row_count = %s
            where source_file_id = %s
            """,
            (source_row_count, source_file_id),
        )
        cursor.execute(
            """
            update ops.ingestion_batch
            set source_file_id = %s,
                status = 'SUCCEEDED',
                completed_at = now(),
                committed_row_count = %s
            where batch_id = %s
            """,
            (source_file_id, committed_raw_row_count, batch_id),
        )
    connection.commit()
    return IngestionResult(
        batch_id=batch_id,
        status="SUCCEEDED",
        source_file_id=source_file_id,
        source_row_count=source_row_count,
        committed_raw_row_count=committed_raw_row_count,
    )


def _close_connection(connection: DatabaseConnection) -> None:
    close_fn = getattr(connection, "close", None)
    if callable(close_fn):
        close_fn()


def ingest_workbook(
    workbook_path: Path,
    *,
    source_uri: str,
    source_retrieved_at: datetime,
    connection_factory: Callable[[], DatabaseConnection],
) -> IngestionResult:
    """Ingest one workbook under the Slice 1 transaction and retry contract.

    The STARTED/FAILED audit entries are deliberately committed separately. All
    source-manifest, raw-row, and SUCCEEDED changes belong to one transaction.
    """

    connection = connection_factory()
    batch_id = uuid4()

    try:
        _record_started_batch(connection, batch_id)
        if not source_uri.strip():
            raise ValueError("source_uri must not be blank")
        if source_retrieved_at.tzinfo is None:
            raise ValueError("source_retrieved_at must include a timezone")

        with materialized_snapshot(workbook_path, source_uri=source_uri) as snapshot:
            validate_workbook_contract(snapshot.local_path)
            return _ingest_validated_payload(
                connection,
                batch_id=batch_id,
                sha256_hex=snapshot.sha256_hex,
                source_uri=snapshot.source_uri,
                original_filename=snapshot.original_filename,
                byte_size=snapshot.byte_size,
                source_retrieved_at=source_retrieved_at,
                row_iterator_factory=lambda: iter_workbook_raw_rows(snapshot.local_path),
            )
    except Exception as error:
        connection.rollback()
        _record_failed_batch(connection, batch_id, error)
        raise
    finally:
        _close_connection(connection)


def ingest_csv_stream(
    csv_stream: IO[bytes] | Iterable[bytes],
    *,
    source_uri: str,
    original_filename: str,
    source_retrieved_at: datetime,
    connection_factory: Callable[[], DatabaseConnection],
    sheet_name: str = "csv",
) -> IngestionResult:
    """Ingest a monthly CSV byte stream via COPY under the same snapshot/retry contract."""

    connection = connection_factory()
    batch_id = uuid4()

    try:
        _record_started_batch(connection, batch_id)
        if not source_uri.strip():
            raise ValueError("source_uri must not be blank")
        if not original_filename.strip():
            raise ValueError("original_filename must not be blank")
        if not sheet_name.strip():
            raise ValueError("sheet_name must not be blank")
        if source_retrieved_at.tzinfo is None:
            raise ValueError("source_retrieved_at must include a timezone")

        with _materialized_csv_stream(csv_stream) as (temp_path, byte_size, sha256_hex):
            validate_csv_contract(temp_path)
            return _ingest_validated_payload(
                connection,
                batch_id=batch_id,
                sha256_hex=sha256_hex,
                source_uri=source_uri,
                original_filename=original_filename,
                byte_size=byte_size,
                source_retrieved_at=source_retrieved_at,
                row_iterator_factory=lambda: iter_csv_raw_rows(temp_path, sheet_name=sheet_name),
            )
    except Exception as error:
        connection.rollback()
        _record_failed_batch(connection, batch_id, error)
        raise
    finally:
        _close_connection(connection)


def connect_psycopg(dsn: str) -> DatabaseConnection:
    """Create the production connection lazily so unit tests need no driver."""

    try:
        import psycopg
    except ModuleNotFoundError as error:
        raise RuntimeError(
            "PostgreSQL support is not installed. Install the project dependencies first."
        ) from error
    return psycopg.connect(dsn)
