from __future__ import annotations

import sys
import unittest
from unittest.mock import patch

import scripts.sql.load_forecast_only_to_sql as loader


class TestForecastLoaderTargetTableArg(unittest.TestCase):
    def test_target_table_arg_is_required(self) -> None:
        argv = [
            "load_forecast_only_to_sql.py",
            "--run-id",
            "RUN_TEST_REQUIRED",
            "--dry-run",
        ]
        with patch.object(sys, "argv", argv):
            with self.assertRaises(SystemExit) as cm:
                loader.parse_args()
        # argparse exits with code 2 on missing required arg
        self.assertNotEqual(cm.exception.code, 0)

    def test_target_table_auto_no_longer_accepted(self) -> None:
        argv = [
            "load_forecast_only_to_sql.py",
            "--run-id",
            "RUN_TEST_AUTO_REJECTED",
            "--target-table",
            "auto",
            "--dry-run",
        ]
        with patch.object(sys, "argv", argv):
            with self.assertRaises(SystemExit) as cm:
                loader.parse_args()
        # argparse exits with code 2 on invalid choice
        self.assertNotEqual(cm.exception.code, 0)

    def test_resolve_target_table_prod_returns_prod_table_constant(self) -> None:
        self.assertEqual(
            loader._resolve_target_table("RUN_20260504_xyz", "prod"),
            "dbo.fact_forecast_monthly",
        )

    def test_resolve_target_table_test_returns_test_table_constant(self) -> None:
        self.assertEqual(
            loader._resolve_target_table("anything", "test"),
            "dbo.fact_forecast_monthly_test",
        )

    def test_run_id_parses_as_date_is_no_longer_exposed(self) -> None:
        # Once 'auto' mode is gone, the run_id->date heuristic is dead code.
        # Removing it keeps the loader's surface area minimal and prevents
        # callers from re-introducing implicit prod/test routing.
        self.assertFalse(
            hasattr(loader, "_run_id_parses_as_date"),
            "_run_id_parses_as_date should be removed once 'auto' mode is gone.",
        )


if __name__ == "__main__":
    unittest.main()
