# Benchmark: Raw Ingestion `executemany` vs PostgreSQL `COPY FROM STDIN` (1,067,371 rows)

## Environment and Dataset

- **Date**: 2026-12-07
- **OS**: `Windows-11-10.0.26300-SP0` (64-bit)
- **PostgreSQL**: `PostgreSQL 18.4 on x86_64-windows, compiled by msvc-19.44.35227, 64-bit`
- **Python / Libraries**: `Python 3.13.13`, `psycopg=3.3.6`, `openpyxl=3.1.5`
- **Target database**: Disposable integration database (`retailpulse_test` via `RETAILPULSE_INTEGRATION_DSN`), reset cleanly before each run with migrations `001`–`026`. The database is left in the final run state (`copy#3`) after the script exits (no post-benchmark cleanup).
- **Source workbook**: `data/raw/online_retail_ii/online_retail_II.xlsx` (`45,622,278` bytes, SHA-256 `bcbe73b35f5b7babf197fb0cb983a11f5d9ff929078d4aa53d171b1f2df2e980`, **1,067,371** data rows).

## Reproduction Command

```powershell
.venv\Scripts\python.exe scripts/benchmark_ingestion_copy.py --dsn-env RETAILPULSE_INTEGRATION_DSN --runs 3 --output .test-tmp/benchmark_ingestion.json
```

Execution order alternates across 3 runs per strategy (`executemany#1`, `copy#1`, `executemany#2`, `copy#2`, `executemany#3`, `copy#3`) to reduce OS/database cache order bias.

## 3-Run Alternating Results (`executemany` 1,000-row batches vs `COPY FROM STDIN`)

| Strategy | Run | `openpyxl_iter_s` | `db_write_s` | `db_copy_exit_s` | `reconcile_commit_s` | `other_overhead_s` | `total_e2e_s` | `wal_bytes` (`pg_wal_lsn_diff`) | Reconciled |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `executemany` | 1 | 37.808s | 27.317s | 0.000s | 1.093s | 0.621s | 66.991s | 395,936,384 | `1,067,371 = 1,067,371` |
| `executemany` | 2 | 107.437s | 96.746s | 0.000s | 1.121s | 1.980s | 207.835s | 396,831,688 | `1,067,371 = 1,067,371` |
| `executemany` | 3 | 90.480s | 82.671s | 0.000s | 1.132s | 1.668s | 176.158s | 396,260,008 | `1,067,371 = 1,067,371` |
| `copy` | 1 | 38.088s | 49.339s | 46.251s | 0.607s | 0.249s | 88.431s | 344,335,232 | `1,067,371 = 1,067,371` |
| `copy` | 2 | 111.083s | 60.313s | 49.674s | 0.689s | 0.704s | 173.172s | 344,296,760 | `1,067,371 = 1,067,371` |
| `copy` | 3 | 95.068s | 61.020s | 51.923s | 0.704s | 0.607s | 161.309s | 344,516,968 | `1,067,371 = 1,067,371` |

### Summary (Median and Min–Max Range)

| Metric | `executemany` Median (Min – Max) | `COPY FROM STDIN` Median (Min – Max) | Median Delta |
|---|---|---|---|
| `total_e2e_s` | **176.158s** (66.991s – 207.835s) | **161.309s** (88.431s – 173.172s) | -14.849s (-8.4%) |
| `db_write_s` | **82.671s** (27.317s – 96.746s) | **60.313s** (49.339s – 61.020s) | -22.358s (-27.0%) |
| `openpyxl_iter_s` | **90.480s** (37.808s – 107.437s) | **95.068s** (38.088s – 111.083s) | +4.588s (+5.1%) |
| `wal_bytes` (`pg_wal_lsn_diff`) | **396,260,008** (395,936,384 – 396,831,688) | **344,335,232** (344,296,760 – 344,516,968) | **-51,924,776 (-13.1%)** |

### Scope and Measurement Notes

- **Scope boundary**: `scripts/benchmark_ingestion_copy.py` reproduces the raw-write, `ops.source_file` / `ops.ingestion_batch` manifest updates, and `count(*)` reconciliation flow. It does **not** invoke `ingest_workbook` or `pg_advisory_xact_lock`; production `src/retailpulse/ingestion/raw_loader.py` retains `pg_advisory_xact_lock` and `SKIPPED_ALREADY_LOADED` idempotency.
- **Phase accounting**: For `copy`, `db_write_s` explicitly includes `db_copy_exit_s` (`46.251s` – `51.923s`, the time spent exiting `with cur.copy(...)` as PostgreSQL finalizes the `COPY` stream and indexes). Remaining loop/tuple-construction overhead is isolated in `other_overhead_s` (`0.249s` – `1.980s`).
- **Variance and cache order**: On this Windows workstation, `openpyxl_iter_s` and `executemany` `db_write_s` exhibited substantial run-to-run variance across the 3 runs (`66.991s`–`207.835s` for `executemany` vs `88.431s`–`173.172s` for `copy`), so wall-clock ranges overlap even though median `db_write_s` (`-27.0%`) and `total_e2e_s` (`-8.4%`) were lower for `copy`. Additionally, because each pair ran `executemany` before `copy`, a residual warm-cache bias remains (future re-benchmarks should reverse the order in alternating pairs). In contrast, WAL reduction (`-13.1%`, ~`51.9 MB` less WAL) was observed consistently across these three runs.

## Conclusion

- `COPY FROM STDIN` (`psycopg` `copy.write_row`) consistently reduced WAL generation by **13.1%** (`396.3 MB` → `344.3 MB` median) and reduced median `db_write_s` by **27.0%** (`82.671s` → `60.313s`) with **100%** row reconciliation (`1,067,371 = 1,067,371`) across all 6 runs.
- Because `openpyxl_iter_s` (median `90.5s`–`95.1s`) accounts for more than half of end-to-end runtime and shows high host variance, switching to `COPY` alone yields a modest median E2E improvement (`-8.4%`); meaningful further E2E speedup requires replacing `openpyxl` (e.g., `python-calamine`) or pre-converting to CSV/Parquet.
