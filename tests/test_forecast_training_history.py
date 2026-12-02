from __future__ import annotations

import unittest
from unittest.mock import patch

import pandas as pd

from scripts.forecast import run_forecasts
from scripts.sql import load_forecast_only_to_sql as loader


class TestForecastTrainingHistory(unittest.TestCase):
    def test_counts_nonzero_revised_actual_months(self) -> None:
        actuals = pd.Series([None, 0, 2, 0.0, 3, -1])

        self.assertEqual(run_forecasts._count_training_history_months(actuals), 3)

    def test_active_blended_pair_uses_transition_source(self) -> None:
        blended_pairs = {("ASEPSIS DEMO", "D200")}

        self.assertEqual(
            run_forecasts._training_history_source("Asepsis Demo", "D200", blended_pairs),
            "transition_blended_history",
        )

    def test_graduated_or_non_transition_pair_uses_own_source(self) -> None:
        self.assertEqual(
            run_forecasts._training_history_source("Asepsis Demo", "D200", set()),
            "own_history",
        )

    def test_blended_pairs_are_resolved_from_transition_log_group_key(self) -> None:
        report = {
            "blend_log": [
                {
                    "new_product": "ITEM_NEW",
                    "new_group_key": "Asepsis Demo",
                    "new_bu": "D200",
                    "months_blended": 12,
                },
                {
                    "new_product": "ITEM_ZERO",
                    "new_group_key": "Zero Demo",
                    "new_bu": "D200",
                    "months_blended": 0,
                },
            ]
        }

        self.assertEqual(
            run_forecasts._transition_blended_pairs(report),
            {("ASEPSIS DEMO", "D200")},
        )

    def test_sku_task_attaches_training_history_metadata_to_forecast_rows(self) -> None:
        months = pd.date_range("2026-01-01", periods=3, freq="MS")
        df_sku = pd.DataFrame(
            {
                run_forecasts.COL_ACTUALS: [None, 2.0, 4.0],
                run_forecasts.COL_BOOKINGS: [0.0, 0.0, 0.0],
            },
            index=months,
        )
        forecast_rows = pd.DataFrame(
            {
                "forecast_month": pd.date_range("2026-04-01", periods=1, freq="MS"),
                "forecast_value": [5.0],
                "lower_ci": [None],
                "upper_ci": [None],
                "model_group": ["baseline_ets"],
                "model_type": ["ETS"],
                "model_label": ["ETS"],
                "p": [None],
                "d": [None],
                "q": [None],
                "P": [None],
                "D": [None],
                "Q": [None],
                "s": [None],
                "regressor_names": [None],
                "regressor_details": [None],
                "product_id": ["Asepsis Demo"],
                "bu_id": ["D200"],
                "run_id": ["RUN_TEST"],
                "training_start": [months.min()],
                "training_end": [months.max()],
                "horizon_months_ahead": [1],
                "model_status": ["ok"],
                "model_status_reason": [""],
            }
        )
        task = {
            "idx": 1,
            "total_skus": 1,
            "prod": "Asepsis Demo",
            "div": "D200",
            "choice": {},
            "order": (0, 1, 0),
            "seasonal_order": (0, 1, 0, 12),
            "df_sku": df_sku,
            "summary_product": pd.DataFrame(),
            "pipeline_history": pd.DataFrame(),
            "feature_mode": None,
            "pipeline_reason": "No pipeline rows.",
            "holdout_ts_all": pd.DataFrame(),
            "output_run_id": "RUN_TEST",
            "enable_ml": False,
            "enable_prophet": False,
            "training_history_months": 2,
            "training_history_source": "transition_blended_history",
        }

        with patch.object(run_forecasts, "generate_forecast_variants", return_value=forecast_rows):
            with patch.object(run_forecasts, "_compute_holdout_weights", return_value=({}, {}, [])):
                with patch.object(run_forecasts, "_model_group_from_choice", return_value="baseline_ets"):
                    result = run_forecasts._run_sku_forecast_task(task)

        self.assertEqual(result["status"], "ok")
        out = result["fc_df"]
        self.assertEqual(set(out["training_history_months"]), {2})
        self.assertEqual(set(out["training_history_source"]), {"transition_blended_history"})


class TestForecastLoaderTrainingHistoryContract(unittest.TestCase):
    def test_loader_row_preserves_training_history_fields(self) -> None:
        row = loader._build_forecast_row(
            0,
            pd.Series(
                {
                    "product_id": "Asepsis Demo",
                    "bu_id": "D200",
                    "forecast_month": "2026-05-01",
                    "model_type": "BLEND",
                    "forecast_value": 12.5,
                    "recommended_model": True,
                    "training_history_months": 46,
                    "training_history_source": "transition_blended_history",
                }
            ),
            run_id="RUN_TEST",
            source_name="forecast_library.parquet",
        )
        mapped = dict(zip(loader.FORECAST_INSERT_COLUMNS, row, strict=False))

        self.assertEqual(mapped["training_history_months"], 46)
        self.assertEqual(mapped["training_history_source"], "transition_blended_history")

    def test_loader_insert_columns_include_training_history_before_source_metadata(self) -> None:
        self.assertIn("training_history_months", loader.FORECAST_INSERT_COLUMNS)
        self.assertIn("training_history_source", loader.FORECAST_INSERT_COLUMNS)
        self.assertLess(
            loader.FORECAST_INSERT_COLUMNS.index("training_history_source"),
            loader.FORECAST_INSERT_COLUMNS.index("source_file"),
        )


class TestForecastConfidenceMigrationContract(unittest.TestCase):
    def test_view_prefers_fact_training_history_months_with_actuals_fallback(self) -> None:
        migration = (
            run_forecasts.Path(__file__).resolve().parents[1]
            / "db_architecture"
            / "sql_migrations"
            / "20260505_add_training_history_confidence_months.sql"
        )
        text = migration.read_text(encoding="utf-8")

        self.assertIn("ALTER TABLE dbo.fact_forecast_monthly ADD training_history_months INT NULL", text)
        self.assertIn("ALTER TABLE dbo.fact_forecast_monthly ADD training_history_source NVARCHAR(40) NULL", text)
        self.assertIn("CREATE OR ALTER VIEW dbo.vw_sku_to_group_key", text)
        self.assertIn("CREATE OR ALTER VIEW dbo.vw_transition_labels", text)
        self.assertIn("COALESCE(fr.training_history_months, nzc.nonzero_months, 0)", text)
        self.assertIn("forecast_confidence_note", text)

    def test_canonical_setup_matches_view_training_history_logic(self) -> None:
        setup = run_forecasts.Path(__file__).resolve().parents[1] / "db_architecture" / "sql_server_setup.sql"
        text = setup.read_text(encoding="utf-8")

        self.assertIn("training_history_months INT NULL", text)
        self.assertIn("training_history_source NVARCHAR(40) NULL", text)
        self.assertIn("COALESCE(fr.training_history_months, nzc.nonzero_months, 0)", text)
        self.assertIn("dbo.vw_sku_to_group_key", text)
        self.assertIn(") IS NOT NULL", text)
        self.assertLess(
            text.index("CREATE TABLE dbo.product_transition_map"),
            text.index("CREATE OR ALTER VIEW dbo.vw_transition_labels"),
        )


if __name__ == "__main__":
    unittest.main()
