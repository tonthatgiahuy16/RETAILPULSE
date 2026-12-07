# dbt — role and boundary

dbt owns the typed, classified staging relation
`stg_online_retail_transaction`, the event-date revenue mart
`mart_revenue_daily`, the SALE-only intermediate view
`int_eligible_sale_line`, and the thin BI daily projection `bi_sales_daily`.
Staging incrementally appends only raw source snapshots whose original ingestion
batch reconciled as `SUCCEEDED` into `analytics_staging`, without calling the
parsing functions from migration `002`. `mart_revenue_daily` incrementally
aggregates `SALE` and `CANCELLATION` rows from `stg_online_retail_transaction`
into `analytics_marts.revenue_daily` using `delete+insert` on
`(source_file_id, event_date)` so new snapshots aggregate without rebuilding
prior snapshots. `bi_sales_daily` exposes a thin view over
`mart_revenue_daily` in `analytics_bi.sales_daily` with
`missing_customer_id_share` and interpretation guardrails.

Migrations `002`/`022` and `003` remain as temporary reference contracts for
dbt singular reconciliation tests and instant rollback. Migration `026` cuts
`bi.sales_daily` over to `analytics_bi.sales_daily`, gated by
`ops.dbt_snapshot_publication.status = 'PUBLISHED'`. Migrations `004`, `006`,
and `023` still own PostgreSQL reconciliation gates.

What the dbt layer provides:

- discoverable model documentation in `models/models.yml`;
- append-only snapshot selection and database-enforced staging lineage grain;
- a SALE-only intermediate projection for customer and sales-line analysis;
- incremental event-date revenue aggregation preserving gross sales and signed
  cancellations;
- generic schema tests and singular reconciliation tests in `tests/`;
- dbt lineage from `raw` and `ops` sources through staging to `mart_revenue_daily`.

The boundary is enforced by [`tests/test_dbt_adapters.py`](../tests/test_dbt_adapters.py):
staging must stay append-only incremental, use the `raw` and `ops` sources,
avoid migration `002` functions, and declare only the required two indexes.
`mart_revenue_daily` must stay incremental (`delete+insert` on
`['source_file_id', 'event_date']`) reading `stg_online_retail_transaction`
directly so signed cancellations are preserved.

## Add a new adapter

1. Keep immutable ingestion, operational schemas, and raw lineage in
   `migrations/`, then run `python scripts/run_pipeline.py`.
2. Register each input relation in `models/sources.yml`.
3. For a new dbt-owned transformation, add `models/<layer>/<name>.sql`, model
   documentation, and tests in the same slice. For a migration-owned contract,
   use an adapter:

   ```sql
   {{ config(alias='<published_relation>') }}

   select *
   from {{ source('<source_name>', '<published_relation>') }}
   ```

4. Document it in `models/models.yml` and add tests.
5. Run `dbt build --project-dir dbt --profiles-dir <dir>` locally; it needs
   PostgreSQL and the optional `transform` extra.

## Do not

- duplicate a transformation in both dbt and a migration after dbt owns it;
- append a raw snapshot until its ingestion batch is reconciled as `SUCCEEDED`;
- add a second source snapshot to make a dbt test pass;
- put credentials or `profiles.yml` in the repository.

Local evidence: on 2026-12-07, a reported clean-DB run on
`retailpulse_test` applied migrations `001`–`026`, ingested the 168-row
fixture, then completed `dbt build` for the four dbt models and their tests in
8.4 seconds. The governed DAG subsequently reconciled and published the
snapshot, and all 13 PostgreSQL SQL gates passed. The append-versus-
`delete+insert` staging benchmark is documented in
[`docs/benchmarks/DBT_STAGING_APPEND_VS_DELETE_INSERT.md`](../docs/benchmarks/DBT_STAGING_APPEND_VS_DELETE_INSERT.md).
These are date-scoped local results, not a hosted CI claim.
