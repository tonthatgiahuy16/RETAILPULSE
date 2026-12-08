# Monthly Batch, MinIO Landing, and FX Data Contract (Slice 0)

## Purpose

Define the schema, keys, lineage, idempotency, and publication semantics for running RetailPulse as monthly Airflow + MinIO + dbt batches without breaking the existing immutable snapshot contracts in [`LINEAGE_AND_BATCHING.md`](LINEAGE_AND_BATCHING.md) and [`dbt/README.md`](../../dbt/README.md).

---

## 1. Object Storage Layout (MinIO)

- **Bucket**: `retailpulse-raw`
- **Retail monthly partition**:
  - `retail/month=YYYY-MM/transactions.csv`
  - `retail/month=YYYY-MM/manifest.json` (records `batch_month`, `source_workbook_sha256`, `csv_sha256`, `row_count`, `generated_at`)
- **FX monthly partition**:
  - `fx/month=YYYY-MM/rates.json` (raw Frankfurter API payload)
  - `fx/month=YYYY-MM/metadata.json` (records `request_url`, `http_status`, `fetched_at`, `payload_sha256`, `lookback_start_date`, `month_end_date`)

---

## 2. Raw Grain, Keys, and Duplicate Strategy

| Layer / Table | Grain | Primary / Natural Key | Duplicate & Idempotency Policy |
|---|---|---|---|
| `ops.source_file` | One distinct payload (`sha256`) | `source_file_id` (`sha256` unique) | Each monthly CSV has its own `sha256`. Same-hash re-ingestion is skipped (`SKIPPED_ALREADY_LOADED`). |
| `raw.online_retail_line` | One physical CSV/sheet row | `(source_file_id, sheet_name, source_row_number)` | Never deduplicates business rows (`InvoiceNo` is not a key). Monthly CSV uses `sheet_name = 'month=YYYY-MM'` (or preserved source sheet) and 1-based `source_row_number`. |
| `raw.fx_rate_daily` | One daily FX rate pair | `(base_currency, quote_currency, rate_date)` | Idempotent insert (`ON CONFLICT DO NOTHING` when rate matches, preserving first-observation provenance across 7-day lookback overlaps). Conflicting rate revisions for an already-loaded `rate_date` raise `ImmutableLandingConflictError` because `mart_revenue_daily` is incremental by `source_file_id` and does not auto-recompute USD metrics without `dbt build --full-refresh`. |

### FX Weekend / Holiday Alignment Rule

- Retail transactions occur on weekends and holidays when Frankfurter has no published rate.
- Downstream staging/mart joins each transaction's `event_date` to the **latest** `rate_date <= event_date` (as-of join, strictly 1 rate per transaction).
- To prevent `NULL` rates on the 1st–3rd of a month (e.g., when the 1st falls on a weekend), monthly FX fetches include a lookback buffer starting from the last 7 days of `month - 1`.

---

## 3. Snapshot Hash & Double-Counting Prevention

- Splitting the historical workbook into `retail/month=YYYY-MM/transactions.csv` creates one `ops.source_file` row per month (`sha256` per monthly CSV).
- **Rule**: A single PostgreSQL analytical database must not mix full-workbook snapshots and monthly-partitioned snapshots in `bi.sales_daily` at the same time.
- Re-running `scripts/seed_minio_monthly_batches.py` for an unchanged workbook must preserve identical `csv_sha256` values (deterministic serialization while preserving source row order and formatting) so re-seeding does not trigger duplicate `ops.source_file` registrations.
- Landing objects at `retail/month=YYYY-MM/transactions.csv` are immutable once written: `seed_minio_monthly_batches.py` (even with `--force`) must refuse to overwrite an existing key whose `csv_sha256` differs.

---

## 4. Publication Semantics & Upfront Design Decisions

### Decision 1: Static Historical Dataset & Backfill Policy

- Online Retail II is a static historical dataset (2009–2011).
- The Airflow DAG sets `schedule="@monthly"`, a fixed historical `start_date` (`datetime(2009, 12, 1, tzinfo=timezone.utc)`, matching the first month `2009-12` of the 25-month dataset `2009-12` → `2011-12`), and **`catchup=False`**.
- Historical months are executed intentionally via Airflow `backfill` or manual triggers with explicit `logical_date`, preventing the scheduler from creating ~200 unnecessary runs up to the present year.

### Decision 2: Partition Trigger vs. dbt Scope

- Triggering the DAG for a `logical_date` (`YYYY-MM`) means **ingestion** (Retail CSV + FX JSON) is scoped to that `batch_month`.
- Until dbt models (`stg_online_retail_transaction`, `mart_revenue_daily`) are explicitly refactored and tested to filter/partition by `batch_month`, running dbt in the monthly DAG transforms the **full loaded history** present in PostgreSQL. Documentation and run logs must state this honestly rather than claiming true incremental partition-only dbt execution.
- **Publication gate**: `ops.dbt_snapshot_publication` and `ops.monthly_batch_publication` (migration `028`) only mark a `batch_month` / `source_file_id` as `PUBLISHED` after ingestion reconciliation and dbt tests pass.

---

## 5. Slice Roadmap Summary

| Slice | Scope | Primary Verification |
|---|---|---|
| **0 (this doc)** | Contract & design | Contract aligned with `LINEAGE_AND_BATCHING.md` and `dbt/README.md` |
| **1** | Airflow + MinIO Docker infra | `docker compose -f docker-compose.airflow.yml up`, bucket `retailpulse-raw`, DAG import test passes |
| **2** | Retail monthly landing & streaming `COPY` | Idempotent seed & reload, row count + SHA-256 reconciliation |
| **3** | FX monthly landing/load + dbt USD marts | Raw JSON + metadata in MinIO, idempotent `raw.fx_rate_daily`, as-of join, dbt tests pass |
| **4** | Airflow + Cosmos orchestration & gate | 3–6 month backfill, independent branch retries, gated publication |
