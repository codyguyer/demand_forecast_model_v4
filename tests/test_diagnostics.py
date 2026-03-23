"""TDD tests for src/demand_forecast/diagnostics.py

Red-Green-Refactor: these tests are written BEFORE the implementation.
Priority 1: Stationarity tests
Priority 2: Residual diagnostics
Priority 5: Multicollinearity (VIF + correlation matrix)
Priority 6: Intermittency detection
"""
from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from src.demand_forecast.diagnostics import (
    classify_demand_pattern,
    compute_vif,
    heteroscedasticity_check,
    ljung_box_check,
    regressor_correlation_matrix,
    residual_summary,
    stationarity_tests,
)


# -------------------------------------------------------
# Priority 1: Stationarity tests
# -------------------------------------------------------
class TestStationarityTests(unittest.TestCase):
    """stationarity_tests(y_series) -> dict with ADF + KPSS results."""

    def test_random_walk_recommends_d1(self):
        """A random walk (non-stationary) should recommend d=1."""
        rng = np.random.default_rng(42)
        y = pd.Series(np.cumsum(rng.standard_normal(120)))
        result = stationarity_tests(y)
        self.assertIn("adf_pvalue", result)
        self.assertIn("recommended_d", result)
        self.assertGreater(result["adf_pvalue"], 0.05)
        self.assertEqual(result["recommended_d"], 1)

    def test_stationary_ar1_recommends_d0(self):
        """A stationary AR(1) series should recommend d=0."""
        rng = np.random.default_rng(42)
        y = np.zeros(200)
        for t in range(1, 200):
            y[t] = 0.5 * y[t - 1] + rng.standard_normal()
        result = stationarity_tests(pd.Series(y))
        self.assertLess(result["adf_pvalue"], 0.05)
        self.assertEqual(result["recommended_d"], 0)

    def test_strong_annual_seasonality_recommends_D1(self):
        """Series with strong annual seasonality should recommend D=1."""
        rng = np.random.default_rng(42)
        t = np.arange(120)
        seasonal = 50 * np.sin(2 * np.pi * t / 12)
        trend = np.cumsum(rng.standard_normal(120) * 0.5)
        y = pd.Series(seasonal + trend + rng.standard_normal(120) * 2)
        result = stationarity_tests(y, seasonal_period=12)
        self.assertIn("recommended_D", result)
        self.assertEqual(result["recommended_D"], 1)

    def test_no_seasonality_recommends_D0(self):
        """White noise with no seasonal pattern should recommend D=0."""
        rng = np.random.default_rng(42)
        y = pd.Series(rng.standard_normal(120) + 50)
        result = stationarity_tests(y, seasonal_period=12)
        self.assertEqual(result["recommended_D"], 0)

    def test_short_series_returns_defaults(self):
        """Very short series should return safe defaults."""
        y = pd.Series([1.0, 2.0, 3.0])
        result = stationarity_tests(y)
        self.assertIn("recommended_d", result)
        self.assertIn("recommended_D", result)

    def test_result_contains_all_keys(self):
        """Result dict should contain all expected diagnostic keys."""
        rng = np.random.default_rng(42)
        y = pd.Series(rng.standard_normal(60) + 100)
        result = stationarity_tests(y)
        expected_keys = {"adf_pvalue", "adf_statistic", "kpss_pvalue", "kpss_statistic",
                         "recommended_d", "recommended_D"}
        self.assertTrue(expected_keys.issubset(set(result.keys())))


# -------------------------------------------------------
# Priority 2: Residual diagnostics
# -------------------------------------------------------
class TestLjungBoxCheck(unittest.TestCase):

    def test_autocorrelated_residuals_fail(self):
        """AR(1) residuals should fail the Ljung-Box test (p < 0.05)."""
        rng = np.random.default_rng(42)
        resid = np.zeros(200)
        for t in range(1, 200):
            resid[t] = 0.7 * resid[t - 1] + rng.standard_normal()
        result = ljung_box_check(pd.Series(resid), lags=12)
        self.assertIn("lb_pvalue", result)
        self.assertLess(result["lb_pvalue"], 0.05)
        self.assertFalse(result["lb_pass"])

    def test_white_noise_residuals_pass(self):
        """White noise residuals should pass the Ljung-Box test (p > 0.05)."""
        rng = np.random.default_rng(42)
        resid = pd.Series(rng.standard_normal(200))
        result = ljung_box_check(resid, lags=12)
        self.assertGreater(result["lb_pvalue"], 0.05)
        self.assertTrue(result["lb_pass"])


