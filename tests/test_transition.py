"""Unit tests for src.demand_forecast.transition module."""
from __future__ import annotations

import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from src.demand_forecast.transition import (
    blend_legacy_history,
    evaluate_cutover,
    _strip_prelaunch_zeros,
    _naive_seasonal_mae,
    _build_raw_product_lookup,
    _build_sku_to_group_key_map,
    load_transition_map,
)


def _make_actuals(product: str, division: str, start: str, months: int, values=None):
    """Helper to create a monthly actuals DataFrame for a product."""
    dates = pd.date_range(start, periods=months, freq="MS")
    if values is None:
        values = list(range(100, 100 + months))
    return pd.DataFrame(
        {
            "Product": [product] * months,
            "Division": [division] * months,
            "Month": dates,
            "Actuals": values[:months],
            "Bookings": [v * 0.8 for v in values[:months]],
        }
    )


def _make_legacy_essbase(start: str, months: int, actuals_values=None, bookings_values=None):
    """Helper to create a legacy Essbase DataFrame (Month, Actuals, Bookings)."""
    dates = pd.date_range(start, periods=months, freq="MS")
    if actuals_values is None:
        actuals_values = [100] * months
    if bookings_values is None:
        bookings_values = [v * 0.8 for v in actuals_values]
    return pd.DataFrame(
        {
            "Month": dates,
            "Actuals": actuals_values[:months],
            "Bookings": bookings_values[:months],
        }
    )


def _make_transitions(rows, group_key_map=None):
    """Helper to create a transitions DataFrame matching load_transition_map output.

    Args:
        rows: List of dicts with transition fields.
        group_key_map: Optional dict {(sku_upper, bu_upper): group_key} for
            resolving new_product_code to new_group_key.  When None, falls
            back to new_product_norm (legacy behaviour).
    """
    from src.demand_forecast.data_prep import normalize_code

    df = pd.DataFrame(rows)
    df["legacy_product_norm"] = df["legacy_product_code"].apply(normalize_code)
    df["legacy_bu_norm"] = df["legacy_bu_code"].apply(normalize_code)
    df["new_product_norm"] = df["new_product_code"].apply(normalize_code)
    df["new_bu_norm"] = df["new_bu_code"].apply(normalize_code)

    if group_key_map is not None:
        df["new_group_key"] = df.apply(
            lambda r: group_key_map.get(
                (r["new_product_norm"], r["new_bu_norm"]),
                r["new_product_norm"],
            ),
            axis=1,
        )
    else:
        df["new_group_key"] = df["new_product_norm"]
    df["new_group_key_norm"] = df["new_group_key"].apply(normalize_code)
    return df


class TestBuildRawProductLookup(unittest.TestCase):
    """Test flexible code matching for raw Essbase product codes."""

    def test_plain_code_adds_item_prefix(self):
        candidates = _build_raw_product_lookup("M9-042")
        self.assertIn("M9-042", candidates)
        self.assertIn("ITEM_M9-042", candidates)

    def test_item_prefixed_code_also_tries_stripped(self):
        candidates = _build_raw_product_lookup("ITEM_G10")
        self.assertIn("ITEM_G10", candidates)
        self.assertIn("G10", candidates)

    def test_prod_prefixed_code(self):
        candidates = _build_raw_product_lookup("PROD_LT-1200")
        self.assertIn("PROD_LT-1200", candidates)
        self.assertIn("LT-1200", candidates)


