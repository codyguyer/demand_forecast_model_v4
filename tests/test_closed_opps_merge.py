from __future__ import annotations

import unittest

import pandas as pd

from src.demand_forecast import closed_opps_merge as m

COLS = ["Opportunity ID", "Product Code", "Stage", "Created Date", "Close Date", "Last Stage Change Date"]


def _frame(rows: list[tuple[str, str, str]]) -> pd.DataFrame:
    """rows = (opportunity id, product code, close date)."""
    return pd.DataFrame(
        [[oid, code, "8-PO In House", "1/2/2020", close, close] for oid, code, close in rows],
        columns=COLS,
    )


class TestMergeById(unittest.TestCase):
    def setUp(self) -> None:
        self.base = _frame([
            ("0066g00000OLD01", "204", "3/1/2023"),     # untouched history
            ("0066g00000OLD01", "204", "3/1/2023"),     # identical line: legitimate, must survive
            ("0066g00000FUT01", "225", "6/1/2065"),     # future-dated Closed Lost
            ("0066g00000UPD01", "204", "5/1/2024"),     # corrected in Salesforce, re-pulled
            ("0066g00000UPD01", "250", "5/1/2024"),     # a line the correction removed
        ])
        self.pull = _frame([
            ("0066g00000UPD01AAA", "204", "2024-06-01"),   # 18-char ID, ISO date, moved close date
            ("0066g00000NEW01AAA", "203", "2026-09-30"),
            ("0066g00000NEW01AAA", "203", "2026-09-30"),   # identical lines in the pull survive too
        ])

    def test_replaces_whole_opportunities_and_keeps_the_rest(self) -> None:
        r = m.merge_by_id(self.base, self.pull)
        self.assertTrue(r.ok, r.problems)
        ids = r.merged["Opportunity ID"].tolist()
        self.assertEqual(ids.count("0066g00000OLD01"), 2)
        self.assertEqual(ids.count("0066g00000FUT01"), 1)
        self.assertEqual(ids.count("0066g00000UPD01"), 1)
        self.assertEqual(ids.count("0066g00000NEW01"), 2)
        self.assertEqual((r.updated_opps, r.new_opps, r.removed_rows), (1, 1, 2))
        self.assertEqual(len(r.merged), 6)

    def test_blank_dates_from_excel_stay_blank(self) -> None:
        # Codex review 2026-10-05 #8: an .xlsx history reads typed dates, blanks as NaT.
        base = self.base.copy()
        base["Last Stage Change Date"] = pd.to_datetime(base["Last Stage Change Date"], format="%m/%d/%Y")
        base.loc[0, "Last Stage Change Date"] = pd.NaT
        r = m.merge_by_id(base, self.pull)
        self.assertTrue(r.ok, r.problems)
        self.assertEqual(r.merged["Last Stage Change Date"].iloc[0], "")
        self.assertEqual(r.merged["Last Stage Change Date"].iloc[1], "3/1/2023")

    def test_dates_written_in_one_format(self) -> None:
        r = m.merge_by_id(self.base, self.pull)
        upd = r.merged.loc[r.merged["Opportunity ID"] == "0066g00000UPD01", "Close Date"].iloc[0]
        self.assertEqual(upd, "6/1/2024")
        self.assertEqual(r.merged["Close Date"].iloc[0], "3/1/2023")

    def test_merging_the_same_pull_twice_is_idempotent(self) -> None:
        once = m.merge_by_id(self.base, self.pull).merged
        twice = m.merge_by_id(once, self.pull).merged
        self.assertEqual(len(once), len(twice))

    def test_refuses_changed_layout(self) -> None:
        r = m.merge_by_id(self.base, self.pull.assign(**{"Last Modified Date": "10/1/2026"}))
        self.assertFalse(r.ok)
        self.assertIn("columns differ", r.problems[0])

    def test_refuses_empty_pull(self) -> None:
        r = m.merge_by_id(self.base, self.pull.iloc[:0])
        self.assertFalse(r.ok)

    def test_rejects_non_date(self) -> None:
        pull = self.pull.copy()
        pull.loc[0, "Close Date"] = "soon"
        with self.assertRaises(ValueError):
            m.merge_by_id(self.base, pull)


if __name__ == "__main__":
    unittest.main()
