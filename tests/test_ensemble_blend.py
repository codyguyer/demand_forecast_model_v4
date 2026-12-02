"""Ensemble-blend stage: only the published row changes, and stitched history is what counts."""

import unittest

import numpy as np
import pandas as pd

from scripts.forecast import run_ensemble_blend as stage
from src.demand_forecast import ensemble_blend as eb

CUTOFF = pd.Timestamp("2026-06-01")
MONTHS = pd.date_range("2022-01-01", CUTOFF, freq="MS")
FC_MONTHS = pd.date_range("2026-07-01", periods=12, freq="MS")


def _actuals(n=30, seed=0, extra=None):
    rng = np.random.default_rng(seed)
    rows = []
    for i in range(n):
        level = 20 + 5 * i
        for m in MONTHS:
            rows.append({"Product": f"P{i}", "Division": ["D100", "D200", "D300"][i % 3], "Month": m,
                         "Actuals": float(rng.poisson(level)), "Bookings": float(rng.poisson(level))})
    df = pd.DataFrame(rows)
    if extra is not None:
        df = pd.concat([df, extra], ignore_index=True)
    return df


def _library(products):
    rows = []
    for prod, bu, kinds in products:
        for m in FC_MONTHS:
            for model_type, rec, val in kinds:
                rows.append({"product_id": prod, "bu_id": bu, "forecast_month": m.strftime("%m/%d/%Y"),
                             "forecast_value": val, "model_type": model_type, "recommended_model": rec})
    return pd.DataFrame(rows)


class TestEnsembleStage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.actuals = _actuals()
        cls.lib = _library([
            ("P0", "D100", [("BLEND", False, 100.0), ("ETS", True, 50.0)]),   # blend published, ETS recommended
            ("P1", "D200", [("ETS", True, 40.0)]),                             # single recommended model
            ("GHOST", "D100", [("BLEND", True, 7.0)]),                        # no history at all
        ])
        cls.new, cls.audit, cls.summary = stage.apply_ensemble(cls.lib, cls.actuals, seeds=1)

    def test_shape_and_non_published_rows_untouched(self):
        self.assertEqual(len(self.new), len(self.lib))
        self.assertListEqual(list(self.new.columns), list(self.lib.columns))
        ets_p0 = (self.lib.product_id == "P0") & (self.lib.model_type == "ETS")
        np.testing.assert_array_equal(self.new.loc[ets_p0, "forecast_value"], self.lib.loc[ets_p0, "forecast_value"])

    def test_published_row_is_mean_of_three_components(self):
        a = self.audit[self.audit.product_id == "P0"]
        self.assertTrue((a.model_type == "BLEND").all())
        self.assertTrue((a.n_components == 3).all())
        expected = (a.published_raw + a.pooled + a.simple) / 3
        np.testing.assert_allclose(a.published_value, expected, rtol=1e-9)
        blend_p0 = (self.new.product_id == "P0") & (self.new.model_type == "BLEND")
        np.testing.assert_allclose(self.new.loc[blend_p0, "forecast_value"].values, a.published_value.values, rtol=1e-9)
        # P0 runs ~20/month: the 100 published must be pulled well down
        self.assertLess(a.published_value.mean(), 60)

    def test_single_model_series_is_blended_too(self):
        a = self.audit[self.audit.product_id == "P1"]
        self.assertEqual(len(a), 12)
        self.assertTrue((a.n_components == 3).all())

    def test_series_without_history_keeps_published_value(self):
        ghost = self.new[self.new.product_id == "GHOST"]
        np.testing.assert_array_equal(ghost.forecast_value.values, np.full(12, 7.0))
        self.assertEqual(self.summary["rows_unchanged"], 12)

    def test_history_must_end_at_cutoff(self):
        with self.assertRaises(ValueError):
            stage.apply_ensemble(self.lib, self.actuals[self.actuals.Month < "2026-04-01"], seeds=1)

    def test_unclosed_cutoff_month_is_refused(self):
        a = self.actuals.copy()
        a.loc[a.Month == CUTOFF, "Actuals"] = 0.0
        with self.assertRaises(ValueError):
            stage.apply_ensemble(self.lib, a, seeds=1)

    def test_deterministic(self):
        again, _, _ = stage.apply_ensemble(self.lib, self.actuals, seeds=1)
        np.testing.assert_allclose(again.forecast_value.values, self.new.forecast_value.values, rtol=0, atol=0)


class TestStitchedHistoryMatters(unittest.TestCase):
    """A successor product (228 replacing 224) must be handed the stitched history."""

    def _successor(self, stitched: bool) -> pd.DataFrame:
        rng = np.random.default_rng(5)
        rows = []
        for m in MONTHS:
            own = m >= pd.Timestamp("2026-05-01")          # two months of own sales
            val = float(rng.poisson(300)) if (own or stitched) else np.nan
            rows.append({"Product": "228", "Division": "D100", "Month": m, "Actuals": val, "Bookings": val})
        return pd.DataFrame(rows)

    def test_stitched_successor_gets_full_blend_at_legacy_level(self):
        lib = _library([("228", "D100", [("BLEND", True, 300.0)])])
        out = {}
        for stitched in (True, False):
            _, audit, _ = stage.apply_ensemble(lib, _actuals(extra=self._successor(stitched)), seeds=1)
            out[stitched] = audit
        self.assertGreaterEqual(out[True].hist_months.min(), 48)
        self.assertLessEqual(out[False].hist_months.max(), 2)
        self.assertTrue((out[True].n_components == 3).all())
        # with stitched history every component sits near the 300/month legacy level
        self.assertTrue(((out[True].pooled > 200) & (out[True].pooled < 400)).all())
        self.assertTrue(((out[True].published_value > 240) & (out[True].published_value < 360)).all())


