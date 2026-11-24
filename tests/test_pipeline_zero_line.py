"""0%/$0 Salesforce pipeline-line rule (business rule 2026-11-23)."""

from __future__ import annotations

import math
import os
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

from src.demand_forecast.exog import load_pipeline_history
from src.demand_forecast.pipeline_zero_line import (
    ENV_VAR,
    POLICY_EXCLUDE,
    POLICY_INCLUDE,
    apply_to_quantity,
    is_zero_prob_zero_price,
    resolve_policy,
    zero_line_mask,
)
from src.demand_forecast.salesforce_stage_totals import build_stage_4_7_monthly_totals

# (probability, total_price, excluded?) -- the spec's required cases plus edges.
SPEC_CASES = [
    (0, 0, True),
    (0, "", False),
    (None, 0, False),
    (0.1, 0, False),
    (0, 500, False),
    ("0", "0", True),
    (math.nan, 0, False),
    (0, math.nan, False),
    (0.0, 0.0, True),
    ("0.0", " 0 ", True),
    ("abc", 0, False),
    (0, -0.0, True),
    (35, 0, False),  # percent-scale export, non-zero
]


class TestPredicate(unittest.TestCase):
    def test_scalar_spec_cases(self) -> None:
        for prob, price, expected in SPEC_CASES:
            with self.subTest(prob=prob, price=price):
                self.assertIs(is_zero_prob_zero_price(prob, price), expected)

    def test_vectorized_matches_scalar(self) -> None:
        probs = pd.Series([c[0] for c in SPEC_CASES], dtype=object)
        prices = pd.Series([c[1] for c in SPEC_CASES], dtype=object)
        mask = zero_line_mask(probs, prices)
        self.assertEqual(mask.dtype, bool)
        self.assertEqual(mask.tolist(), [c[2] for c in SPEC_CASES])

    def test_apply_to_quantity_policies(self) -> None:
        qty = pd.Series([5.0, 3.0, np.nan, 2.0])
        prob = pd.Series([0.0, 0.0, 0.0, 0.5])
        price = pd.Series([0.0, 100.0, 0.0, 0.0])
        out = apply_to_quantity(qty, prob, price, POLICY_EXCLUDE)
        self.assertEqual(out.fillna(-1).tolist(), [0.0, 3.0, 0.0, 2.0])
        kept = apply_to_quantity(qty, prob, price, POLICY_INCLUDE)
        self.assertEqual(kept.fillna(-1).tolist(), [5.0, 3.0, -1.0, 2.0])
        # input is not mutated
        self.assertEqual(qty.iloc[0], 5.0)

    def test_resolve_policy_default_env_and_invalid(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ENV_VAR, None)
            self.assertEqual(resolve_policy(None), POLICY_EXCLUDE)
            self.assertEqual(resolve_policy("INCLUDE"), POLICY_INCLUDE)
        with mock.patch.dict(os.environ, {ENV_VAR: "include"}):
            self.assertEqual(resolve_policy(None), POLICY_INCLUDE)
            self.assertEqual(resolve_policy("exclude"), POLICY_EXCLUDE)
        with self.assertRaises(ValueError):
            resolve_policy("drop")


def _pipeline_lines() -> pd.DataFrame:
    base = {
        "Month": "2026-10",
        "Close Date": "12/15/2026",
        "Business Unit": "D100",
        "Product Code": "224",
        "Opportunity Name": "Opp",
        "Account Name": "Acct",
    }
    rows = [
        # counted line
        {**base, "Quantity": 4, "Probability": 0.5, "Total Price": 1000,
         "Factored Quantity": 2.0, "Factored Revenue": 500},
        # 0% / $0 -> excluded from unfactored units
        {**base, "Quantity": 10, "Probability": 0, "Total Price": 0,
         "Factored Quantity": 0.0, "Factored Revenue": 0, "Opportunity Name": "Opp2"},
        # 0% with a price -> kept
        {**base, "Quantity": 3, "Probability": 0, "Total Price": 600,
         "Factored Quantity": 0.0, "Factored Revenue": 0, "Opportunity Name": "Opp3"},
        # $0 with probability -> kept
        {**base, "Quantity": 2, "Probability": 0.25, "Total Price": 0,
         "Factored Quantity": 0.5, "Factored Revenue": 0, "Opportunity Name": "Opp4"},
        # blank price -> kept
        {**base, "Quantity": 1, "Probability": 0, "Total Price": None,
         "Factored Quantity": 0.0, "Factored Revenue": 0, "Opportunity Name": "Opp5"},
    ]
    return pd.DataFrame(rows)