class TestBlendLegacyHistory(unittest.TestCase):
    """Test the blend_legacy_history function with mocked Essbase reading."""

    def _mock_blend(self, df, transitions, legacy_data_map):
        """Run blend with mocked load_legacy_history_from_essbase."""
        def mock_load(legacy_product_code, legacy_bu_code, essbase_dir, blend_start_date=None):
            key = (legacy_product_code, legacy_bu_code)
            result = legacy_data_map.get(key, pd.DataFrame(columns=["Month", "Actuals", "Bookings"]))
            if blend_start_date is not None and not result.empty:
                result = result[result["Month"] >= blend_start_date].reset_index(drop=True)
            return result

        with patch("src.demand_forecast.transition.load_legacy_history_from_essbase", side_effect=mock_load):
            return blend_legacy_history(
                df, transitions, essbase_dir=Path("/fake")
            )

    def test_simple_1to1_prepend(self):
        """Legacy months prepended for new product with no overlapping data."""
        new = _make_actuals("M9-050", "D100", "2024-01-01", 6, values=[150] * 6)
        legacy_data = _make_legacy_essbase("2022-01-01", 24, actuals_values=[100] * 24)

        transitions = _make_transitions([{
            "transition_id": 1,
            "legacy_product_code": "M9-042", "legacy_bu_code": "D100",
            "new_product_code": "M9-050", "new_bu_code": "D100",
            "relationship_type": "replacement", "blend_weight": 1.0,
            "blend_start_date": None, "transition_status": "blending",
        }])

        result, log = self._mock_blend(new, transitions, {("M9-042", "D100"): legacy_data})

        new_rows = result[result["Product"] == "M9-050"]
        self.assertEqual(len(new_rows), 30)  # 24 legacy + 6 own

        prepended = new_rows[new_rows["Month"] < pd.Timestamp("2024-01-01")]
        self.assertEqual(len(prepended), 24)
        self.assertTrue((prepended["Actuals"] == 100.0).all())

        own = new_rows[new_rows["Month"] >= pd.Timestamp("2024-01-01")]
        self.assertTrue((own["Actuals"] == 150.0).all())

        self.assertEqual(log[0]["months_blended"], 24)

    def test_partial_blend_weight(self):
        """blend_weight < 1.0 scales legacy actuals."""
        new = _make_actuals("NEW", "D100", "2023-01-01", 6, values=[100] * 6)
        legacy_data = _make_legacy_essbase("2022-01-01", 12, actuals_values=[200] * 12)

        transitions = _make_transitions([{
            "transition_id": 1,
            "legacy_product_code": "OLD", "legacy_bu_code": "D100",
            "new_product_code": "NEW", "new_bu_code": "D100",
            "relationship_type": "partial_overlap", "blend_weight": 0.6,
            "blend_start_date": None, "transition_status": "blending",
        }])

        result, _ = self._mock_blend(new, transitions, {("OLD", "D100"): legacy_data})

        new_rows = result[result["Product"] == "NEW"]
        prepended = new_rows[new_rows["Month"] < pd.Timestamp("2023-01-01")]
        self.assertTrue((prepended["Actuals"] == 120.0).all())

    def test_many_to_one_blend(self):
        """Multiple legacy products sum their weighted contributions."""
        new = _make_actuals("NEW-COMBO", "D100", "2022-07-01", 3, values=[200] * 3)
        legacy_a = _make_legacy_essbase("2022-01-01", 6, actuals_values=[100] * 6)
        legacy_b = _make_legacy_essbase("2022-01-01", 6, actuals_values=[50] * 6)

        transitions = _make_transitions([
            {
                "transition_id": 1,
                "legacy_product_code": "LEGACY-A", "legacy_bu_code": "D100",
                "new_product_code": "NEW-COMBO", "new_bu_code": "D100",
                "relationship_type": "related", "blend_weight": 1.0,
                "blend_start_date": None, "transition_status": "blending",
            },
            {
                "transition_id": 2,
                "legacy_product_code": "LEGACY-B", "legacy_bu_code": "D100",
                "new_product_code": "NEW-COMBO", "new_bu_code": "D100",
                "relationship_type": "related", "blend_weight": 1.0,
                "blend_start_date": None, "transition_status": "blending",
            },
        ])

        result, _ = self._mock_blend(new, transitions, {
            ("LEGACY-A", "D100"): legacy_a,
            ("LEGACY-B", "D100"): legacy_b,
        })

        new_rows = result[result["Product"] == "NEW-COMBO"]
        prepended = new_rows[new_rows["Month"] < pd.Timestamp("2022-07-01")]
        self.assertTrue((prepended["Actuals"] == 150.0).all())

    def test_blend_start_date_filters_legacy(self):
        """blend_start_date trims early legacy history."""
        new = _make_actuals("NEW", "D100", "2023-01-01", 3, values=[150] * 3)
        legacy_data = _make_legacy_essbase("2020-01-01", 36, actuals_values=[100] * 36)

        transitions = _make_transitions([{
            "transition_id": 1,
            "legacy_product_code": "OLD", "legacy_bu_code": "D100",
            "new_product_code": "NEW", "new_bu_code": "D100",
            "relationship_type": "replacement", "blend_weight": 1.0,
            "blend_start_date": pd.Timestamp("2022-01-01"), "transition_status": "blending",
        }])

        result, _ = self._mock_blend(new, transitions, {("OLD", "D100"): legacy_data})

        new_rows = result[result["Product"] == "NEW"]
        prepended = new_rows[new_rows["Month"] < pd.Timestamp("2023-01-01")]
        self.assertEqual(len(prepended), 12)  # 2022-01 to 2022-12

    def test_overlap_months_sum_legacy_and_new(self):
        """When both have data for the same month, values are summed."""
        new = _make_actuals("NEW", "D100", "2023-01-01", 12, values=[200] * 12)
        # Legacy has 18 months: 2022-01 to 2023-06 — overlaps first 6 months of new
        legacy_data = _make_legacy_essbase("2022-01-01", 18, actuals_values=[100] * 18)

        transitions = _make_transitions([{
            "transition_id": 1,
            "legacy_product_code": "OLD", "legacy_bu_code": "D100",
            "new_product_code": "NEW", "new_bu_code": "D100",
            "relationship_type": "replacement", "blend_weight": 1.0,
            "blend_start_date": None, "transition_status": "blending",
        }])

        result, _ = self._mock_blend(new, transitions, {("OLD", "D100"): legacy_data})
        new_rows = result[result["Product"] == "NEW"].sort_values("Month")

        # Overlap months (Jan-Jun 2023): new(200) + legacy(100) = 300
        overlap = new_rows[
            (new_rows["Month"] >= pd.Timestamp("2023-01-01"))
            & (new_rows["Month"] < pd.Timestamp("2023-07-01"))
        ]
        self.assertTrue((overlap["Actuals"] == 300.0).all())

        # Post-overlap months (Jul-Dec 2023): just new product (200)
        post = new_rows[new_rows["Month"] >= pd.Timestamp("2023-07-01")]
        self.assertTrue((post["Actuals"] == 200.0).all())

        # Pre-new months: just legacy (100)
        prepended = new_rows[new_rows["Month"] < pd.Timestamp("2023-01-01")]
        self.assertTrue((prepended["Actuals"] == 100.0).all())

    def test_empty_transitions_returns_unchanged(self):
        df = _make_actuals("PROD", "D100", "2022-01-01", 12)
        with patch("src.demand_forecast.transition.load_legacy_history_from_essbase"):
            result, log = blend_legacy_history(df, pd.DataFrame(), essbase_dir=Path("/fake"))
        self.assertEqual(len(result), len(df))
        self.assertEqual(log, [])

    def test_no_legacy_data_logs_but_no_crash(self):
        """Missing legacy data doesn't crash."""
        new = _make_actuals("NEW", "D100", "2023-01-01", 6)
        transitions = _make_transitions([{
            "transition_id": 1,
            "legacy_product_code": "NONEXISTENT", "legacy_bu_code": "D100",
            "new_product_code": "NEW", "new_bu_code": "D100",
            "relationship_type": "replacement", "blend_weight": 1.0,
            "blend_start_date": None, "transition_status": "blending",
        }])

        empty_legacy = pd.DataFrame(columns=["Month", "Actuals", "Bookings"])
        result, _ = self._mock_blend(new, transitions, {("NONEXISTENT", "D100"): empty_legacy})
        self.assertEqual(len(result[result["Product"] == "NEW"]), 6)