class TestPublishedRowSelection(unittest.TestCase):
    """Must match vw_forecast_upload_monthly ranked_in_run."""

    def _lib(self, rows):
        return pd.DataFrame([
            {"product_id": "A", "bu_id": "D100", "forecast_month": "07/01/2026", "forecast_value": 1.0,
             "model_type": mt, "recommended_model": rec, **extra}
            for mt, rec, extra in rows
        ])

    def test_blend_beats_recommended(self):
        lib = self._lib([("ETS", True, {}), ("BLEND", False, {})])
        self.assertListEqual(list(stage.published_mask(lib)), [False, True])

    def test_blend_matched_by_substring(self):
        lib = self._lib([("SARIMA", True, {}), ("BLENDED_SOFTMAX", False, {})])
        self.assertListEqual(list(stage.published_mask(lib)), [False, True])

    def test_single_unflagged_row_is_published(self):
        lib = self._lib([("ETS", False, {})])
        self.assertListEqual(list(stage.published_mask(lib)), [True])

    def test_two_unflagged_rows_tie_break_on_model_type(self):
        lib = self._lib([("SBA", False, {}), ("ETS", False, {})])
        self.assertListEqual(list(stage.published_mask(lib)), [False, True])

    def test_source_row_number_breaks_ties_descending(self):
        lib = self._lib([("ETS", True, {"source_row_number": 1}), ("SBA", True, {"source_row_number": 9})])
        self.assertListEqual(list(stage.published_mask(lib)), [False, True])

    def test_exactly_one_row_per_month(self):
        lib = pd.concat([self._lib([("ETS", True, {}), ("BLEND", True, {}), ("SBA", False, {})])] * 1)
        self.assertEqual(int(stage.published_mask(lib).sum()), 1)


class TestGuards(unittest.TestCase):
    def test_long_horizon_library_is_refused_unless_kept(self):
        actuals = _actuals()
        rows = [{"product_id": "P0", "bu_id": "D100", "forecast_month": m.strftime("%m/%d/%Y"), "forecast_value": 20.0,
                 "model_type": "BLEND", "recommended_model": True}
                for m in pd.date_range("2026-07-01", periods=24, freq="MS")]
        lib = pd.DataFrame(rows)
        with self.assertRaises(ValueError):
            stage.apply_ensemble(lib, actuals, seeds=1)
        new, audit, _ = stage.apply_ensemble(lib, actuals, seeds=1, long_horizon="keep")
        np.testing.assert_array_equal(new.forecast_value.values[12:], np.full(12, 20.0))
        self.assertTrue((audit.n_components.values[:12] == 3).all())

    def test_partially_loaded_cutoff_month_is_refused(self):
        a = _actuals()
        keep = a.Product.isin([f"P{i}" for i in range(8)])            # 8 of 30 series loaded
        a.loc[(a.Month == CUTOFF) & ~keep, "Actuals"] = 0.0
        lib = _library([("P0", "D100", [("BLEND", True, 20.0)])])
        with self.assertRaises(ValueError):
            stage.apply_ensemble(lib, a, seeds=1)

    def test_missing_bookings_are_not_read_as_zero(self):
        a = _actuals()
        a.loc[(a.Product == "P0") & (a.Month == CUTOFF), "Bookings"] = np.nan
        W, B = eb.history_panels(a, CUTOFF)
        bu = pd.Series([k[1] for k in W.index]).astype("category").cat.codes.values
        f = eb.origin_features(W.values, B.values, W.shape[1] - 1, CUTOFF.month, None, bu, with_target=False)
        i0 = list(W.index).index(("P0", "D100"))
        self.assertTrue(np.isnan(f.loc[f.i == i0, "bk1"]).all())
        self.assertTrue(np.isfinite(f.loc[f.i == i0, "bk3"]).all())
        self.assertTrue(np.isfinite(f.loc[f.i != i0, "bk1"]).all())

    def test_training_frame_targets_never_pass_the_panel_end(self):
        a = _actuals()
        W, B = eb.history_panels(a, CUTOFF)
        bu = pd.Series([k[1] for k in W.index]).astype("category").cat.codes.values
        tr = eb.build_training_frame(W, B, None, bu)
        # rebuild the target from (series, origin, lead): origin is recoverable from the row order
        # only via the target value, so check the value against the panel directly
        T = W.shape[1]
        seen = 0
        for t in range(eb.MIN_ORIGIN_INDEX, T - 1):
            f = eb.origin_features(W.values, B.values, t, W.columns[t].month, None, bu)
            self.assertLessEqual(int((t + f["h"]).max()), T - 1)
            np.testing.assert_array_equal(f["y"].values, W.values[f["i"].values, (t + f["h"]).values])
            seen += len(f)
        self.assertLessEqual(len(tr), seen)


class TestBlendValues(unittest.TestCase):
    def test_missing_components_are_left_out(self):
        members = pd.DataFrame({"pooled": [np.nan, 10.0], "m6": [np.nan, 10.0], "m12": [np.nan, 10.0],
                                "ses": [np.nan, 10.0], "damped": [np.nan, 10.0], "theta": [np.nan, 10.0]})
        b = eb.blend_values(pd.Series([30.0, 40.0]), members)
        self.assertEqual(b.loc[0, "blended"], 30.0)
        self.assertEqual(b.loc[0, "n_components"], 1)
        self.assertAlmostEqual(b.loc[1, "blended"], 20.0)


if __name__ == "__main__":
    unittest.main()
