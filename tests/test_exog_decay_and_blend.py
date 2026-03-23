"""TDD tests for P3 (exog decay) and P4 (blend tau calibration).

Red-Green-Refactor: these tests are written BEFORE the implementation changes.
"""
from __future__ import annotations

import logging
import unittest

import numpy as np
import pandas as pd

from scripts.forecast.run_forecasts import (
    _build_exog_frames,
    _softmax_weights_from_wape,
    BLEND_SOFTMAX_TAU,
)


class TestExogDecay(unittest.TestCase):
    """_build_exog_frames should apply horizon-dependent exog decay."""

    def _make_exog_series(self, n_hist: int, name: str = "reg") -> pd.Series:
        """Create a regressor series with n_hist monthly values."""
        idx = pd.date_range("2020-01-01", periods=n_hist, freq="MS")
        rng = np.random.default_rng(42)
        return pd.Series(rng.integers(50, 200, size=n_hist), index=idx, name=name, dtype=float)

    def test_stale_exog_warning_logged_beyond_cutoff(self):
        """When forward-fill extends beyond decay cutoff, a warning should be logged."""
        exog = self._make_exog_series(36)
        # Forecast index extends 12 months beyond last known value
        forecast_idx = pd.date_range("2023-01-01", periods=12, freq="MS")

        with self.assertLogs("scripts.forecast.run_forecasts", level="WARNING") as cm:
            _build_exog_frames(exog, forecast_idx)

        warning_msgs = [m for m in cm.output if "stale_exog" in m.lower() or "forward-fill" in m.lower()]
        self.assertGreater(len(warning_msgs), 0, "Expected stale exog warning")


class TestSoftmaxBlendCalibration(unittest.TestCase):
    """P4: Blend tau should be configurable and default to 0.30."""

    def test_default_tau_is_030(self):
        """BLEND_SOFTMAX_TAU should default to 0.30."""
        self.assertAlmostEqual(BLEND_SOFTMAX_TAU, 0.30, places=2)

    def test_close_wapes_both_get_weight_at_030(self):
        """With tau=0.30, WAPE 0.20 and 0.22 should both get >20% weight."""
        wapes = {"A": 0.20, "B": 0.22}
        weights = _softmax_weights_from_wape(wapes, tau=0.30)
        self.assertGreater(weights["A"], 0.20)
        self.assertGreater(weights["B"], 0.20)

    def test_sharp_tau_concentrates_weight(self):
        """With tau=0.10, worse model should get <30% weight."""
        wapes = {"A": 0.20, "B": 0.22}
        weights = _softmax_weights_from_wape(wapes, tau=0.10)
        self.assertLess(weights["B"], 0.30)

    def test_dominant_model_warning(self):
        """When one model gets >95% weight, a warning should be logged."""
        wapes = {"A": 0.10, "B": 0.50}
        with self.assertLogs("scripts.forecast.run_forecasts", level="WARNING") as cm:
            _softmax_weights_from_wape(wapes, tau=0.30)
        warning_msgs = [m for m in cm.output if "95%" in m or "dominant" in m.lower()]
        self.assertGreater(len(warning_msgs), 0, "Expected dominant weight warning")


if __name__ == "__main__":
    unittest.main()
