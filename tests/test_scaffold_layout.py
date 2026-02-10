import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestScaffoldLayout(unittest.TestCase):
    def test_expected_phase1_dirs_exist(self) -> None:
        for rel in ("src", "src/demand_forecast", "scripts", "tests", "config"):
            self.assertTrue((REPO_ROOT / rel).exists(), msg=f"Missing: {rel}")

    def test_expected_script_wrappers_exist(self) -> None:
        wrappers = [
            "scripts/run_order_selector.py",
            "scripts/run_multi_sku_engine.py",
            "scripts/run_forecasts.py",
            "scripts/load_to_sql_server.py",
            "scripts/load_actuals_only_to_sql.py",
            "scripts/order_selector_parity_test.py",
            "scripts/freeze_baseline_run.py",
            "scripts/refresh_salesforce_pipeline_to_sql.py",
            "scripts/reconcile_compiled_forecast.py",
        ]
        for rel in wrappers:
            self.assertTrue((REPO_ROOT / rel).exists(), msg=f"Missing wrapper: {rel}")


if __name__ == "__main__":
    unittest.main()