class TestHeteroscedasticityCheck(unittest.TestCase):

    def test_arch_effect_detected(self):
        """Residuals with ARCH effects should be flagged."""
        rng = np.random.default_rng(42)
        resid = np.zeros(300)
        sigma = np.ones(300)
        for t in range(1, 300):
            sigma[t] = np.sqrt(0.1 + 0.8 * resid[t - 1] ** 2)
            resid[t] = sigma[t] * rng.standard_normal()
        result = heteroscedasticity_check(pd.Series(resid))
        self.assertIn("arch_pass", result)
        self.assertFalse(result["arch_pass"])

    def test_homoscedastic_residuals_pass(self):
        """Constant-variance residuals should pass."""
        rng = np.random.default_rng(42)
        resid = pd.Series(rng.standard_normal(200))
        result = heteroscedasticity_check(resid)
        self.assertTrue(result["arch_pass"])


class TestResidualSummary(unittest.TestCase):

    def test_returns_all_fields(self):
        """residual_summary should return combined Ljung-Box + ARCH results."""
        rng = np.random.default_rng(42)
        resid = pd.Series(rng.standard_normal(200))
        result = residual_summary(resid)
        self.assertIn("lb_pvalue", result)
        self.assertIn("lb_pass", result)
        self.assertIn("arch_pvalue", result)
        self.assertIn("arch_pass", result)
        self.assertIn("residual_clean", result)


# -------------------------------------------------------
# Priority 5: Multicollinearity
# -------------------------------------------------------
class TestRegressorCorrelationMatrix(unittest.TestCase):

    def test_symmetric_with_ones_on_diagonal(self):
        """Correlation matrix should be symmetric with 1s on diagonal."""
        rng = np.random.default_rng(42)
        df = pd.DataFrame({
            "a": rng.standard_normal(50),
            "b": rng.standard_normal(50),
            "c": rng.standard_normal(50),
        })
        corr = regressor_correlation_matrix(df, ["a", "b", "c"])
        np.testing.assert_array_almost_equal(np.diag(corr.values), 1.0)
        np.testing.assert_array_almost_equal(corr.values, corr.values.T)

    def test_perfect_correlation(self):
        """Perfectly correlated columns should show r=1."""
        df = pd.DataFrame({"a": [1, 2, 3, 4, 5], "b": [2, 4, 6, 8, 10]})
        corr = regressor_correlation_matrix(df, ["a", "b"])
        self.assertAlmostEqual(corr.loc["a", "b"], 1.0, places=5)


class TestComputeVIF(unittest.TestCase):

    def test_perfectly_correlated_high_vif(self):
        """Two perfectly correlated regressors should produce VIF > 10."""
        rng = np.random.default_rng(42)
        x = rng.standard_normal(100)
        df = pd.DataFrame({"a": x, "b": x + rng.standard_normal(100) * 0.01, "c": rng.standard_normal(100)})
        vif = compute_vif(df, ["a", "b", "c"])
        self.assertGreater(vif["a"], 10)
        self.assertGreater(vif["b"], 10)

    def test_orthogonal_low_vif(self):
        """Orthogonal regressors should have VIF < 2."""
        rng = np.random.default_rng(42)
        df = pd.DataFrame({
            "a": rng.standard_normal(100),
            "b": rng.standard_normal(100),
        })
        vif = compute_vif(df, ["a", "b"])
        self.assertLess(vif["a"], 2)
        self.assertLess(vif["b"], 2)


# -------------------------------------------------------
# Priority 6: Intermittency detection
# -------------------------------------------------------
class TestClassifyDemandPattern(unittest.TestCase):

    def test_intermittent_series(self):
        """Series with ~50% zeros and irregular spacing -> intermittent."""
        rng = np.random.default_rng(42)
        y = np.zeros(60)
        demand_idx = rng.choice(60, size=20, replace=False)
        y[demand_idx] = rng.integers(1, 100, size=20)
        result = classify_demand_pattern(pd.Series(y))
        self.assertIn(result, ("intermittent", "lumpy"))

    def test_smooth_series(self):
        """Smooth monthly series with no zeros -> smooth."""
        rng = np.random.default_rng(42)
        y = pd.Series(100 + rng.standard_normal(60) * 5)
        result = classify_demand_pattern(y)
        self.assertEqual(result, "smooth")

    def test_erratic_series(self):
        """High CV but regular demand -> erratic."""
        rng = np.random.default_rng(42)
        y = pd.Series(np.abs(rng.standard_normal(60)) * 100 + 1)
        result = classify_demand_pattern(y)
        self.assertIn(result, ("erratic", "smooth"))

    def test_empty_series(self):
        """Empty series returns unknown."""
        result = classify_demand_pattern(pd.Series([], dtype=float))
        self.assertEqual(result, "unknown")


if __name__ == "__main__":
    unittest.main()
