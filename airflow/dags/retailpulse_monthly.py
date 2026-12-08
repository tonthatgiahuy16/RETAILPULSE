"""Monthly RetailPulse orchestration DAG (Slice 4: MinIO + FX + Cosmos + Gate).

Contract notes (see docs/data/MONTHLY_BATCH_AND_FX_CONTRACT.md):
- Online Retail II is a static historical dataset (2009-2011), so catchup=False
  and historical months are executed intentionally via backfill/manual runs.
- Each monthly run ingests retail CSV (from MinIO) and FX rates (Frankfurter ->
  MinIO -> Postgres) in parallel, runs the Cosmos dbt task graph + tests, and
  records ops.monthly_batch_publication only after all gates pass.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from typing import Any
from urllib.parse import quote_plus

from airflow import DAG
from airflow.hooks.base import BaseHook
from airflow.operators.python import PythonOperator
from cosmos import DbtTaskGroup, ExecutionConfig, ExecutionMode, ProfileConfig, ProjectConfig, RenderConfig
from cosmos.constants import TestBehavior
from cosmos.profiles import PostgresUserPasswordProfileMapping


DEFAULT_ARGS = {
    "owner": "retailpulse",
    "depends_on_past": False,
    "retries": 2,
    "retry_delay": timedelta(seconds=15),
}


def _build_s3_client():
    import boto3

    return boto3.client(
        "s3",
        endpoint_url=os.environ.get("MINIO_ENDPOINT", "http://minio:9000"),
        aws_access_key_id=os.environ.get("MINIO_ACCESS_KEY", "minioadmin"),
        aws_secret_access_key=os.environ.get("MINIO_SECRET_KEY", "minioadmin"),
    )


def _get_retailpulse_dsn(conn_id: str = "retailpulse_postgres") -> str:
    """Resolve PostgreSQL DSN from an Airflow Connection instead of raw env DSN."""

    conn = BaseHook.get_connection(conn_id)
    user = quote_plus(conn.login or "")
    password = quote_plus(conn.password or "")
    auth = f"{user}:{password}@" if password else (f"{user}@" if user else "")
    host = conn.host or "localhost"
    port = f":{conn.port}" if conn.port else ""
    database = (conn.schema or "").lstrip("/")
    return f"postgresql://{auth}{host}{port}/{database}"


def _ingest_retail_month_callable(**context: Any) -> dict[str, Any]:
    from retailpulse.ingestion.minio_monthly import ingest_minio_retail_month
    from retailpulse.ingestion.raw_loader import connect_psycopg

    batch_month = context["logical_date"].strftime("%Y-%m")
    dsn = _get_retailpulse_dsn()
    bucket = os.environ.get("MINIO_BUCKET", "retailpulse-raw")
    result = ingest_minio_retail_month(
        batch_month=batch_month,
        bucket=bucket,
        s3_client=_build_s3_client(),
        connection_factory=lambda: connect_psycopg(dsn),
    )
    return {
        "batch_month": batch_month,
        "source_file_id": result.source_file_id,
        "status": result.status,
        "committed_raw_row_count": result.committed_raw_row_count,
    }


def _ingest_fx_month_callable(**context: Any) -> dict[str, Any]:
    from retailpulse.ingestion.fx_loader import fetch_and_land_fx_month, load_fx_month_from_minio
    from retailpulse.ingestion.raw_loader import connect_psycopg

    batch_month = context["logical_date"].strftime("%Y-%m")
    dsn = _get_retailpulse_dsn()
    bucket = os.environ.get("MINIO_BUCKET", "retailpulse-raw")
    s3 = _build_s3_client()

    fetch_and_land_fx_month(
        batch_month=batch_month,
        bucket=bucket,
        s3_client=s3,
    )
    load_result = load_fx_month_from_minio(
        batch_month=batch_month,
        bucket=bucket,
        s3_client=s3,
        connection_factory=lambda: connect_psycopg(dsn),
    )
    return {
        "batch_month": batch_month,
        "raw_sha256": load_result.raw_sha256,
        "parsed_rate_count": load_result.parsed_rate_count,
        "affected_row_count": load_result.affected_row_count,
    }


def _publish_month_gate_callable(**context: Any) -> dict[str, Any]:
    from retailpulse.ingestion.raw_loader import connect_psycopg
    from retailpulse.orchestration.monthly_publication import publish_monthly_batch

    ti = context["ti"]
    retail_meta = ti.xcom_pull(task_ids="ingest_retail_month")
    fx_meta = ti.xcom_pull(task_ids="ingest_fx_month")
    dsn = _get_retailpulse_dsn()

    pub = publish_monthly_batch(
        batch_month=retail_meta["batch_month"],
        retail_source_file_id=int(retail_meta["source_file_id"]),
        fx_raw_sha256=str(fx_meta["raw_sha256"]),
        dag_run_id=str(context["run_id"]),
        connection_factory=lambda: connect_psycopg(dsn),
    )
    return {
        "batch_month": pub.batch_month,
        "status": pub.status,
        "retail_row_count": pub.retail_row_count,
        "fx_rate_count": pub.fx_rate_count,
        "dbt_mart_row_count": pub.dbt_mart_row_count,
    }


dbt_profile_config = ProfileConfig(
    profile_name="retailpulse",
    target_name="dev",
    profile_mapping=PostgresUserPasswordProfileMapping(
        conn_id="retailpulse_postgres",
        profile_args={"schema": "analytics"},
    ),
)

with DAG(
    dag_id="retailpulse_monthly",
    description="Monthly retail + FX ingestion, Cosmos dbt graph, and publication gate",
    default_args=DEFAULT_ARGS,
    start_date=datetime(2009, 12, 1, tzinfo=timezone.utc),
    schedule="@monthly",
    catchup=False,
    max_active_runs=1,
    tags=["retailpulse", "monthly", "cosmos"],
) as dag:
    ingest_retail_month = PythonOperator(
        task_id="ingest_retail_month",
        python_callable=_ingest_retail_month_callable,
    )

    ingest_fx_month = PythonOperator(
        task_id="ingest_fx_month",
        python_callable=_ingest_fx_month_callable,
    )

    dbt_transform = DbtTaskGroup(
        group_id="dbt_transform",
        project_config=ProjectConfig(
            dbt_project_path=os.environ.get("RETAILPULSE_DBT_DIR", "/opt/airflow/dbt"),
        ),
        profile_config=dbt_profile_config,
        execution_config=ExecutionConfig(
            execution_mode=ExecutionMode.LOCAL,
            dbt_executable_path="/opt/airflow/dbt_venv/bin/dbt",
        ),
        render_config=RenderConfig(
            test_behavior=TestBehavior.AFTER_ALL,
        ),
    )

    publish_month_gate = PythonOperator(
        task_id="publish_month_gate",
        python_callable=_publish_month_gate_callable,
    )

    [ingest_retail_month, ingest_fx_month] >> dbt_transform >> publish_month_gate
