import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestRootArtifactPolicy(unittest.TestCase):
    def test_generated_artifacts_not_in_repo_root(self) -> None:
        disallowed_exact = {
            "order_search_summary.xlsx",
            "multi_sku_engine.xlsx",
            "all_products_actuals_and_bookings_revised.xlsx",
            "skipped_products.csv",
        }
        root_files = {p.name for p in REPO_ROOT.iterdir() if p.is_file()}

        self.assertTrue(disallowed_exact.isdisjoint(root_files))

        stats_in_root = list(REPO_ROOT.glob("stats_model_forecasts_*.xlsx"))
        compiled_in_root = list(REPO_ROOT.glob("compiled_stats_model_forecasts_*.xlsx"))
        self.assertEqual(stats_in_root, [])
        self.assertEqual(compiled_in_root, [])


if __name__ == "__main__":
    unittest.main()
