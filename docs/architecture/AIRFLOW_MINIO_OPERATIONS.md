# Local Airflow + MinIO + Cosmos Operations

> **Scope**: Local Docker orchestration for historical monthly backfill and reproducibility learning. This is **not** a hosted or production scheduler.

---

## 1. Startup

Start the local stack (Airflow metadata Postgres, analytical `retailpulse-postgres`, MinIO, Airflow webserver, and `LocalExecutor` scheduler):

```powershell
docker compose -f docker-compose.airflow.yml up -d --build
```

- `airflow-init` automatically runs Airflow DB migrations, creates the local admin user (`airflow` / `airflow`), ensures MinIO bucket `retailpulse-raw` exists, and applies PostgreSQL migrations `001`–`029` to `retailpulse-postgres`.
- Airflow UI: `http://127.0.0.1:8080` (`airflow` / `airflow`)
- MinIO Console: `http://127.0.0.1:19001` (`minioadmin` / `minioadmin`)
- Analytical PostgreSQL: `postgresql://retailpulse:retailpulse@127.0.0.1:5433/retailpulse`

Verify DAG import health:

```powershell
docker compose -f docker-compose.airflow.yml exec -T airflow-scheduler airflow dags list-import-errors
```

---

## 2. Seed Monthly Retail Batches to MinIO

Split the local Online Retail II workbook into immutable monthly CSV partitions (`retail/month=YYYY-MM/transactions.csv` + `manifest.json`):

```powershell
$env:PYTHONPATH = 'src'
.\.venv\Scripts\python.exe scripts/seed_minio_monthly_batches.py --endpoint http://127.0.0.1:19000
```

- Re-running on an unchanged workbook skips unchanged months (`SKIPPED_UNCHANGED`).
- Overwriting an existing key with a different `csv_sha256` is rejected (`ImmutableLandingConflictError`).

---

## 3. Run Historical Backfill

`retailpulse_monthly` sets `catchup=False` with `start_date=2009-12-01` (covering all 25 months `2009-12` → `2011-12`). Trigger historical months explicitly via `backfill`:

```powershell
docker compose -f docker-compose.airflow.yml exec -T airflow-scheduler `
  airflow dags backfill -s 2010-01-01 -e 2010-03-01 --reset-dagruns -y retailpulse_monthly
```

Each monthly run executes:
1. `ingest_retail_month` (MinIO CSV stream → `raw.online_retail_line` via `COPY`) and `ingest_fx_month` (Frankfurter API → MinIO JSON/metadata → `raw.fx_rate_daily`) in parallel with independent `retries=2` configured on each task (retry isolation is verified at task-flow unit level in `tests/test_independent_retry.py`; Airflow E2E task-instance retry is not separately fault-injected).
2. `dbt_transform` (Cosmos `DbtTaskGroup` running all 5 dbt models and schema/singular tests).
3. `publish_month_gate` (verifies retail, FX, and dbt gates before recording `PUBLISHED`).

---

## 4. Read Publication State

Query `retailpulse-postgres` (`127.0.0.1:5433/retailpulse`):

```sql
select
    batch_month,
    status,
    retail_row_count,
    fx_rate_count,
    dbt_mart_row_count,
    published_at
from ops.monthly_batch_publication
order by batch_month;
```

Analytical USD metrics are served in `analytics_bi.sales_daily` (and gated `bi.sales_daily` via `ops.dbt_snapshot_publication`).

---

## 5. Reset Local Docker State

Stop containers and remove all local Docker volumes (Airflow metadata, MinIO objects, and `retailpulse-postgres` data):

```powershell
docker compose -f docker-compose.airflow.yml down -v
```

*(Note: After `down -v`, re-run `up -d` and re-seed MinIO before running backfill again.)*

---

## 6. Local Backfill Evidence (2010-01 to 2010-03)

- **Grid view**: [`docs/assets/airflow/airflow_grid_3month_backfill.png`](../assets/airflow/airflow_grid_3month_backfill.png)
- **Graph view**: [`docs/assets/airflow/airflow_graph_cosmos.png`](../assets/airflow/airflow_graph_cosmos.png)