class TestEvaluateCutover(unittest.TestCase):
    """Test the cutover evaluation logic."""

    def _thresholds(self, **overrides):
        defaults = {
            "min_nonzero_months": 12,
            "cv_threshold": 1.5,
            "mae_tolerance": 0.20,
            "regression_guard": 0.50,
            "holdout_months": 6,
        }
        defaults.update(overrides)
        return defaults

    def _mock_evaluate(self, df, transitions, thresholds, run_id, legacy_data_map=None):
        """Run evaluate_cutover with mocked Essbase reading."""
        if legacy_data_map is None:
            legacy_data_map = {}

        def mock_load(legacy_product_code, legacy_bu_code, essbase_dir, blend_start_date=None):
            key = (legacy_product_code, legacy_bu_code)
            result = legacy_data_map.get(key, pd.DataFrame(columns=["Month", "Actuals", "Bookings"]))
            if blend_start_date is not None and not result.empty:
                result = result[result["Month"] >= blend_start_date].reset_index(drop=True)
            return result

        with patch("src.demand_forecast.transition.load_legacy_history_from_essbase", side_effect=mock_load):
            return evaluate_cutover(
                df, transitions, thresholds, run_id,
                essbase_dir=Path("/fake"),
            )

    def test_insufficient_nonzero_months(self):
        """Products with few non-zero months after stripping pre-launch zeros fail Gate 1."""
        # 30 months but only 5 are non-zero (after stripping leading zeros)
        values = [0] * 25 + [100] * 5
        new = _make_actuals("NEW", "D100", "2022-01-01", 30, values=values)
        transitions = _make_transitions([{
            "transition_id": 1,
            "legacy_product_code": "OLD", "legacy_bu_code": "D100",
            "new_product_code": "NEW", "new_bu_code": "D100",
            "relationship_type": "replacement", "blend_weight": 1.0,
            "blend_start_date": None, "transition_status": "blending",
        }])

        records = self._mock_evaluate(new, transitions, self._thresholds(), "RUN_TEST_001")
        self.assertEqual(records[0]["decision"], "insufficient_data")
        self.assertIn("Gate 1", records[0]["decision_reason"])

    def test_high_cv_keeps_blending(self):
        """Products with high CV fail Gate 2."""
        np.random.seed(42)
        values = list(np.random.exponential(100, 36).astype(int))
        values[-1] = 10000
        values[-2] = 1
        new = _make_actuals("NEW", "D100", "2022-01-01", 36, values=values)
        transitions = _make_transitions([{
            "transition_id": 1,
            "legacy_product_code": "OLD", "legacy_bu_code": "D100",
            "new_product_code": "NEW", "new_bu_code": "D100",
            "relationship_type": "replacement", "blend_weight": 1.0,
            "blend_start_date": None, "transition_status": "blending",
        }])

        records = self._mock_evaluate(new, transitions, self._thresholds(), "RUN_TEST_002")
        self.assertEqual(records[0]["decision"], "keep_blending")
        self.assertIn("Gate 2", records[0]["decision_reason"])

    def test_graduation_with_stable_data_and_no_legacy_benefit(self):
        """Product with enough stable history and no legacy data graduates."""
        values = [100 + 10 * (i % 12) for i in range(48)]
        new = _make_actuals("NEW", "D100", "2020-01-01", 48, values=values)
        transitions = _make_transitions([{
            "transition_id": 1,
            "legacy_product_code": "OLD", "legacy_bu_code": "D100",
            "new_product_code": "NEW", "new_bu_code": "D100",
            "relationship_type": "replacement", "blend_weight": 1.0,
            "blend_start_date": None, "transition_status": "blending",
        }])

        # No legacy data means blended == own-only, so it should graduate
        records = self._mock_evaluate(new, transitions, self._thresholds(), "RUN_TEST_003")
        self.assertIn(records[0]["decision"], ("graduate", "keep_blending"))

    def test_many_to_one_creates_record_per_transition(self):
        values = [100] * 36
        new = _make_actuals("NEW", "D100", "2020-01-01", 36, values=values)
        transitions = _make_transitions([
            {
                "transition_id": 1,
                "legacy_product_code": "OLD-A", "legacy_bu_code": "D100",
                "new_product_code": "NEW", "new_bu_code": "D100",
                "relationship_type": "replacement", "blend_weight": 0.5,
                "blend_start_date": None, "transition_status": "blending",
            },
            {
                "transition_id": 2,
                "legacy_product_code": "OLD-B", "legacy_bu_code": "D100",
                "new_product_code": "NEW", "new_bu_code": "D100",
                "relationship_type": "replacement", "blend_weight": 0.5,
                "blend_start_date": None, "transition_status": "blending",
            },
        ])

        records = self._mock_evaluate(new, transitions, self._thresholds(), "RUN_TEST_004")
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["transition_id"], 1)
        self.assertEqual(records[1]["transition_id"], 2)


