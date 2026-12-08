"""Regression and contract tests for the dashboard brief generator (scripts/build_dashboard.py)."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest

from scripts.build_dashboard import (
    DEFAULT_TEMPLATE_PATH,
    build_dashboard,
    format_timezone_offset,
    parse_artifact_datetime,
    validate_and_extract_budget_data,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
EVAL_FIXTURE_PATH = FIXTURES_DIR / "dashboard_repurchase_model_evaluation.json"
RUN_FIXTURE_PATH = FIXTURES_DIR / "dashboard_pipeline_run.json"


class BuildDashboardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.temp_path = Path(self.temp_dir.name)

    def test_build_succeeds_from_checked_in_public_fixtures(self) -> None:
        output_file = self.temp_path / "index.html"
        summary = build_dashboard(
            eval_path=EVAL_FIXTURE_PATH,
            run_path=RUN_FIXTURE_PATH,
            output_path=output_file,
        )
        self.assertEqual(summary["status"], "success")
        self.assertEqual(summary["run_id"], "ci-dashboard-fixture")
        self.assertEqual(summary["snapshot_id"], 1)
        self.assertTrue(output_file.exists())
        content = output_file.read_text(encoding="utf-8")
        self.assertIn("0.7152", content)
        self.assertIn("ci-dashboard-fixture", content)
        self.assertIn("assets/powerbi/01_overview.jpg", content)
        self.assertIn("are separate executions", content)
        self.assertIn('class="table-scroll"', content)
        self.assertIn('class="callout multi-holdout-callout"', content)
        self.assertIn("object-fit: contain", content)
        self.assertIn("1.07M rows", content)
        self.assertIn("29 migrations", content)
        self.assertIn("Engineering Benchmarks", content)
        self.assertIn("assets/airflow/airflow_graph_cosmos.png", content)
        self.assertIn("Power BI preview", content)
        self.assertIn("CC BY 4.0", content)
        self.assertIn('rel="icon"', content)
        self.assertTrue((self.temp_path / "assets" / "powerbi" / "01_overview.jpg").exists())
        self.assertTrue((self.temp_path / "assets" / "airflow" / "airflow_graph_cosmos.png").exists())
        self.assertTrue((self.temp_path / "assets" / "airflow" / "airflow_grid_3month_backfill.png").exists())
        self.assertNotIn("{{", content)

    def test_rejects_small_fixture_when_targeting_default_dist_output(self) -> None:
        from unittest.mock import patch
        import scripts.build_dashboard as bd

        fake_dist = self.temp_path / "dist" / "index.html"
        with patch.object(bd, "DEFAULT_OUTPUT_PATH", fake_dist):
            with self.assertRaisesRegex(ValueError, "small/fixture run"):
                bd.build_dashboard(
                    eval_path=EVAL_FIXTURE_PATH,
                    run_path=RUN_FIXTURE_PATH,
                    output_path=fake_dist,
                )

    def test_checked_in_dist_reflects_full_dataset_not_fixture(self) -> None:
        from scripts.build_dashboard import DEFAULT_OUTPUT_PATH

        if not DEFAULT_OUTPUT_PATH.exists():
            self.skipTest("dashboard/dist/index.html not present")
        content = DEFAULT_OUTPUT_PATH.read_text(encoding="utf-8")
        self.assertIn("1,067,371 / 1,067,371 (exact match)", content)
        self.assertNotIn("168 / 168", content)
        self.assertNotIn("{{", content)

    def test_timezone_offset_formatting_handles_various_offsets(self) -> None:
        dt_utc = datetime.fromisoformat("2026-11-11T16:04:25+00:00")
        self.assertEqual(format_timezone_offset(dt_utc), "UTC+00:00")

        dt_vn = datetime.fromisoformat("2026-11-11T23:04:25+07:00")
        self.assertEqual(format_timezone_offset(dt_vn), "UTC+07:00")

        dt_ny = datetime.fromisoformat("2026-11-11T11:04:25-05:00")
        self.assertEqual(format_timezone_offset(dt_ny), "UTC-05:00")

        _, date_str, formatted = parse_artifact_datetime("2026-11-11T23:04:25+07:00")
        self.assertEqual(date_str, "2026-11-11")
        self.assertEqual(formatted, "2026-11-11 23:04:25 (UTC+07:00)")

    def test_rejects_missing_budget_fractions(self) -> None:
        eval_payload = json.loads(EVAL_FIXTURE_PATH.read_text(encoding="utf-8"))
        # Remove K=0.30
        eval_payload["decision_comparison"]["frequency_business"]["metrics"] = [
            m for m in eval_payload["decision_comparison"]["frequency_business"]["metrics"]
            if round(m["budget_fraction"], 2) != 0.30
        ]
        bad_eval_file = self.temp_path / "bad_eval.json"
        bad_eval_file.write_text(json.dumps(eval_payload), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "Missing budget fraction K=0.3"):
            build_dashboard(
                eval_path=bad_eval_file,
                run_path=RUN_FIXTURE_PATH,
                output_path=self.temp_path / "out.html",
            )

    def test_rejects_snapshot_mismatch_between_run_and_model(self) -> None:
        eval_payload = json.loads(EVAL_FIXTURE_PATH.read_text(encoding="utf-8"))
        eval_payload["source_file_id"] = 999
        bad_eval_file = self.temp_path / "mismatch_eval.json"
        bad_eval_file.write_text(json.dumps(eval_payload), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "Snapshot ID mismatch"):
            build_dashboard(
                eval_path=bad_eval_file,
                run_path=RUN_FIXTURE_PATH,
                output_path=self.temp_path / "out.html",
            )

    def test_rejects_a_pipeline_record_with_failed_sql_gates(self) -> None:
        run_payload = json.loads(RUN_FIXTURE_PATH.read_text(encoding="utf-8"))
        for task in run_payload["tasks"]:
            if task["name"] == "sql_gates":
                task["status"] = "failed"
                break
        bad_run_file = self.temp_path / "failed_gates_run.json"
        bad_run_file.write_text(json.dumps(run_payload), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "successful 'sql_gates' task"):
            build_dashboard(
                eval_path=EVAL_FIXTURE_PATH,
                run_path=bad_run_file,
                output_path=self.temp_path / "out.html",
            )

    def test_rejects_a_pipeline_record_without_sql_gates(self) -> None:
        run_payload = json.loads(RUN_FIXTURE_PATH.read_text(encoding="utf-8"))
        run_payload["tasks"] = [task for task in run_payload["tasks"] if task["name"] != "sql_gates"]
        bad_run_file = self.temp_path / "missing_gates_run.json"
        bad_run_file.write_text(json.dumps(run_payload), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "successful 'sql_gates' task"):
            build_dashboard(
                eval_path=EVAL_FIXTURE_PATH,
                run_path=bad_run_file,
                output_path=self.temp_path / "out.html",
            )

    def test_rejects_sql_gates_without_a_positive_count(self) -> None:
        run_payload = json.loads(RUN_FIXTURE_PATH.read_text(encoding="utf-8"))
        for task in run_payload["tasks"]:
            if task["name"] == "sql_gates":
                task["detail"]["count"] = 0
                break
        bad_run_file = self.temp_path / "zero_gates_run.json"
        bad_run_file.write_text(json.dumps(run_payload), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "positive integer gate count"):
            build_dashboard(
                eval_path=EVAL_FIXTURE_PATH,
                run_path=bad_run_file,
                output_path=self.temp_path / "out.html",
            )

    def test_renders_multi_holdout_summary_when_present(self) -> None:
        eval_payload = json.loads(EVAL_FIXTURE_PATH.read_text(encoding="utf-8"))
        eval_payload["multi_holdout"] = {
            "blocks": [
                {"holdout_prediction_start_date": "2010-09-16", "holdout_prediction_end_date": "2010-12-15"},
                {"holdout_prediction_start_date": "2011-09-11", "holdout_prediction_end_date": "2011-12-10"},
            ],
            "summary": {
                "interpretation": "No method has a consistent direction across blocks.",
                "frequency_business_minus_logistic_regression": {
                    "0.10": {"mean": -0.003, "min": -0.006, "max": 0.0},
                    "0.20": {"mean": 0.002, "min": -0.004, "max": 0.007},
                    "0.30": {"mean": 0.0, "min": -0.009, "max": 0.006},
                },
            },
        }
        mh_eval_file = self.temp_path / "mh_eval.json"
        mh_eval_file.write_text(json.dumps(eval_payload), encoding="utf-8")
        output_file = self.temp_path / "mh_out.html"

        build_dashboard(
            eval_path=mh_eval_file,
            run_path=RUN_FIXTURE_PATH,
            output_path=output_file,
        )
        content = output_file.read_text(encoding="utf-8")
        self.assertIn("2 temporal blocks", content)
        self.assertIn("No method has a consistent direction across blocks.", content)
        self.assertIn("-0.300%", content)
        self.assertIn('id="multi-holdout-metrics"', content)
        self.assertIn("const multiHoldoutData =", content)
        self.assertNotIn("{{", content)


if __name__ == "__main__":
    unittest.main()
