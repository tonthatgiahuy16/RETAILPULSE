"""Guard the staged dbt ownership boundary.

The staging and revenue mart models own typed transaction classification and
event-date revenue aggregation from immutable raw rows. Migration 002/003
relations remain temporary reference contracts for singular reconciliation tests
until cutover.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DBT_ROOT = PROJECT_ROOT / "dbt"
MODELS_ROOT = DBT_ROOT / "models"
MODEL_CONFIG_BLOCK = re.compile(r"\{\{\s*config\(.*?\)\s*\}\}", flags=re.DOTALL)
MODEL_ALIAS = re.compile(r"alias='([^']+)'")
ADAPTER_SELECT = re.compile(
    r"^select \* from \{\{\s*source\('([^']+)',\s*'([^']+)'\)\s*\}\}$",
    flags=re.DOTALL,
)
COMMENT = re.compile(r"--[^\n]*")


def model_files() -> list[Path]:
    return sorted(MODELS_ROOT.rglob("*.sql"))


def adapter_body(path: Path) -> str:
    """Return model SQL with the config block and comments removed."""

    return normalize_model_sql(path.read_text(encoding="utf-8"))


def normalize_model_sql(text: str) -> str:
    text = MODEL_CONFIG_BLOCK.sub("", text)
    text = COMMENT.sub("", text)
    return " ".join(text.split())


def is_adapter_sql(text: str) -> bool:
    return ADAPTER_SELECT.fullmatch(normalize_model_sql(text)) is not None


def model_alias(path: Path) -> str | None:
    match = MODEL_ALIAS.search(path.read_text(encoding="utf-8"))
    return match.group(1) if match else None


class DbtAdapterRoleTests(unittest.TestCase):
    def test_models_exist(self) -> None:
        self.assertTrue(model_files(), "dbt/models must contain the adapter models")

    def test_staging_is_append_only_incremental_and_owns_raw_classification(self) -> None:
        sql = (MODELS_ROOT / "staging" / "stg_online_retail_transaction.sql").read_text(
            encoding="utf-8"
        )
        lower_sql = sql.lower()
        self.assertIn("materialized='incremental'", lower_sql)
        self.assertIn("incremental_strategy='append'", lower_sql)
        self.assertNotIn("unique_key", lower_sql)
        self.assertIn("source('raw', 'online_retail_line')", lower_sql)
        self.assertIn("source('ops', 'source_file')", lower_sql)
        self.assertIn("source('ops', 'ingestion_batch')", lower_sql)
        self.assertIn("successful_ingestion_batch_id", lower_sql)
        self.assertIn(
            "successful_ingestion_batch_id = raw_line.first_ingestion_batch_id", lower_sql
        )

    def test_staging_does_not_depend_on_migration_002_functions(self) -> None:
        sql = (MODELS_ROOT / "staging" / "stg_online_retail_transaction.sql").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("stg.", sql.lower())

    def test_staging_timestamp_parser_accepts_canonical_space_and_fractional_forms(self) -> None:
        sql = (MODELS_ROOT / "staging" / "stg_online_retail_transaction.sql").read_text(
            encoding="utf-8"
        )
        self.assertIn("[ T]", sql)
        self.assertIn("(?:\\.[0-9]{1,6})?", sql)
        self.assertIn("invoice_date_text::timestamp without time zone", sql)

    def test_staging_declares_only_the_required_indexes(self) -> None:
        sql = (MODELS_ROOT / "staging" / "stg_online_retail_transaction.sql").read_text(
            encoding="utf-8"
        )
        compact = " ".join(sql.split())
        self.assertIn("'columns': ['source_file_id', 'sheet_name', 'source_row_number']", compact)
        self.assertIn("'unique': true", compact)
        self.assertIn("'columns': ['source_file_id', 'transaction_class']", compact)
        self.assertNotIn("'columns': ['source_file_id']", compact)

    def test_revenue_mart_is_incremental_and_reads_dbt_staging(self) -> None:
        mart = MODELS_ROOT / "marts" / "mart_revenue_daily.sql"
        sql = mart.read_text(encoding="utf-8")
        lower_sql = sql.lower()
        compact = " ".join(sql.split())
        self.assertFalse(is_adapter_sql(sql))
        self.assertIn("materialized='incremental'", lower_sql)
        self.assertIn("incremental_strategy='delete+insert'", lower_sql)
        self.assertIn("unique_key=['source_file_id', 'event_date']", lower_sql)
        self.assertIn("ref('stg_online_retail_transaction')", lower_sql)
        self.assertNotIn("int_eligible_sale_line", lower_sql)
        self.assertIn("'columns': ['source_file_id', 'event_date']", compact)
        self.assertIn("'unique': true", compact)
        self.assertIn("transaction_class in ('sale', 'cancellation')", lower_sql)

    def test_every_model_declares_a_distinct_contract_alias(self) -> None:
        aliases = {}
        for path in model_files():
            with self.subTest(model=path.name):
                alias = model_alias(path)
                self.assertIsNotNone(alias, f"{path.name}: missing config(alias='...')")
                self.assertNotIn(alias, aliases, f"{path.name}: duplicate alias {alias!r}")
                aliases[alias] = path
        self.assertEqual(len(aliases), len(model_files()))

    def test_project_declares_staging_marts_and_bi_schemas(self) -> None:
        project = (DBT_ROOT / "dbt_project.yml").read_text(encoding="utf-8")
        self.assertRegex(project, r"staging:\s*\n\s*\+materialized: view\s*\n\s*\+schema: staging")
        self.assertRegex(
            project,
            r"intermediate:\s*\n\s*\+materialized: view\s*\n\s*\+schema: intermediate",
        )
        self.assertRegex(project, r"marts:\s*\n\s*\+materialized: view\s*\n\s*\+schema: marts")
        self.assertRegex(project, r"bi:\s*\n\s*\+materialized: view\s*\n\s*\+schema: bi")

    def test_intermediate_eligible_sale_line_is_a_sale_only_view(self) -> None:
        int_model = MODELS_ROOT / "intermediate" / "int_eligible_sale_line.sql"
        sql = int_model.read_text(encoding="utf-8")
        body = normalize_model_sql(sql).lower()
        self.assertIn("materialized='view'", sql.lower())
        self.assertEqual(model_alias(int_model), "eligible_sale_line")
        self.assertIn("ref('stg_online_retail_transaction')", body)
        self.assertIn("transaction_class = 'sale'", body)

    def test_bi_sales_daily_is_a_thin_view_projection_over_mart(self) -> None:
        bi_model = MODELS_ROOT / "bi" / "bi_sales_daily.sql"
        sql = bi_model.read_text(encoding="utf-8")
        body = normalize_model_sql(sql).lower()
        self.assertIn("materialized='view'", sql.lower())
        self.assertEqual(model_alias(bi_model), "sales_daily")
        self.assertIn("ref('mart_revenue_daily')", body)
        self.assertNotIn("group by", body)
        self.assertNotIn("sum(", body)
        self.assertNotIn("count(", body)
        self.assertIn("missing_customer_id_share", body)
        self.assertIn("revenue_interpretation", body)
        self.assertIn("cancellation_interpretation", body)

    def test_ops_sources_are_declared_for_the_publish_contract(self) -> None:
        sources = (DBT_ROOT / "models" / "sources.yml").read_text(encoding="utf-8")
        self.assertRegex(sources, r"(?m)^  - name: ops$")
        self.assertIn("- name: source_file", sources)
        self.assertIn("- name: ingestion_batch", sources)

    def test_singular_tests_only_reference_known_models(self) -> None:
        models = {path.stem for path in model_files()}
        declared = set()
        for line in (DBT_ROOT / "models" / "models.yml").read_text(encoding="utf-8").splitlines():
            match = re.match(r"^  - name: (\S+)\s*$", line)
            if match:
                declared.add(match.group(1))
        self.assertEqual(declared, models, "models.yml must document exactly the adapter models")
        for path in (DBT_ROOT / "tests").glob("*.sql"):
            for ref in re.findall(r"ref\('([^']+)'\)", path.read_text(encoding="utf-8")):
                self.assertIn(ref, declared, f"{path.name}: ref('{ref}') is not a declared model")


if __name__ == "__main__":
    unittest.main()
