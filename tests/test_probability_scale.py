"""Tests for the Salesforce Probability scale normalizer and its run gate."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

BASE = Path(__file__).resolve().parents[1]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from src.demand_forecast import probability_scale as ps  # noqa: E402
from src.demand_forecast.exog import normalize_probability_fraction  # noqa: E402


class TestNormalizeProbabilityFraction(unittest.TestCase):
    def test_fraction_scale_is_left_alone(self) -> None:
        values = pd.Series([0.1, 0.25, 0.35, 0.5, 0.9])
        result = normalize_probability_fraction(values)
        pd.testing.assert_series_equal(result, values, check_names=False)

    def test_full_probability_stays_one(self) -> None:
        """1.0 means 100% on the fraction scale and must not be divided."""
        values = pd.Series([0.1, 1.0])
        result = normalize_probability_fraction(values)
        self.assertEqual(list(result), [0.1, 1.0])

    def test_percent_scale_group_is_converted(self) -> None:
        values = pd.Series([10.0, 35.0, 100.0])
        result = normalize_probability_fraction(values)
        self.assertEqual(list(result), [0.1, 0.35, 1.0])

    def test_one_stray_value_does_not_rescale_a_clean_group(self) -> None:
        """Regression: the real 2022-10 D100 shape -- 2 bad rows in ~4000 good ones.

        Deciding the scale by the group maximum would divide the whole month by 100.
        """
        values = pd.Series([0.1, 0.25, 0.35, 0.5, 0.9, 1.09] + [0.25] * 200)
        result = normalize_probability_fraction(values)
        self.assertEqual(result.iloc[0], 0.1)
        # the stray 109% is capped to 100%, not rescaled with its month
        self.assertEqual(result.iloc[5], 1.0)

    def test_stray_values_are_capped_to_the_valid_range(self) -> None:
        """Real 2026 cases: a line keyed at 170% (4-000-0550 D100) and one at 251%."""
        values = pd.Series([1.7, 2.51, -0.2] + [0.25] * 200)
        result = normalize_probability_fraction(values)
        self.assertEqual(list(result.iloc[:3]), [1.0, 1.0, 0.0])
        self.assertEqual(result.iloc[3], 0.25)

    def test_scale_is_decided_per_group(self) -> None:
        """The June 2026 D100 case: one snapshot month on percent, its neighbours on fraction."""
        values = pd.Series([0.1, 0.35, 10.0, 35.0, 0.5])
        months = pd.Series(
            pd.to_datetime(["2026-05", "2026-05", "2026-06", "2026-06", "2026-07"])
        )
        result = normalize_probability_fraction(values, months)
        self.assertEqual(list(result), [0.1, 0.35, 0.1, 0.35, 0.5])

    def test_nan_rows_survive_and_do_not_set_the_scale(self) -> None:
        values = pd.Series([np.nan, 0.25, np.nan])
        result = normalize_probability_fraction(values)
        self.assertTrue(np.isnan(result.iloc[0]))
        self.assertEqual(result.iloc[1], 0.25)

    def test_all_missing_returns_without_error(self) -> None:
        values = pd.Series([None, None], dtype="object")
        result = normalize_probability_fraction(values)
        self.assertTrue(result.isna().all())

    def test_non_numeric_text_is_coerced(self) -> None:
        values = pd.Series(["0.35", "bogus"])
        result = normalize_probability_fraction(values)
        self.assertEqual(result.iloc[0], 0.35)
        self.assertTrue(np.isnan(result.iloc[1]))


def _frame(probabilities, months=None, bu="D100", source="Merged Salesforce Pipeline 2026.xlsx"):
    data = {"Probability": probabilities, "Business Unit": bu, "_source_file": source}
    if months is not None:
        data["snapshot_month"] = pd.to_datetime(months)
    return pd.DataFrame(data)


class TestAuditProbabilityScale(unittest.TestCase):
    def test_clean_fraction_frame_passes(self) -> None:
        report = ps.audit_probability_scale(_frame([0.1, 0.25, 1.0]))
        self.assertTrue(report.ok)
        self.assertEqual(report.rows_affected, 0)
        self.assertIn("PASS", report.gate_lines()[0])
        self.assertFalse(any(line.startswith("[GATE]") for line in report.gate_lines()))

    def test_percent_scale_is_flagged(self) -> None:
        report = ps.audit_probability_scale(_frame([10.0, 35.0, 0.5]))
        self.assertFalse(report.ok)
        self.assertEqual(len(report.blocking), 1)
        self.assertEqual(report.blocking[0].kind, "percent_scale")
        self.assertEqual(report.blocking[0].rows_off_scale, 2)

    def test_stray_values_are_advisory_not_blocking(self) -> None:
        """Two bad rows in a clean month must not stop a forecast run."""
        report = ps.audit_probability_scale(_frame([1.09, 1.5] + [0.25] * 200))
        self.assertTrue(report.ok)
        self.assertEqual(len(report.advisories), 1)
        self.assertEqual(report.advisories[0].kind, "stray_out_of_range")
        self.assertEqual(report.advisories[0].rows_off_scale, 2)
        self.assertIn("ADVISORY", "\n".join(report.gate_lines()))
        # a pass with advisories must not mark a run as a gate breach
        self.assertFalse(any(line.startswith("[GATE]") for line in report.gate_lines()))
        quiet = report.gate_lines(verbose=False)
        self.assertEqual(len(quiet), 1)
        self.assertIn("advisories=1", quiet[0])

    def test_blocking_finding_prints_gate_lines(self) -> None:
        report = ps.audit_probability_scale(_frame([10.0, 35.0, 0.5]))
        lines = report.gate_lines(verbose=False)
        self.assertTrue(lines[0].startswith("[GATE] probability_scale FAIL"))
        self.assertTrue(any(line.startswith("[GATE] probability_scale DETAIL") for line in lines))

    def test_negative_values_are_advisory(self) -> None:
        report = ps.audit_probability_scale(_frame([-0.5] + [0.25] * 200))
        self.assertTrue(report.ok)
        self.assertEqual(report.advisories[0].kind, "stray_out_of_range")

    def test_only_the_bad_group_is_flagged(self) -> None:
        frame = _frame(
            [0.1, 0.35, 10.0, 35.0, 0.5],
            months=["2026-05", "2026-05", "2026-06", "2026-06", "2026-07"],
        )
        report = ps.audit_probability_scale(frame)
        self.assertEqual(report.groups_checked, 3)
        self.assertEqual(len(report.blocking), 1)
        self.assertIn("2026-06", report.blocking[0].group)

    def test_missing_column_or_empty_frame_is_a_pass(self) -> None:
        self.assertTrue(ps.audit_probability_scale(pd.DataFrame()).ok)
        self.assertTrue(ps.audit_probability_scale(None).ok)
        self.assertTrue(ps.audit_probability_scale(pd.DataFrame({"Quantity": [1]})).ok)

    def test_total_line_is_dpc_compatible(self) -> None:
        report = ps.audit_probability_scale(_frame([10.0]))
        self.assertEqual(report.total_line(), "==== TOTAL: 0/1 passed; 1 failed ====")


class TestEnforceProbabilityScale(unittest.TestCase):
    def test_fail_policy_stops_the_run(self) -> None:
        with self.assertRaises(ps.ProbabilityScaleError) as ctx:
            ps.enforce_probability_scale(_frame([10.0, 35.0]), policy=ps.POLICY_FAIL)
        message = str(ctx.exception)
        self.assertIn("not on the expected 0-1 fraction scale", message)
        self.assertIn("check_probability_scale", message)
        self.assertIn("Start the forecast run again", message)

    def test_warn_policy_continues(self) -> None:
        report = ps.enforce_probability_scale(_frame([10.0]), policy=ps.POLICY_WARN)
        self.assertFalse(report.ok)

    def test_advisory_only_frame_does_not_stop_the_run(self) -> None:
        report = ps.enforce_probability_scale(
            _frame([1.09] + [0.25] * 200), policy=ps.POLICY_FAIL
        )
        self.assertTrue(report.ok)
        self.assertEqual(len(report.advisories), 1)

    def test_off_policy_skips_entirely(self) -> None:
        report = ps.enforce_probability_scale(_frame([10.0]), policy=ps.POLICY_OFF)
        self.assertTrue(report.ok)
        self.assertEqual(report.groups_checked, 0)

    def test_clean_frame_does_not_raise_under_fail_policy(self) -> None:
        report = ps.enforce_probability_scale(_frame([0.1, 0.9]), policy=ps.POLICY_FAIL)
        self.assertTrue(report.ok)

    def test_unknown_policy_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            ps.enforce_probability_scale(_frame([0.1]), policy="sometimes")


if __name__ == "__main__":
    unittest.main()
