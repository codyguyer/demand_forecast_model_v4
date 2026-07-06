"""Regression tests for actuals product-code casing canonicalization.

Guards the fix for the Artizan Casework duplicate-series bug: the actuals loader
must canonicalize descriptive product codes to the dim_product catalog casing so
a re-load can never create a case-twin (e.g. 'ARTIZAN CASEWORK' vs
'Artizan Casework'), while numeric / non-catalog codes are untouched.
"""
from __future__ import annotations

import unittest

import pandas as pd

from scripts.sql.load_actuals_only_to_sql import (
    apply_canonical_case,
    load_canonical_case_map,
    normalize_code,
    prep_rows,
)


class _FakeCursor:
    """Minimal cursor stub returning canned dim_product rows."""

    def __init__(self, product_codes):
        self._rows = [(pc,) for pc in product_codes]

    def execute(self, *_args, **_kwargs):
        return None

    def fetchall(self):
        return self._rows


CATALOG = ["Artizan Casework", "Synthesis Casework", "Preva", "224", "QC1"]


class CanonicalCaseTests(unittest.TestCase):
    def test_map_keys_are_lowercased(self):
        m = load_canonical_case_map(_FakeCursor(CATALOG))
        self.assertEqual(m["artizan casework"], "Artizan Casework")
        self.assertEqual(m["synthesis casework"], "Synthesis Casework")
        self.assertEqual(m["preva"], "Preva")

    def test_catalog_case_collision_raises(self):
        with self.assertRaises(ValueError):
            load_canonical_case_map(_FakeCursor(["Artizan Casework", "ARTIZAN CASEWORK"]))

    def test_upper_and_title_both_map_to_catalog(self):
        m = load_canonical_case_map(_FakeCursor(CATALOG))
        for variant in ("ARTIZAN CASEWORK", "artizan casework", "Artizan Casework", " Artizan Casework "):
            self.assertEqual(apply_canonical_case(normalize_code(variant), m), "Artizan Casework")

    def test_non_catalog_and_numeric_codes_unchanged(self):
        m = load_canonical_case_map(_FakeCursor(CATALOG))
        # numeric code with trailing .0 still normalizes and is left as-is
        self.assertEqual(apply_canonical_case(normalize_code("224.0"), m), "224")
        # a descriptive code not in the catalog keeps the uppercased form
        self.assertEqual(apply_canonical_case(normalize_code("Totally New SKU"), m), "TOTALLY NEW SKU")
        self.assertIsNone(apply_canonical_case(normalize_code(None), m))

    def test_prep_rows_collapses_casing_to_single_series(self):
        m = load_canonical_case_map(_FakeCursor(CATALOG))
        df = pd.DataFrame(
            {
                "Product": ["ARTIZAN CASEWORK", "Artizan Casework"],
                "Division": ["D200", "D200"],
                "Month": ["2026-06-01", "2026-06-01"],
                "Actuals": [487809.0, 48833.9],
                "Bookings": [0.0, 0.0],
            }
        )
        grouped, _ = prep_rows(df, "src.xlsx", "batch", canon_map=m)
        # both casings collapse into a single canonical group for the month
        self.assertEqual(list(grouped["Product"].unique()), ["Artizan Casework"])
        self.assertEqual(len(grouped), 1)


if __name__ == "__main__":
    unittest.main()
