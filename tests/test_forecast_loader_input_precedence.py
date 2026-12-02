from __future__ import annotations

import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import pandas as pd

import scripts.sql.load_forecast_only_to_sql as loader


class TestForecastLoaderInputPrecedence(unittest.TestCase):
    def test_explicit_forecast_file_disables_auto_parquet(self) -> None:
        df = pd.DataFrame(
            {
                "product_id": ["100"],
                "bu_id": ["D100"],
                "forecast_month": ["2026-02-01"],
                "model_type": ["SARIMA"],
                "forecast_value": [1.0],
            }
        )
        args = Namespace(
            server="(localdb)\\MSSQLLocalDB",
            database="Forecast_Database",
            driver="ODBC Driver 17 for SQL Server",
            run_id="TEST_RUN",
            forecast_file="explicit.xlsx",
            forecast_parquet_file=None,
            target_table="test",
            dry_run=True,
        )
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td)
            with patch.object(loader, "parse_args", return_value=args), patch.object(
                loader,
                "resolve_forecast_parquet",
                return_value=Path("auto.parquet"),
            ) as mock_resolve_parquet, patch.object(
                loader,
                "resolve_forecast_file",
                return_value=Path("explicit.xlsx"),
            ) as mock_resolve_file, patch.object(
                loader.pd,
                "read_excel",
                return_value=df,
            ) as mock_read_excel, patch.object(
                loader.pd,
                "read_parquet",
                return_value=df,
            ) as mock_read_parquet, patch.object(
                loader,
                "create_run_dir",
                return_value=run_dir,
            ), patch.object(
                loader,
                "publish_to_processed",
                return_value=run_dir / "load_forecast_only_to_sql_dry_run.json",
            ):
                rc = loader.main()
        self.assertEqual(rc, 0)
        self.assertFalse(mock_resolve_parquet.called)
        self.assertTrue(mock_resolve_file.called)
        self.assertTrue(mock_read_excel.called)
        self.assertFalse(mock_read_parquet.called)


if __name__ == "__main__":
    unittest.main()
