from __future__ import annotations

import unittest

from scripts.analysis.run_salesforce_impact_experiment import _parse_sku_pairs


class TestSalesforceImpactExperiment(unittest.TestCase):
    def test_parse_sku_pairs_normalizes_spacing_and_bu_case(self) -> None:
        pairs = _parse_sku_pairs("255: d300, Casework :D100, M11-050 : d200")
        self.assertEqual(
            pairs,
            [("255", "D300"), ("Casework", "D100"), ("M11-050", "D200")],
        )


if __name__ == "__main__":
    unittest.main()