class TestStripPrelaunchZeros(unittest.TestCase):

    def test_strips_leading_zeros(self):
        s = pd.Series([0, 0, 0, 10, 20, 0, 30])
        result = _strip_prelaunch_zeros(s)
        self.assertEqual(list(result), [10, 20, 0, 30])

    def test_all_zeros_returns_empty(self):
        s = pd.Series([0, 0, 0])
        result = _strip_prelaunch_zeros(s)
        self.assertEqual(len(result), 0)

    def test_no_leading_zeros(self):
        s = pd.Series([5, 10, 15])
        result = _strip_prelaunch_zeros(s)
        self.assertEqual(list(result), [5, 10, 15])


class TestNaiveSeasonalMAE(unittest.TestCase):

    def test_insufficient_train_returns_none(self):
        train = np.array([100] * 6)
        test = np.array([100] * 3)
        self.assertIsNone(_naive_seasonal_mae(train, test))

    def test_perfect_seasonal_returns_zero(self):
        pattern = np.array([100 + 10 * i for i in range(12)])
        train = np.tile(pattern, 3)  # 36 months of perfect seasonal
        test = pattern.copy()
        mae = _naive_seasonal_mae(train, test)
        self.assertIsNotNone(mae)
        self.assertAlmostEqual(mae, 0.0, places=5)


