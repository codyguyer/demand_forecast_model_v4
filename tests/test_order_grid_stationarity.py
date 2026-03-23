"""TDD tests for build_order_grid with d_values/D_values list support
and stationarity test integration in the order selector.
"""
from __future__ import annotations

import unittest

from scripts.forecast.run_order_selector import build_order_grid


class TestBuildOrderGridDLists(unittest.TestCase):
    """build_order_grid should accept d_values and D_values as lists."""

    def test_single_d_backward_compat(self):
        """Passing d=1, D=1 (scalars) should still work."""
        grid = build_order_grid(max_p=1, max_q=1, max_P=0, max_Q=0, d=1, D=0, m=12)
        d_vals = {order[0][1] for order in grid}
        self.assertEqual(d_vals, {1})

    def test_d_values_list_produces_both(self):
        """Passing d_values=[0,1] should produce grid entries with d=0 and d=1."""
        grid = build_order_grid(max_p=1, max_q=1, max_P=0, max_Q=0, d_values=[0, 1], D=0, m=12)
        d_vals = {order[0][1] for order in grid}
        self.assertEqual(d_vals, {0, 1})

    def test_D_values_list_produces_both(self):
        """Passing D_values=[0,1] should produce grid entries with D=0 and D=1."""
        grid = build_order_grid(max_p=1, max_q=1, max_P=1, max_Q=0, d=1, D_values=[0, 1], m=12)
        D_vals = {order[1][1] for order in grid}
        self.assertEqual(D_vals, {0, 1})

    def test_both_lists(self):
        """Both d_values and D_values as lists should expand the grid."""
        grid = build_order_grid(max_p=1, max_q=1, max_P=1, max_Q=0, d_values=[0, 1], D_values=[0, 1], m=12)
        d_vals = {order[0][1] for order in grid}
        D_vals = {order[1][1] for order in grid}
        self.assertEqual(d_vals, {0, 1})
        self.assertEqual(D_vals, {0, 1})

    def test_trivial_order_still_excluded(self):
        """(0,0,0)(0,0,0,m) should still be excluded."""
        grid = build_order_grid(max_p=1, max_q=1, max_P=1, max_Q=1, d_values=[0], D_values=[0], m=12)
        for order, seasonal in grid:
            self.assertFalse(
                order == (0, 0, 0) and seasonal[:3] == (0, 0, 0),
                "Trivial (0,0,0)(0,0,0,m) should be excluded",
            )


if __name__ == "__main__":
    unittest.main()
