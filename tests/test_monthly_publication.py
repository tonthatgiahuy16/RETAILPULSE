"""Unit tests for Slice 4 monthly batch publication gate."""

from __future__ import annotations

import unittest

from retailpulse.orchestration.monthly_publication import (
    MonthlyGateError,
    publish_monthly_batch,
)


class _FakePubCursor:
    def __init__(self, conn: "_FakePubConnection") -> None:
        self.conn = conn
        self._fetchone: tuple[object, ...] | None = None

    def execute(self, query: str, params: tuple[object, ...] | None = None) -> None:
        sql = " ".join(query.lower().split())
        params = params or ()

        if sql.startswith("select sf.expected_row_count"):
            sf_id = int(params[0])
            self._fetchone = self.conn.retail_gate.get(sf_id)
        elif sql.startswith("select count(*) from raw.fx_rate_daily"):
            self._fetchone = (self.conn.fx_counts.get(str(params[0]), 0),)
        elif sql.startswith("select count(*) from analytics_staging.online_retail_transaction"):
            self._fetchone = (self.conn.staging_counts.get(int(params[0]), 0),)
        elif sql.startswith("select count(*), count(*) filter"):
            self._fetchone = self.conn.bi_counts.get(int(params[0]), (0, 0))
        elif sql.startswith("select 1 from ops.dbt_snapshot_publication"):
            sf_id = int(params[0])
            self._fetchone = (1,) if sf_id in self.conn.dbt_publications else None
        elif sql.startswith("insert into ops.dbt_snapshot_publication"):
            self.conn.pending_dbt_publications.add(int(params[0]))
        elif sql.startswith("select status, retail_source_file_id, fx_raw_sha256 from ops.monthly_batch_publication"):
            month = str(params[0])
            existing = self.conn.published_months.get(month)
            self._fetchone = (
                ("PUBLISHED", existing[0], existing[1]) if existing is not None else None
            )
        elif sql.startswith("insert into ops.monthly_batch_publication"):
            month = str(params[0])
            if "'published'" in sql:
                self.conn.pending_published_months[month] = (int(params[1]), str(params[2]))
                self.conn.pending_audit.append((month, "PUBLISHED", None))
            else:
                self.conn.pending_audit.append((month, "FAILED", str(params[7])))

    def fetchone(self) -> tuple[object, ...] | None:
        return self._fetchone

    def close(self) -> None:
        pass


class _FakePubConnection:
    def __init__(self) -> None:
        self.retail_gate: dict[int, tuple[int, bool, int]] = {}
        self.fx_counts: dict[str, int] = {}
        self.staging_counts: dict[int, int] = {}
        self.bi_counts: dict[int, tuple[int, int]] = {}
        self.dbt_publications: set[int] = set()
        self.published_months: dict[str, tuple[int, str]] = {}
        self.audit: list[tuple[str, str, str | None]] = []

        self.pending_dbt_publications: set[int] = set()
        self.pending_published_months: dict[str, tuple[int, str]] = {}
        self.pending_audit: list[tuple[str, str, str | None]] = []

    def cursor(self) -> _FakePubCursor:
        return _FakePubCursor(self)

    def commit(self) -> None:
        self.dbt_publications.update(self.pending_dbt_publications)
        self.published_months.update(self.pending_published_months)
        self.audit.extend(self.pending_audit)
        self._clear()

    def rollback(self) -> None:
        self._clear()

    def _clear(self) -> None:
        self.pending_dbt_publications.clear()
        self.pending_published_months.clear()
        self.pending_audit.clear()


class MonthlyPublicationTests(unittest.TestCase):
    def test_publish_monthly_batch_records_published_and_is_idempotent(self) -> None:
        conn = _FakePubConnection()
        conn.retail_gate[1] = (100, True, 100)
        conn.fx_counts["fxhash1"] = 25
        conn.staging_counts[1] = 100
        conn.bi_counts[1] = (20, 0)

        first = publish_monthly_batch(
            batch_month="2010-01",
            retail_source_file_id=1,
            fx_raw_sha256="fxhash1",
            dag_run_id="backfill__2010-01",
            connection_factory=lambda: conn,
        )
        self.assertEqual(first.status, "PUBLISHED")
        self.assertEqual(first.retail_row_count, 100)
        self.assertEqual(first.fx_rate_count, 25)
        self.assertEqual(first.dbt_mart_row_count, 20)
        self.assertIn(1, conn.dbt_publications)
        self.assertEqual(conn.published_months["2010-01"], (1, "fxhash1"))

        # Re-running with identical snapshot is idempotent.
        second = publish_monthly_batch(
            batch_month="2010-01",
            retail_source_file_id=1,
            fx_raw_sha256="fxhash1",
            dag_run_id="manual__2010-01",
            connection_factory=lambda: conn,
        )
        self.assertEqual(second.status, "PUBLISHED")

    def test_failed_gate_records_failed_and_never_publishes(self) -> None:
        conn = _FakePubConnection()
        conn.retail_gate[1] = (100, True, 100)
        conn.fx_counts["fxhash1"] = 0  # Missing FX!

        with self.assertRaises(MonthlyGateError):
            publish_monthly_batch(
                batch_month="2010-01",
                retail_source_file_id=1,
                fx_raw_sha256="fxhash1",
                dag_run_id="backfill__2010-01",
                connection_factory=lambda: conn,
            )

        self.assertNotIn("2010-01", conn.published_months)
        self.assertNotIn(1, conn.dbt_publications)
        self.assertEqual(conn.audit[-1][1], "FAILED")
