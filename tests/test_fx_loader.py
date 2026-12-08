"""Unit tests for Slice 3 Frankfurter FX client, MinIO landing, and Postgres loader."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import json
import unittest

from retailpulse.ingestion.fx_loader import (
    fetch_and_land_fx_month,
    load_fx_month_from_minio,
    month_fetch_window,
)
from retailpulse.ingestion.minio_monthly import ImmutableLandingConflictError
from tests.test_minio_monthly import FakeS3Client


SAMPLE_FRANKFURTER_JSON = json.dumps(
    {
        "amount": 1.0,
        "base": "GBP",
        "start_date": "2010-01-25",
        "end_date": "2010-02-28",
        "rates": {
            "2010-02-05": {"USD": 1.5625},
            "2010-02-08": {"USD": 1.5550},
        },
    }
).encode("utf-8")


class _FakeFxCursor:
    def __init__(self, conn: "_FakeFxConnection") -> None:
        self.conn = conn
        self.rowcount = 0
        self._fetchone: tuple[object, ...] | None = None

    def execute(self, query: str, params: tuple[object, ...] | None = None) -> None:
        if self.conn.fail_on_execute:
            raise RuntimeError("simulated db failure")
        assert params is not None
        normalized = " ".join(query.lower().split())
        if normalized.startswith("select rate from raw.fx_rate_daily"):
            key = (params[0], params[1], params[2])
            existing = self.conn.rows.get(key)
            self._fetchone = (existing["rate"],) if existing is not None else None
            self.rowcount = 0
            return

        key = (params[0], params[1], params[2])
        if key not in self.conn.rows and key not in self.conn.pending:
            self.conn.pending[key] = {
                "rate": params[3],
                "source_uri": params[4],
                "request_url": params[5],
                "raw_sha256": params[6],
            }
            self.rowcount = 1
        else:
            self.rowcount = 0

    def fetchone(self) -> tuple[object, ...] | None:
        return self._fetchone

    def close(self) -> None:
        pass


class _FakeFxConnection:
    def __init__(self, *, fail_on_execute: bool = False) -> None:
        self.rows: dict[tuple[object, object, object], dict[str, object]] = {}
        self.pending: dict[tuple[object, object, object], dict[str, object]] = {}
        self.fail_on_execute = fail_on_execute
        self.commits = 0
        self.rollbacks = 0

    def cursor(self) -> _FakeFxCursor:
        return _FakeFxCursor(self)

    def commit(self) -> None:
        self.rows.update(self.pending)
        self.pending = {}
        self.commits += 1

    def rollback(self) -> None:
        self.pending = {}
        self.rollbacks += 1


class FxLoaderUnitTests(unittest.TestCase):
    def test_month_fetch_window_includes_lookback_buffer(self) -> None:
        start, end = month_fetch_window("2010-02", lookback_days=7)
        self.assertEqual(start, date(2010, 1, 25))
        self.assertEqual(end, date(2010, 2, 28))

    def test_fetch_and_land_fx_month_stores_json_metadata_and_enforces_immutability(self) -> None:
        s3 = FakeS3Client()
        calls: list[str] = []

        def fake_http_get(url: str, *, timeout_seconds: float = 30.0) -> tuple[int, bytes]:
            calls.append(url)
            return 200, SAMPLE_FRANKFURTER_JSON

        first = fetch_and_land_fx_month(
            batch_month="2010-02",
            bucket="retailpulse-raw",
            s3_client=s3,
            http_get=fake_http_get,
        )
        self.assertEqual(first.status, "UPLOADED")
        self.assertEqual(first.rate_count, 2)
        self.assertIn("2010-01-25..2010-02-28?base=GBP&symbols=USD", calls[0])
        meta = json.loads(
            s3.objects[("retailpulse-raw", "fx/month=2010-02/metadata.json")].decode("utf-8")
        )
        self.assertEqual(meta["http_status"], 200)
        self.assertEqual(meta["payload_sha256"], first.payload_sha256)

        second = fetch_and_land_fx_month(
            batch_month="2010-02",
            bucket="retailpulse-raw",
            s3_client=s3,
            http_get=fake_http_get,
        )
        self.assertEqual(second.status, "SKIPPED_UNCHANGED")
        self.assertEqual(len(s3.put_calls), 2)

        changed_payload = json.dumps(
            {"amount": 1.0, "base": "GBP", "rates": {"2010-02-05": {"USD": 1.9999}}}
        ).encode("utf-8")
        with self.assertRaises(ImmutableLandingConflictError):
            fetch_and_land_fx_month(
                batch_month="2010-02",
                bucket="retailpulse-raw",
                s3_client=s3,
                http_get=lambda url, *, timeout_seconds=30.0: (200, changed_payload),
            )

    def test_load_fx_month_from_minio_is_idempotent_and_rolls_back_on_error(self) -> None:
        s3 = FakeS3Client()
        fetch_and_land_fx_month(
            batch_month="2010-02",
            bucket="retailpulse-raw",
            s3_client=s3,
            http_get=lambda url, *, timeout_seconds=30.0: (200, SAMPLE_FRANKFURTER_JSON),
        )
        conn = _FakeFxConnection()

        first = load_fx_month_from_minio(
            batch_month="2010-02",
            bucket="retailpulse-raw",
            s3_client=s3,
            connection_factory=lambda: conn,
        )
        self.assertEqual(first.parsed_rate_count, 2)
        self.assertEqual(first.affected_row_count, 2)
        self.assertEqual(conn.rows[("GBP", "USD", date(2010, 2, 5))]["rate"], Decimal("1.5625"))

        second = load_fx_month_from_minio(
            batch_month="2010-02",
            bucket="retailpulse-raw",
            s3_client=s3,
            connection_factory=lambda: conn,
        )
        self.assertEqual(second.affected_row_count, 0)

        # Overlapping lookback month with identical rate preserves first observation's provenance.
        march_payload = json.dumps(
            {
                "amount": 1.0,
                "base": "GBP",
                "rates": {
                    "2010-02-08": {"USD": 1.5550},
                    "2010-03-01": {"USD": 1.5200},
                },
            }
        ).encode("utf-8")
        fetch_and_land_fx_month(
            batch_month="2010-03",
            bucket="retailpulse-raw",
            s3_client=s3,
            http_get=lambda url, *, timeout_seconds=30.0: (200, march_payload),
        )
        march_load = load_fx_month_from_minio(
            batch_month="2010-03",
            bucket="retailpulse-raw",
            s3_client=s3,
            connection_factory=lambda: conn,
        )
        self.assertEqual(march_load.affected_row_count, 1)
        self.assertEqual(
            conn.rows[("GBP", "USD", date(2010, 2, 8))]["raw_sha256"],
            first.raw_sha256,
        )
        self.assertEqual(
            conn.rows[("GBP", "USD", date(2010, 3, 1))]["raw_sha256"],
            march_load.raw_sha256,
        )

        # Conflicting rate revision on an already-loaded date fails loudly and rolls back.
        revision_payload = json.dumps(
            {"amount": 1.0, "base": "GBP", "rates": {"2010-02-08": {"USD": 1.6000}}}
        ).encode("utf-8")
        fetch_and_land_fx_month(
            batch_month="2010-04",
            bucket="retailpulse-raw",
            s3_client=s3,
            http_get=lambda url, *, timeout_seconds=30.0: (200, revision_payload),
        )
        with self.assertRaises(ImmutableLandingConflictError):
            load_fx_month_from_minio(
                batch_month="2010-04",
                bucket="retailpulse-raw",
                s3_client=s3,
                connection_factory=lambda: conn,
            )
        self.assertEqual(conn.rows[("GBP", "USD", date(2010, 2, 8))]["rate"], Decimal("1.5550"))

        failing_conn = _FakeFxConnection(fail_on_execute=True)
        with self.assertRaises(RuntimeError):
            load_fx_month_from_minio(
                batch_month="2010-02",
                bucket="retailpulse-raw",
                s3_client=s3,
                connection_factory=lambda: failing_conn,
            )
        self.assertEqual(failing_conn.rollbacks, 1)
        self.assertEqual(failing_conn.rows, {})
