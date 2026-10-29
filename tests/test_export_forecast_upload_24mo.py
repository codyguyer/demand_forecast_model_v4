from __future__ import annotations

import unittest

import pandas as pd

from scripts.sql import export_forecast_upload_24mo as ex


def _view(rows):
    df = pd.DataFrame([{c: None for c in ex.VIEW_COLUMNS} for _ in rows])
    for i, (prod, bu, mon, val) in enumerate(rows):
        df.loc[i, ["product_code", "bu_code", "forecast_value", "run_id"]] = [prod, bu, val, "RUN_NEW"]
        df.loc[i, "product_bu_forecast_month"] = f"{prod}|{bu}|{mon}"
        df.loc[i, "forecast_month"] = pd.Timestamp("2027-01-01")
        df.loc[i, "forecast_confidence_note"] = "old note"
    return df


NOTES = pd.DataFrame({"product_code": ["T-Kennels"], "bu_code": ["D300"], "forecast_confidence_note": ["WAPE 20%"]})


class TestExport24moContract(unittest.TestCase):
    def test_linked_column_letters_hold(self) -> None:
        df = ex.build_frame(_view([("T-Kennels", "D300", "Jan 27", 5.0)]), NOTES, None)
        ex.assert_linked_columns(df.columns)  # A/H/AD/AE/AF as the 0+12 sheets link them
        self.assertEqual(list(df.columns)[-1], ex.PRIOR_COLUMN)

    def test_reordered_columns_are_refused(self) -> None:
        df = ex.build_frame(_view([("T-Kennels", "D300", "Jan 27", 5.0)]), NOTES, None)
        cols = list(df.columns)
        cols[7], cols[8] = cols[8], cols[7]  # forecast_value no longer in H
        with self.assertRaises(SystemExit):
            ex.assert_linked_columns(cols)

    def test_note_comes_from_monthly_view(self) -> None:
        df = ex.build_frame(_view([("T-Kennels", "D300", "Jan 27", 5.0), ("P3", "D200", "Jan 27", 1.0)]), NOTES, None)
        self.assertEqual(df["forecast_confidence_note"].tolist(), ["WAPE 20%", "old note"])

    def test_prior_matches_ignoring_case(self) -> None:
        prior = pd.DataFrame({"product_bu_forecast_month": ["T-KENNELS|D300|Jan 27"], "forecast_value": [4.0]})
        df = ex.build_frame(_view([("T-Kennels", "D300", "Jan 27", 5.0)]), NOTES, prior)
        self.assertEqual(df[ex.PRIOR_COLUMN].tolist(), [4.0])

    def test_case_insensitive_duplicate_keys_refused(self) -> None:
        view = _view([("T-Kennels", "D300", "Jan 27", 5.0), ("T-KENNELS", "D300", "Jan 27", 6.0)])
        with self.assertRaises(SystemExit):
            ex.build_frame(view, NOTES, None)

    def test_fill_never_overrides_a_forecast(self) -> None:
        view = _view([("9A747001", "D100", "Jan 27", 2.0)])
        fill = _view([("9a747001", "D100", "Jan 27", 0.0), ("9A748001", "D100", "Jan 27", 0.0)])
        fill["model_type"] = "NO_HISTORY"
        df = ex.build_frame(view, NOTES, None, fill)
        self.assertEqual(len(df), 2)
        self.assertEqual(df.loc[df["product_code"] == "9A747001", "forecast_value"].tolist(), [2.0])


if __name__ == "__main__":
    unittest.main()
