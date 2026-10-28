from __future__ import annotations

import unittest

import pandas as pd

import scripts.salesforce.build_pipeline_report as bpr

# "250" is a light in both D100 and D300; "204" exists only in D100.
REFERENCE = {
    "D100": {"250": "250", "204": "204"},
    "D300": {"250": "250 Vet"},
}


def _attach(rows):
    df = pd.DataFrame(rows)
    reverse = bpr.build_reverse_reference(REFERENCE)
    return bpr.attach_group_keys_closed(df, reverse, REFERENCE)


class ClosedOppsBuResolutionTest(unittest.TestCase):
    def test_code_in_two_bus_resolves_by_record_type(self):
        out = _attach([
            {"Product Code": "250", "Opportunity Record Type": "Medical"},
            {"Product Code": "250", "Opportunity Record Type": "Animal Health"},
        ])
        self.assertEqual(list(zip(out["BU"], out["group_key"], strict=True)), [("D100", "250"), ("D300", "250 Vet")])

    def test_unique_code_keeps_its_bu_whatever_the_record_type(self):
        out = _attach([{"Product Code": "204", "Opportunity Record Type": "Dental"}])
        self.assertEqual((out["BU"][0], out["group_key"][0]), ("D100", "204"))

    def test_ambiguous_code_without_usable_record_type_stays_unmapped(self):
        out = _attach([
            {"Product Code": "250", "Opportunity Record Type": None},
            {"Product Code": "250", "Opportunity Record Type": "Dental"},  # 250 not mapped in D200
        ])
        self.assertTrue(out["group_key"].isna().all())

    def test_missing_record_type_column_matches_old_behaviour(self):
        df = pd.DataFrame([{"Product Code": "250"}, {"Product Code": "204"}])
        reverse = bpr.build_reverse_reference(REFERENCE)
        out = bpr.attach_group_keys_closed(df, reverse, REFERENCE)
        self.assertTrue(pd.isna(out["group_key"][0]))
        self.assertEqual(out["group_key"][1], "204")


if __name__ == "__main__":
    unittest.main()