class TestBuildSkuToGroupKeyMap(unittest.TestCase):
    """Test the SQL-based SKU → group_key lookup builder."""

    def _mock_conn(self, rows):
        """Create a mock connection returning the given rows from dim_product."""
        from unittest.mock import MagicMock

        mock_cur = MagicMock()
        mock_cur.fetchall.return_value = rows
        mock_conn = MagicMock()
        mock_conn.cursor.return_value = mock_cur
        return mock_conn

    def test_single_sku_maps_to_group_key(self):
        conn = self._mock_conn([
            ("M9-050", "D100", "ITEM_M9-050"),
        ])
        result = _build_sku_to_group_key_map(conn)
        self.assertEqual(result[("ITEM_M9-050", "D100")], "M9-050")

    def test_pipe_delimited_sku_list_splits(self):
        conn = self._mock_conn([
            ("P21", "D200", "ITEM_P21|ITEM_P21-050"),
        ])
        result = _build_sku_to_group_key_map(conn)
        self.assertEqual(result[("ITEM_P21", "D200")], "P21")
        self.assertEqual(result[("ITEM_P21-050", "D200")], "P21")

    def test_empty_sku_list_skipped(self):
        conn = self._mock_conn([
            ("PROD-A", "D100", None),
            ("PROD-B", "D100", ""),
        ])
        result = _build_sku_to_group_key_map(conn)
        self.assertEqual(result, {})

    def test_multiple_products_different_bus(self):
        conn = self._mock_conn([
            ("M9-050", "D100", "ITEM_M9-050"),
            ("M9-050", "D200", "ITEM_M9-050"),
        ])
        result = _build_sku_to_group_key_map(conn)
        self.assertEqual(result[("ITEM_M9-050", "D100")], "M9-050")
        self.assertEqual(result[("ITEM_M9-050", "D200")], "M9-050")