class TestExogAggregation(unittest.TestCase):
    def _history(self, policy: str) -> pd.DataFrame:
        hist = load_pipeline_history(
            "224", "D100", pipeline_all=_pipeline_lines(), zero_line_policy=policy
        )
        self.assertEqual(len(hist), 1)
        return hist.iloc[0]

    def test_zero_line_contributes_zero_to_pipeline_qty(self) -> None:
        new = self._history(POLICY_EXCLUDE)
        old = self._history(POLICY_INCLUDE)
        self.assertAlmostEqual(old["pipeline_qty"], 20.0)
        self.assertAlmostEqual(new["pipeline_qty"], 10.0)  # 4 + 3 + 2 + 1

    def test_factored_and_stage_weighted_unchanged(self) -> None:
        new = self._history(POLICY_EXCLUDE)
        old = self._history(POLICY_INCLUDE)
        for col in (
            "pipeline_factored_qty",
            "pipeline_factored_revenue",
            "pipeline_stage_weighted_qty",
            "pipeline_stage_weighted_revenue",
        ):
            with self.subTest(col=col):
                self.assertAlmostEqual(new[col], old[col])
        self.assertAlmostEqual(new["pipeline_factored_qty"], 2.5)
        self.assertAlmostEqual(new["pipeline_stage_weighted_qty"], 2.5)

    def test_env_var_switches_default(self) -> None:
        with mock.patch.dict(os.environ, {ENV_VAR: "include"}):
            hist = load_pipeline_history("224", "D100", pipeline_all=_pipeline_lines())
        self.assertAlmostEqual(hist.iloc[0]["pipeline_qty"], 20.0)


class TestStageTotals(unittest.TestCase):
    def test_stage_4_7_sum_quantity_excludes_zero_lines(self) -> None:
        pipeline = pd.DataFrame(
            [
                {"Month": "2026-03", "Business Unit": "D100", "Current OSC Product Name": "224",
                 "Product Code": "224", "Stage": "4 - Quote", "Quantity": 2, "Probability": 0.6,
                 "Total Price": 100, "Factored Revenue": 60, "Factored Quantity": 1.2},
                {"Month": "2026-03", "Business Unit": "D100", "Current OSC Product Name": "224",
                 "Product Code": "224", "Stage": "5 - Negotiate", "Quantity": 7, "Probability": 0,
                 "Total Price": 0, "Factored Revenue": 0, "Factored Quantity": 0},
            ]
        )
        ref = pd.DataFrame(
            [{"business_unit_code": "D100", "salesforce_product_name": "224", "group_key": "224"}]
        )
        new = build_stage_4_7_monthly_totals(pipeline, ref, zero_line_policy=POLICY_EXCLUDE)
        old = build_stage_4_7_monthly_totals(pipeline, ref, zero_line_policy=POLICY_INCLUDE)
        self.assertAlmostEqual(float(new["sum_quantity"].iloc[0]), 2.0)
        self.assertAlmostEqual(float(old["sum_quantity"].iloc[0]), 9.0)
        for col in ("sum_total_price", "sum_factored_revenue", "sum_factored_quantity"):
            self.assertAlmostEqual(float(new[col].iloc[0]), float(old[col].iloc[0]))

    def test_missing_probability_column_keeps_every_line(self) -> None:
        # An export without a Probability column must not crash the loader; every
        # line counts (blank probability keeps the line), same as the old sums.
        pipeline = pd.DataFrame(
            [
                {"Month": "2026-03", "Business Unit": "D100", "Current OSC Product Name": "224",
                 "Product Code": "224", "Stage": "5 - Negotiate", "Quantity": 7,
                 "Total Price": 0, "Factored Revenue": 0, "Factored Quantity": 0},
            ]
        )
        ref = pd.DataFrame(
            [{"business_unit_code": "D100", "salesforce_product_name": "224", "group_key": "224"}]
        )
        out = build_stage_4_7_monthly_totals(pipeline, ref, zero_line_policy=POLICY_EXCLUDE)
        self.assertAlmostEqual(float(out["sum_quantity"].iloc[0]), 7.0)


class TestSummaryReport(unittest.TestCase):
    def test_prepare_numeric_zeroes_quantity_before_fill(self) -> None:
        from scripts.salesforce.build_pipeline_report import prepare_numeric

        df = pd.DataFrame(
            {
                "Quantity": [5, 6, 7],
                "Probability": [0, 0, 0],
                "Total Price": [0, None, 10],
            }
        )
        out = prepare_numeric(df.copy(), POLICY_EXCLUDE)
        # blank price keeps the line even though it is filled with 0 afterwards
        self.assertEqual(out["Quantity"].tolist(), [0.0, 6.0, 7.0])
        self.assertEqual(out["Total Price"].tolist(), [0.0, 0.0, 10.0])
        old = prepare_numeric(df.copy(), POLICY_INCLUDE)
        self.assertEqual(old["Quantity"].tolist(), [5.0, 6.0, 7.0])


class TestHazardClean(unittest.TestCase):
    def test_clean_snapshots_zeroes_quantity_keeps_row(self) -> None:
        from src.demand_forecast.salesforce_hazard.clean import clean_snapshots

        repo = Path(__file__).resolve().parents[1]
        config = repo / "config" / "salesforce_hazard_columns.yaml"
        raw = pd.DataFrame(
            {
                "Month": ["2026-10-01", "2026-10-01"],
                "Probability": [0, 0.4],
                "Total Price": [0, 0],
                "Quantity": [8, 3],
            }
        )
        new = clean_snapshots(raw, config, zero_line_policy=POLICY_EXCLUDE)
        old = clean_snapshots(raw, config, zero_line_policy=POLICY_INCLUDE)
        self.assertEqual(len(new), 2)
        self.assertEqual(new["quantity"].tolist(), [0.0, 3.0])
        self.assertEqual(old["quantity"].tolist(), [8.0, 3.0])
        self.assertEqual(new["zero_prob_zero_price"].tolist(), [True, False])


if __name__ == "__main__":
    unittest.main()
