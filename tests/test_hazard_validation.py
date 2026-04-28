from __future__ import annotations

import unittest

import pandas as pd

from src.demand_forecast.salesforce_hazard.validation import (
    build_actuals_table,
    compute_hit_rates,
    evaluate_snapshot,
)


class TestComputeHitRates(unittest.TestCase):
    def test_exact_match_scores_one_at_pm0(self) -> None:
        predicted = pd.Series([pd.Period("2025-04", freq="M")])
        actual = pd.Series([pd.Period("2025-04", freq="M")])

        metrics = compute_hit_rates(predicted, actual, tolerances=[0, 1])

        self.assertEqual(metrics["hit_rate_pm_0"], 1.0)
        self.assertEqual(metrics["hit_rate_pm_1"], 1.0)
        self.assertEqual(metrics["mae_months"], 0.0)
        self.assertEqual(metrics["n"], 1)

    def test_one_month_error_misses_pm0_hits_pm1(self) -> None:
        predicted = pd.Series([pd.Period("2025-04", freq="M")])
        actual = pd.Series([pd.Period("2025-05", freq="M")])

        metrics = compute_hit_rates(predicted, actual, tolerances=[0, 1, 3])

        self.assertEqual(metrics["hit_rate_pm_0"], 0.0)
        self.assertEqual(metrics["hit_rate_pm_1"], 1.0)
        self.assertEqual(metrics["hit_rate_pm_3"], 1.0)
        self.assertEqual(metrics["mae_months"], 1.0)

    def test_drops_rows_with_nat_predicted_or_actual(self) -> None:
        predicted = pd.Series(
            [pd.Period("2025-04", freq="M"), pd.NaT, pd.Period("2025-08", freq="M")],
            dtype="period[M]",
        )
        actual = pd.Series(
            [pd.Period("2025-04", freq="M"), pd.Period("2025-09", freq="M"), pd.NaT],
            dtype="period[M]",
        )

        metrics = compute_hit_rates(predicted, actual, tolerances=[0])

        self.assertEqual(metrics["n"], 1)
        self.assertEqual(metrics["hit_rate_pm_0"], 1.0)


def _row(opp_key: str, **overrides):
    base = {
        "opp_key": opp_key,
        "snapshot_month": pd.Timestamp("2025-01-01"),
        "expected_close_date_clean": pd.Timestamp("2025-04-15"),
        "stage": "X",
        "pushes_last_6": 0,
    }
    for h in range(1, 13):
        base[f"p_close_won_m{h}"] = 0.0
    base.update(overrides)
    return base


class TestEvaluateSnapshot(unittest.TestCase):
    def test_perfect_predictions_score_one_across_methods(self) -> None:
        scored = pd.DataFrame([_row("OPP-1", p_close_won_m3=0.9)])
        actuals = pd.DataFrame(
            {
                "opp_key": ["OPP-1"],
                "actual_close_month": [pd.Period("2025-04", freq="M")],
            }
        )

        per_opp, summary = evaluate_snapshot(
            scored,
            actuals,
            stage_median_lookup={"X": 3},
            snapshot_T=pd.Timestamp("2025-01-01"),
            tolerances=[0, 1],
        )

        self.assertEqual(len(per_opp), 1)
        row = per_opp.iloc[0]
        self.assertEqual(row["actual_close_month"], pd.Period("2025-04", freq="M"))
        self.assertEqual(row["predicted_argmax"], pd.Period("2025-04", freq="M"))
        self.assertEqual(row["b_stated"], pd.Period("2025-04", freq="M"))
        self.assertEqual(row["b_stage_median"], pd.Period("2025-04", freq="M"))

        # summary contains one row per method with hit_rate_pm_0 = 1.0
        method_rows = summary.set_index("method")
        for method in ["argmax", "expected", "stated", "stage_median", "stage_pushed"]:
            self.assertEqual(method_rows.loc[method, "hit_rate_pm_0"], 1.0)

    def test_drops_opps_with_no_actual_close(self) -> None:
        scored = pd.DataFrame(
            [
                _row("OPP-1", p_close_won_m3=0.9),
                _row("OPP-2", p_close_won_m3=0.9),
            ]
        )
        actuals = pd.DataFrame(
            {
                "opp_key": ["OPP-1"],
                "actual_close_month": [pd.Period("2025-04", freq="M")],
            }
        )

        per_opp, summary = evaluate_snapshot(
            scored,
            actuals,
            stage_median_lookup={"X": 3},
            snapshot_T=pd.Timestamp("2025-01-01"),
            tolerances=[0],
        )

        self.assertEqual(len(per_opp), 1)
        self.assertEqual(per_opp.iloc[0]["opp_key"], "OPP-1")
        method_rows = summary.set_index("method")
        self.assertEqual(method_rows.loc["argmax", "n"], 1)


class TestBuildActualsTable(unittest.TestCase):
    def test_uses_last_stage_change_date_when_available(self) -> None:
        df_closed = pd.DataFrame(
            {
                "opp_key": ["A"],
                "opp_key_day": ["A"],
                "opp_key_fallback_day": ["A"],
                "opp_key_fallback_month": [None],
                "stage": ["8-PO In House"],
                "last_stage_change_date": [pd.Timestamp("2025-04-15")],
                "close_date_expected": [pd.Timestamp("2123-01-01")],  # garbage
                "is_won": [True],
            }
        )

        result = build_actuals_table(df_closed)

        self.assertEqual(len(result), 1)
        self.assertEqual(result.iloc[0]["actual_close_month"], pd.Period("2025-04", freq="M"))

    def test_drops_rows_with_outlier_actual_close_dates(self) -> None:
        df_closed = pd.DataFrame(
            {
                "opp_key": ["A", "B", "C"],
                "opp_key_day": ["A", "B", "C"],
                "opp_key_fallback_day": ["A", "B", "C"],
                "opp_key_fallback_month": [None, None, None],
                "stage": ["8-PO In House", "Closed Lost", "8-PO In House"],
                "last_stage_change_date": [
                    pd.Timestamp("2025-04-15"),  # valid
                    pd.Timestamp("1992-09-24"),  # too old
                    pd.Timestamp("2123-04-02"),  # too future
                ],
                "is_won": [True, False, True],
            }
        )

        result = build_actuals_table(df_closed)

        self.assertEqual(len(result), 1)
        self.assertEqual(result.iloc[0]["opp_key"], "A")

    def test_falls_back_to_close_date_when_stage_change_missing(self) -> None:
        df_closed = pd.DataFrame(
            {
                "opp_key": ["A"],
                "opp_key_day": ["A"],
                "opp_key_fallback_day": ["A"],
                "opp_key_fallback_month": [None],
                "stage": ["8-PO In House"],
                "last_stage_change_date": [pd.NaT],
                "close_date_actual": [pd.Timestamp("2025-06-01")],
                "is_won": [True],
            }
        )

        result = build_actuals_table(df_closed)

        self.assertEqual(len(result), 1)
        self.assertEqual(result.iloc[0]["actual_close_month"], pd.Period("2025-06", freq="M"))


if __name__ == "__main__":
    unittest.main()