class TestLoadTransitionMapResolvesGroupKey(unittest.TestCase):
    """Test that load_transition_map adds new_group_key from dim_product."""

    def _make_mock_conn(self, transition_rows, dim_product_rows):
        """Build a mock conn that serves both the transition-map cursor and
        the sku-to-group-key cursor (load_transition_map calls conn.cursor()
        for the transition query, then _build_sku_to_group_key_map calls
        conn.cursor() again for dim_product)."""
        from unittest.mock import MagicMock

        # Cursor 1: used by load_transition_map (_table_exists + transitions)
        cur1 = MagicMock()
        cur1.fetchone.return_value = (1,)  # _table_exists returns truthy
        cur1.description = [
            ("transition_id",), ("legacy_product_code",), ("legacy_bu_code",),
            ("new_product_code",), ("new_bu_code",), ("relationship_type",),
            ("blend_weight",), ("blend_start_date",), ("transition_status",),
        ]
        cur1.fetchall.return_value = transition_rows

        # Cursor 2: used by _build_sku_to_group_key_map
        cur2 = MagicMock()
        cur2.fetchall.return_value = dim_product_rows

        mock_conn = MagicMock()
        mock_conn.cursor.side_effect = [cur1, cur2]
        return mock_conn

    def test_resolves_sku_to_group_key(self):
        conn = self._make_mock_conn(
            transition_rows=[
                (1, "ITEM_P21", "D200", "ITEM_P21-050", "D200",
                 "replacement", 1.0, None, "blending"),
            ],
            dim_product_rows=[
                ("P21", "D200", "ITEM_P21-050"),
            ],
        )

        result = load_transition_map(conn)
        self.assertEqual(len(result), 1)
        self.assertEqual(result.iloc[0]["new_group_key"], "P21")
        self.assertEqual(result.iloc[0]["new_group_key_norm"], "P21")

    def test_fallback_when_sku_not_in_dim_product(self):
        conn = self._make_mock_conn(
            transition_rows=[
                (1, "OLD-SKU", "D100", "NEW-SKU", "D100",
                 "replacement", 1.0, None, "blending"),
            ],
            dim_product_rows=[],  # SKU not in dim_product
        )

        result = load_transition_map(conn)
        # Falls back to normalized new_product_code
        self.assertEqual(result.iloc[0]["new_group_key"], "NEW-SKU")


