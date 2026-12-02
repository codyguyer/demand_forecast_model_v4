from __future__ import annotations

import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd

import scripts.forecast.run_forecasts as rf


class TestRunForecastsModelSummaryOverride(unittest.TestCase):
    # Decorators, not more `with` items: the block below is at Python's nesting limit.
    # Transitions and the archive screen are out of scope here (the SQL connection is a Mock,
    # and with Salesforce disabled no catalog is loaded).
    @patch.object(rf, "apply_product_transitions", new=lambda df, *_args, **_kwargs: (df, {}))
    @patch.object(
        rf,
        "_load_product_catalog_sql",
        new=lambda _conn: pd.DataFrame(columns=["group_key", "business_unit_code", "forecast_status"]),
    )
    def test_model_summary_file_takes_precedence_over_sql_model_summary(self) -> None:
        df_actuals = pd.DataFrame(
            {
                "Product": ["224"],
                "Division": ["D100"],
                "Month": ["2025-01-01"],
                "Actuals": [10.0],
                "Bookings": [10.0],
            }
        )
        args = Namespace(
            data_source="sql",
            fallback_policy="never",
            write_mode="db",
            server="(localdb)\\MSSQLLocalDB",
            database="Forecast_Database",
            driver="ODBC Driver 17 for SQL Server",
            model_run_id="RUN_BASE",
            model_summary_file="custom_model_summary.xlsx",
            sku_pairs="",
            max_workers=1,
            disable_ml=True,
            disable_prophet=True,
            disable_salesforce=True,
        )

        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td)
            summary_path = run_dir / "custom_model_summary.xlsx"
            with pd.ExcelWriter(summary_path, engine="openpyxl") as writer:
                pd.DataFrame(
                    {"Product": ["224"], "Division": ["D100"], "Chosen_Model": ["SARIMA_baseline"]}
                ).to_excel(writer, index=False, sheet_name="Model_Summary")
            args.model_summary_file = str(summary_path)

            mock_conn = Mock()
            with patch.object(rf, "_parse_args", return_value=args), patch.object(
                rf, "create_run_dir", return_value=run_dir
            ), patch.object(
                rf, "validate_fallback_policy", return_value="never"
            ), patch.object(
                rf, "allows_implicit_excel_fallback", return_value=False
            ), patch.object(
                rf, "check_sql_dependencies", return_value=[]
            ), patch.object(
                rf, "required_preflight_passed", return_value=True
            ), patch.object(
                rf, "write_preflight_artifact", return_value={}
            ), patch.object(
                rf, "_connect_sql", return_value=mock_conn
            ), patch.object(
                rf, "_resolve_sql_run_id", return_value="RUN_BASE"
            ), patch.object(
                rf, "_load_sql_actuals_and_summary", return_value=(df_actuals, pd.DataFrame())
            ), patch.object(
                rf, "_load_holdout_ts_sql", return_value=pd.DataFrame()
            ), patch.object(
                rf, "load_model_choices", return_value={}
            ) as mock_load_file, patch.object(
                rf, "load_model_choices_sql", return_value={}
            ) as mock_load_sql, patch.object(
                rf, "load_orders_map_sql", return_value={}
            ), patch.object(
                rf, "aggregate_monthly_duplicates", side_effect=lambda x: x
            ), patch.object(
                rf, "validate_dataframe_contract", side_effect=lambda df, *_args, **_kwargs: df
            ), patch.object(
                rf, "filter_to_completed_months", side_effect=lambda df, **_kwargs: df
            ), patch.object(
                rf, "mark_prelaunch_actuals_as_missing", side_effect=lambda df, **_kwargs: df
            ), patch.object(
                rf, "write_stage_metrics", return_value=None
            ):
                rc = rf.main()

        self.assertEqual(rc, 0)
        self.assertTrue(mock_load_file.called)
        self.assertFalse(mock_load_sql.called)


if __name__ == "__main__":
    unittest.main()
