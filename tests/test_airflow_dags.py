"""DAG import and Slice 1 infrastructure contract tests."""

from __future__ import annotations

import ast
import importlib.util
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DAGS_DIR = PROJECT_ROOT / "airflow" / "dags"
MONTHLY_DAG_PATH = DAGS_DIR / "retailpulse_monthly.py"
try:
    HAS_AIRFLOW = importlib.util.find_spec("airflow.models") is not None
except ModuleNotFoundError:
    HAS_AIRFLOW = False


class AirflowDagStructureTests(unittest.TestCase):
    def test_airflow_infra_files_exist(self) -> None:
        self.assertTrue((PROJECT_ROOT / "Dockerfile.airflow").is_file())
        self.assertTrue((PROJECT_ROOT / "docker-compose.airflow.yml").is_file())
        self.assertTrue(MONTHLY_DAG_PATH.is_file())

    def test_monthly_dag_parses_as_valid_python(self) -> None:
        source = MONTHLY_DAG_PATH.read_text(encoding="utf-8")
        ast.parse(source, filename=str(MONTHLY_DAG_PATH))
        self.assertIn("catchup=False", source)
        self.assertIn('schedule="@monthly"', source)
        self.assertIn("BaseHook.get_connection", source)
        self.assertNotIn("RETAILPULSE_DATABASE_URL", source)

    @unittest.skipUnless(HAS_AIRFLOW, "apache-airflow is not installed in this Python env")
    def test_dagbag_imports_without_errors(self) -> None:
        from airflow.models import DagBag

        dag_bag = DagBag(dag_folder=str(DAGS_DIR), include_examples=False)
        self.assertEqual(dag_bag.import_errors, {})
        self.assertIn("retailpulse_monthly", dag_bag.dags)

        dag = dag_bag.get_dag("retailpulse_monthly")
        self.assertIsNotNone(dag)
        self.assertFalse(dag.catchup)
        self.assertEqual(dag.schedule_interval, "@monthly")
        self.assertTrue(
            {"ingest_retail_month", "ingest_fx_month", "publish_month_gate"}.issubset(
                set(dag.task_ids)
            )
        )
        self.assertTrue(
            any(task_id.startswith("dbt_transform.") for task_id in dag.task_ids)
        )
