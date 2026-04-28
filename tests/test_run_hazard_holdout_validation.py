from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import pandas as pd

from src.demand_forecast.salesforce_hazard.validation import (
    run_regression_validation,
    run_rule_only_validation,
    run_walk_forward_validation,
)


class _FakeTrainer:
    """Stand-in for ``train_hazard_model`` that records calls and writes a stub pickle."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, df_train, cutoff_month, model_path):
        self.calls.append(
            {"cutoff_month": cutoff_month, "model_path": Path(model_path), "n_rows": len(df_train)}
        )
        Path(model_path).parent.mkdir(parents=True, exist_ok=True)
        Path(model_path).write_text("STUB_MODEL")
        return {"model_path": Path(model_path), "auc": 0.5, "log_loss": 0.5}


class _FakeScorer:
    """Stand-in for ``score_latest_snapshot`` that returns canned per-opp probabilities."""

    def __init__(self, scored: pd.DataFrame) -> None:
        self.scored = scored
        self.calls: list[dict] = []

    def __call__(self, df_panel, df_uom, model_path, output_dir, snapshot_month, **kwargs):
        self.calls.append({"snapshot_month": snapshot_month})
        return {"latest_month": snapshot_month, "line_scores": self.scored.copy()}


def _scored_row(opp_key, snapshot, **probs):
    base = {"opp_key": opp_key, "snapshot_month": snapshot, "stage": "X", "pushes_last_6": 0,
            "expected_close_date_clean": pd.Timestamp("2025-04-15")}
    for h in range(1, 13):
        base[f"p_close_won_m{h}"] = 0.0
    base.update(probs)
    return base


class TestRunWalkForwardValidation(unittest.TestCase):
    def test_writes_per_opp_and_summary_for_one_snapshot(self) -> None:
        snapshot_T = pd.Timestamp("2025-01-01")
        df_panel = pd.DataFrame(
            [
                {
                    "opp_key": "OPP-1",
                    "snapshot_month": snapshot_T,
                    "stage": "X",
                    "y": 0,
                    "horizon": 1,
                    "expected_close_date_clean": pd.Timestamp("2025-04-15"),
                    "pushes_last_6": 0,
                }
            ]
        )
        df_closed = pd.DataFrame(
            {
                "opp_key": ["OPP-1"],
                "close_date_actual": [pd.Timestamp("2025-04-10")],
                "is_won": [True],
            }
        )
        df_uom = pd.DataFrame({"salesforce_product_name": ["SKU-1"], "Units": ["units"]})

        scored = pd.DataFrame([_scored_row("OPP-1", snapshot_T, p_close_won_m3=0.9)])

        trainer = _FakeTrainer()
        scorer = _FakeScorer(scored)

        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp)
            result = run_walk_forward_validation(
                df_panel=df_panel,
                df_closed=df_closed,
                df_uom=df_uom,
                snapshot_dates=[snapshot_T],
                output_dir=output_dir,
                stage_median_lookup={"X": 3},
                train_fn=trainer,
                score_fn=scorer,
                tolerances=[0, 1],
            )

            self.assertTrue(Path(result["per_opp_path"]).exists())
            self.assertTrue(Path(result["summary_path"]).exists())

            per_opp = pd.read_parquet(result["per_opp_path"])
            summary = pd.read_csv(result["summary_path"])

            self.assertEqual(len(per_opp), 1)
            self.assertEqual(per_opp.iloc[0]["opp_key"], "OPP-1")
            self.assertEqual(len(summary[summary["method"] == "argmax"]), 1)
            self.assertEqual(
                float(summary[summary["method"] == "argmax"]["hit_rate_pm_0"].iloc[0]),
                1.0,
            )

        self.assertEqual(len(trainer.calls), 1)
        self.assertEqual(len(scorer.calls), 1)
        self.assertEqual(scorer.calls[0]["snapshot_month"], snapshot_T)


class TestRunRuleOnlyValidation(unittest.TestCase):
    def test_writes_summary_with_only_baseline_methods(self) -> None:
        snapshot_T = pd.Timestamp("2025-01-01")
        df_panel = pd.DataFrame(
            [
                # historical panel rows for stage_median lookup
                {
                    "opp_key": "HIST-1",
                    "opp_key_fallback_day": "HIST-1",
                    "snapshot_month": pd.Timestamp("2024-01-01"),
                    "stage": "X",
                    "expected_close_date_clean": pd.Timestamp("2024-04-01"),
                    "pushes_last_6": 0,
                },
                {
                    "opp_key": "HIST-2",
                    "opp_key_fallback_day": "HIST-2",
                    "snapshot_month": pd.Timestamp("2024-02-01"),
                    "stage": "X",
                    "expected_close_date_clean": pd.Timestamp("2024-07-01"),
                    "pushes_last_6": 0,
                },
                # opp open at snapshot_T
                {
                    "opp_key": "OPP-1",
                    "opp_key_fallback_day": "OPP-1",
                    "snapshot_month": snapshot_T,
                    "stage": "X",
                    "expected_close_date_clean": pd.Timestamp("2025-04-15"),
                    "pushes_last_6": 0,
                },
            ]
        )
        df_closed = pd.DataFrame(
            {
                "opp_key": ["HIST-1", "HIST-2", "OPP-1"],
                "opp_key_fallback_day": ["HIST-1", "HIST-2", "OPP-1"],
                "close_date_actual": [
                    pd.Timestamp("2024-04-15"),
                    pd.Timestamp("2024-07-15"),
                    pd.Timestamp("2025-04-10"),
                ],
                "is_won": [True, True, True],
            }
        )

        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp)
            result = run_rule_only_validation(
                df_panel=df_panel,
                df_closed=df_closed,
                snapshot_dates=[snapshot_T],
                output_dir=output_dir,
                tolerances=[0, 1],
            )

            self.assertTrue(Path(result["per_opp_path"]).exists())
            self.assertTrue(Path(result["summary_path"]).exists())

            summary = pd.read_csv(result["summary_path"])
            methods = set(summary["method"].unique())

            self.assertIn("stated", methods)
            self.assertIn("stage_median", methods)
            self.assertIn("stage_pushed", methods)
            self.assertNotIn("argmax", methods)
            self.assertNotIn("expected", methods)


class TestRunRegressionValidation(unittest.TestCase):
    def _build_synthetic_panel_and_closed(self) -> tuple[pd.DataFrame, pd.DataFrame]:
        rows = []
        # ~120 historical opp-snapshot rows so the model has enough training data.
        for opp_idx in range(60):
            opp_key = f"OPP-H{opp_idx:03d}"
            stage = "X" if opp_idx % 2 == 0 else "Y"
            snap = pd.Timestamp("2024-06-01") + pd.DateOffset(months=opp_idx % 6)
            close_lag = 3 if stage == "X" else 6
            rows.append(
                {
                    "opp_key": opp_key,
                    "opp_key_day": opp_key,
                    "opp_key_fallback_day": opp_key,
                    "opp_key_fallback_month": None,
                    "snapshot_month": snap,
                    "stage": stage,
                    "pushes_last_6": 0,
                    "expected_close_date_clean": snap + pd.DateOffset(months=close_lag),
                    "months_in_pipeline": 1,
                }
            )
        # Add 6 still-open opps at snapshot_T = 2025-04-01 (one closed since, five open)
        snapshot_T = pd.Timestamp("2025-04-01")
        for opp_idx in range(6):
            opp_key = f"OPP-T{opp_idx:03d}"
            stage = "X" if opp_idx % 2 == 0 else "Y"
            close_lag = 3 if stage == "X" else 6
            rows.append(
                {
                    "opp_key": opp_key,
                    "opp_key_day": opp_key,
                    "opp_key_fallback_day": opp_key,
                    "opp_key_fallback_month": None,
                    "snapshot_month": snapshot_T,
                    "stage": stage,
                    "pushes_last_6": 0,
                    "expected_close_date_clean": snapshot_T + pd.DateOffset(months=close_lag),
                    "months_in_pipeline": 2,
                }
            )
        df_panel = pd.DataFrame(rows)

        # Closed-opp records: every historical opp closed at snap + close_lag.
        closed_rows = []
        for opp_idx in range(60):
            opp_key = f"OPP-H{opp_idx:03d}"
            stage = "X" if opp_idx % 2 == 0 else "Y"
            snap = pd.Timestamp("2024-06-01") + pd.DateOffset(months=opp_idx % 6)
            close_lag = 3 if stage == "X" else 6
            close_date = snap + pd.DateOffset(months=close_lag)
            closed_rows.append(
                {
                    "opp_key": opp_key,
                    "opp_key_day": opp_key,
                    "opp_key_fallback_day": opp_key,
                    "opp_key_fallback_month": None,
                    "close_date_actual": close_date,
                    "is_won": True,
                }
            )
        # Two of the test snapshot opps have closed since (the others are still open).
        for opp_idx in [0, 1]:
            opp_key = f"OPP-T{opp_idx:03d}"
            stage = "X" if opp_idx % 2 == 0 else "Y"
            close_lag = 3 if stage == "X" else 6
            close_date = snapshot_T + pd.DateOffset(months=close_lag)
            closed_rows.append(
                {
                    "opp_key": opp_key,
                    "opp_key_day": opp_key,
                    "opp_key_fallback_day": opp_key,
                    "opp_key_fallback_month": None,
                    "close_date_actual": close_date,
                    "is_won": True,
                }
            )
        df_closed = pd.DataFrame(closed_rows)
        return df_panel, df_closed

    def test_writes_per_opp_and_summary_with_ml_methods(self) -> None:
        df_panel, df_closed = self._build_synthetic_panel_and_closed()
        snapshot_T = pd.Timestamp("2025-04-01")

        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp)
            result = run_regression_validation(
                df_panel=df_panel,
                df_closed=df_closed,
                snapshot_dates=[snapshot_T],
                output_dir=output_dir,
                variants=["rich", "behavior_only"],
                families=["ridge"],
                tolerances=[0, 1, 3],
            )

            self.assertTrue(Path(result["per_opp_path"]).exists())
            self.assertTrue(Path(result["summary_path"]).exists())

            summary = pd.read_csv(result["summary_path"])
            methods = set(summary["method"].unique())
            self.assertIn("stated", methods)
            self.assertIn("stage_median", methods)
            self.assertIn("stage_pushed", methods)
            self.assertIn("ml_rich", methods)
            self.assertIn("ml_behavior_only", methods)


if __name__ == "__main__":
    unittest.main()
