import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestScaffoldLayout(unittest.TestCase):
    def test_expected_phase1_dirs_exist(self) -> None:
        for rel in ("src", "src/demand_forecast", "scripts", "tests", "config"):
            self.assertTrue((REPO_ROOT / rel).exists(), msg=f"Missing: {rel}")

    def test_expected_canonical_script_entrypoints_exist(self) -> None:
        entrypoints = [
            "scripts/forecast/run_order_selector.py",
            "scripts/forecast/run_multi_sku_engine.py",
            "scripts/forecast/run_forecasts.py",
            "scripts/sql/load_to_sql_server.py",
            "scripts/sql/load_actuals_only_to_sql.py",
            "scripts/sql/load_budget_only_to_sql.py",
            "scripts/sql/load_shipments_only_to_sql.py",
            "scripts/sql/order_selector_parity_test.py",
            "scripts/sql/freeze_baseline_run.py",
            "scripts/sql/refresh_salesforce_pipeline_to_sql.py",
            "scripts/ingest/refresh_essbase_inputs.py",
            "scripts/salesforce/combine_closed_opportunities.py",
            "scripts/sql/reconcile_compiled_forecast.py",
        ]
        for rel in entrypoints:
            self.assertTrue((REPO_ROOT / rel).exists(), msg=f"Missing entrypoint: {rel}")


if __name__ == "__main__":
    unittest.main()
