# Benchmark: dbt Staging `append` vs `delete+insert` (1,067,371 rows)

## Environment and Dataset

- **Date**: 2026-12-07
- **OS**: `Windows-11-10.0.26300-SP0` (64-bit)
- **PostgreSQL**: `PostgreSQL 18.4 on x86_64-windows, compiled by msvc-19.44.35227, 64-bit`
- **Python / dbt**: `Python 3.13.13`, `dbt=1.13.0-b1`, `postgres=1.11.0`, `psycopg=3.3.6`
- **Target snapshot**: `source_file_id = 1` (`online_retail_II.xlsx`, **1,067,371** raw rows) incrementally loaded into a staging table pre-seeded with two small snapshots (**333** rows), yielding **1,067,704** total rows with two indexes (`UNIQUE (source_file_id, sheet_name, source_row_number)` and `(source_file_id, transaction_class)`).
- **Isolated schemas**: `analytics_bench_append` and `analytics_bench_delins` (dropped after measurement; `analytics_staging.online_retail_transaction` was left untouched).

## Reproduction Command

```powershell
.venv\Scripts\python.exe scripts/benchmark_dbt_staging.py --source-file-id 1 --runs 3 --output .test-tmp/benchmark_staging.json
```

## 3-Run Results (`append` vs `delete+insert`, new snapshot on 333-row seed target)

| Strategy | Run | Wall-clock (s) | `pg_stat_wal.wal_bytes` delta | `pg_wal_lsn_diff` (bytes) | Total rows after load |
|---|---|---:|---:|---:|---:|
| `append` | 1 | 71.856 | 636,018,325 | 641,039,208 | 1,067,704 |
| `append` | 2 | 69.485 | 636,140,333 | 641,403,440 | 1,067,704 |
| `append` | 3 | 73.050 | 636,154,340 | 642,009,800 | 1,067,704 |
| **`append` (Median)** | — | **71.856** | **636,140,333** | **641,403,440** | **1,067,704** |
| `delete+insert` | 1 | 74.141 | 636,144,156 | 809,897,128 | 1,067,704 |
| `delete+insert` | 2 | 70.208 | 850,716,876 | 641,326,888 | 1,067,704 |
| `delete+insert` | 3 | 73.527 | 636,177,718 | 641,442,112 | 1,067,704 |
| **`delete+insert` (Median)** | — | **73.527** | **636,177,718** | **641,442,112** | **1,067,704** |

- **Output reconciliation (symmetric `EXCEPT`)**: **`0` mismatched rows** between `analytics_bench_append.online_retail_transaction` and `analytics_bench_delins.online_retail_transaction` across all **1,067,704** rows.
- **Measurement scope limit**: Because the baseline target held only **333** rows before loading the 1,067,371-row snapshot, this 3-run test did **not** measure `delete+insert` scan/delete cost against a large (~1M+ row) target table. The **1.671s** median difference (`71.856s` vs `73.527s`) lies within run-to-run variance and does not by itself prove `append` is faster on a small target. Quantifying throughput/WAL differences on a large target requires pre-populating the target with ~1M rows from another source before incrementally loading a new ~1M-row snapshot.

## `EXPLAIN (ANALYZE, BUFFERS, WAL)`

### 1. Source selection and anti-join for `append`

```text
Nested Loop Anti Join  (cost=0.57..9.79 rows=1 width=292) (actual time=3.228..3.230 rows=0.00 loops=1)
  Buffers: shared hit=9 read=8
  ->  Nested Loop  (cost=0.14..9.31 rows=1 width=292) (actual time=1.515..1.577 rows=3.00 loops=1)
        Buffers: shared hit=4 read=3
        ->  Seq Scan on ingestion_batch  (cost=0.00..1.14 rows=1 width=32) (actual time=0.373..0.391 rows=3.00 loops=1)
              Filter: (status = 'SUCCEEDED'::text)
              Rows Removed by Filter: 9
              Buffers: shared read=1
        ->  Index Scan using source_file_pkey on source_file  (cost=0.14..8.16 rows=1 width=284) (actual time=0.386..0.386 rows=1.00 loops=3)
              Index Cond: (source_file_id = ingestion_batch.source_file_id)
              Filter: (expected_row_count = ingestion_batch.committed_row_count)
              Index Searches: 3
              Buffers: shared hit=4 read=2
  ->  Index Only Scan using ix_analytics_bench_append_class on online_retail_transaction existing  (cost=0.43..6244.33 rows=355822 width=8) (actual time=0.546..0.546 rows=1.00 loops=3)
        Index Cond: (source_file_id = source_file.source_file_id)
        Heap Fetches: 0
        Index Searches: 3
        Buffers: shared hit=5 read=5
Planning Time: 11.363 ms
Execution Time: 3.332 ms
```

### 2. `DELETE ... USING temp` (`delete+insert`) — forced duplicate-key scenario, not the current execution path

The plan below was captured under a **forced duplicate-key scenario** (counterfactual test where all 1,067,371 keys already exist in the target table). This does **not** occur on the current model execution path because `not exists` on `source_file_id` filters out already-loaded snapshots (`0` rows) before dbt creates a temporary relation.

```text
Delete on online_retail_transaction target  (cost=85451.65..137089.90 rows=0 width=0) (actual time=49236.326..49236.332 rows=0.00 loops=1)
  Buffers: shared hit=521257 read=626940 dirtied=595977 written=555566, local read=7872, temp read=14683 written=14683
  WAL: records=1067371 bytes=57638034
  ->  Hash Join  (cost=85451.65..137089.90 rows=1 width=12) (actual time=1576.716..6358.120 rows=1067371.00 loops=1)
        Hash Cond: ((tmp.source_file_id = target.source_file_id) AND (tmp.sheet_name = target.sheet_name) AND (tmp.source_row_number = target.source_row_number))
        Buffers: shared hit=15992 read=33261, local read=7872, temp read=14683 written=14683
        ->  Seq Scan on tmp_bench_delins_keys tmp  (cost=0.00..18545.71 rows=1067371 width=37) (actual time=0.324..523.461 rows=1067371.00 loops=1)
              Buffers: local read=7872
        ->  Hash  (cost=59503.78..59503.78 rows=1025078 width=37) (actual time=1563.421..1563.424 rows=1067704.00 loops=1)
              Buckets: 131072  Batches: 16  Memory Usage: 5700kB
              Buffers: shared hit=15992 read=33261, temp written=7327
              ->  Seq Scan on online_retail_transaction target  (cost=0.00..59503.78 rows=1025078 width=37) (actual time=0.494..609.255 rows=1067704.00 loops=1)
                    Buffers: shared hit=15992 read=33261
Planning Time: 1.203 ms
Execution Time: 49242.422 ms
```

## Conclusion

- Both `append` and `delete+insert` produce identical logical output (**`0` mismatched rows** across **1,067,704** rows).
- For `stg_online_retail_transaction`, keep `incremental_strategy='append'` as the architectural default because source snapshots are immutable, `not exists` on `source_file_id` skips already-loaded snapshots via `Index Only Scan` in **3.332 ms**, and the database-level unique index enforces row lineage grain without requiring a `DELETE ... USING temp` pass.
- Reserve `delete+insert` for small aggregate marts (`mart_revenue_daily`, hundreds/thousands of daily rows per snapshot).