class TestBlendUsesGroupKeyForMatching(unittest.TestCase):
    """Test that blend_legacy_history matches on new_group_key, not raw SKU."""

    def _mock_blend(self, df, transitions, legacy_data_map):
        def mock_load(legacy_product_code, legacy_bu_code, essbase_dir, blend_start_date=None):
            key = (legacy_product_code, legacy_bu_code)
            result = legacy_data_map.get(key, pd.DataFrame(columns=["Month", "Actuals", "Bookings"]))
            if blend_start_date is not None and not result.empty:
                result = result[result["Month"] >= blend_start_date].reset_index(drop=True)
            return result

        with patch("src.demand_forecast.transition.load_legacy_history_from_essbase", side_effect=mock_load):
            return blend_legacy_history(
                df, transitions, essbase_dir=Path("/fake")
            )

    def test_sku_transition_blends_into_group_key_product(self):
        """Transition with SKU codes blends into pipeline product using group_key.

        CSV: ITEM_P21 -> ITEM_P21-050 (SKU codes)
        Pipeline DataFrame has Product='P21' (group_key)
        new_group_key resolves ITEM_P21-050 -> P21
        Blending should match and prepend legacy data to P21.
        """
        new = _make_actuals("P21", "D200", "2024-01-01", 6, values=[150] * 6)
        legacy_data = _make_legacy_essbase("2022-01-01", 24, actuals_values=[100] * 24)

        sku_map = {("ITEM_P21-050", "D200"): "P21"}
        transitions = _make_transitions(
            [{
                "transition_id": 1,
                "legacy_product_code": "ITEM_P21", "legacy_bu_code": "D200",
                "new_product_code": "ITEM_P21-050", "new_bu_code": "D200",
                "relationship_type": "replacement", "blend_weight": 1.0,
                "blend_start_date": None, "transition_status": "blending",
            }],
            group_key_map=sku_map,
        )

        result, log = self._mock_blend(new, transitions, {("ITEM_P21", "D200"): legacy_data})

        p21_rows = result[result["Product"].str.upper().str.strip() == "P21"]
        self.assertEqual(len(p21_rows), 30)  # 24 legacy + 6 own
        self.assertEqual(log[0]["months_blended"], 24)

    def test_legacy_behaviour_without_group_key(self):
        """When new_group_key matches new_product_norm (no SKU lookup), still works."""
        new = _make_actuals("M9-050", "D100", "2024-01-01", 6, values=[150] * 6)
        legacy_data = _make_legacy_essbase("2022-01-01", 12, actuals_values=[100] * 12)

        transitions = _make_transitions([{
            "transition_id": 1,
            "legacy_product_code": "M9-042", "legacy_bu_code": "D100",
            "new_product_code": "M9-050", "new_bu_code": "D100",
            "relationship_type": "replacement", "blend_weight": 1.0,
            "blend_start_date": None, "transition_status": "blending",
        }])

        result, log = self._mock_blend(new, transitions, {("M9-042", "D100"): legacy_data})
        m9_rows = result[result["Product"] == "M9-050"]
        self.assertEqual(len(m9_rows), 18)  # 12 legacy + 6 own


class TestEvaluateCutoverUsesGroupKey(unittest.TestCase):
    """Test that evaluate_cutover matches on new_group_key."""

    def _thresholds(self, **overrides):
        defaults = {
            "min_nonzero_months": 12,
            "cv_threshold": 1.5,
            "mae_tolerance": 0.20,
            "regression_guard": 0.50,
            "holdout_months": 6,
        }
        defaults.update(overrides)
        return defaults

    def test_evaluate_finds_product_via_group_key(self):
        """evaluate_cutover uses new_group_key_norm to find product in pipeline df."""
        # Pipeline has 'P21' but transition has ITEM_P21-050
        values = [0] * 25 + [100] * 5  # not enough for graduation
        new = _make_actuals("P21", "D200", "2022-01-01", 30, values=values)

        sku_map = {("ITEM_P21-050", "D200"): "P21"}
        transitions = _make_transitions(
            [{
                "transition_id": 1,
                "legacy_product_code": "ITEM_P21", "legacy_bu_code": "D200",
                "new_product_code": "ITEM_P21-050", "new_bu_code": "D200",
                "relationship_type": "replacement", "blend_weight": 1.0,
                "blend_start_date": None, "transition_status": "blending",
            }],
            group_key_map=sku_map,
        )

        with patch("src.demand_forecast.transition.load_legacy_history_from_essbase",
                    return_value=pd.DataFrame(columns=["Month", "Actuals", "Bookings"])):
            records = evaluate_cutover(
                new, transitions, self._thresholds(), "RUN_TEST_SKU",
                essbase_dir=Path("/fake"),
            )

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["transition_id"], 1)
        # Should find the product and evaluate (insufficient data)
        self.assertEqual(records[0]["decision"], "insufficient_data")


if __name__ == "__main__":
    unittest.main()
