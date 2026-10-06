from __future__ import annotations

import datetime as dt
import tempfile
import unittest
from pathlib import Path

import pandas as pd

import scripts.salesforce.combine_closed_opportunities as combine
from scripts.preflight import check_closed_opps_freshness as cli
from src.demand_forecast import closed_opps_freshness as cof

TODAY = dt.date(2026, 10, 2)
RECORD_TYPES = {"Dental": "Dental", "Medical": "Medical", "Vet": "Animal Health"}


def _frame(record_type: str, rows: int, last_change: str) -> pd.DataFrame:
    return pd.DataFrame({
        "Opportunity ID": [f"{record_type[:3].upper()}{i}" for i in range(rows)],
        "Opportunity Record Type": [record_type] * rows,
        "Product Code": ["204"] * rows,
        "Stage": ["8-PO In House"] * rows,
        "Created Date": ["2025-01-01"] * rows,
        "Close Date": ["2026-09-15"] * rows,
        "Last Stage Change Date": [last_change] * (rows - 1) + ["2026-01-01"],
    })


def _write_folder(root: Path, frames: dict[str, pd.DataFrame]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for name, df in frames.items():
        df.to_excel(root / name, index=False)


class TestPureChecks(unittest.TestCase):
    def test_required_as_of_is_end_of_last_month_less_grace(self) -> None:
        self.assertEqual(cof.required_as_of(TODAY), dt.date(2026, 9, 26))
        self.assertEqual(cof.required_as_of(dt.date(2026, 11, 2), 0), dt.date(2026, 10, 31))

    def test_future_dates_cannot_make_a_stale_file_look_fresh(self) -> None:
        df = pd.DataFrame({"Last Stage Change Date": ["2026-08-31", "2065-03-02"]})
        self.assertEqual(cof.data_as_of(df, TODAY), dt.date(2026, 8, 31))

    def test_recent_close_dates_do_not_stand_in_for_stage_change(self) -> None:
        df = _frame("Medical", 30, "2026-09-30").drop(columns=["Last Stage Change Date"])
        c = cof.check_frame(cof.BuCheck("medical"), df, TODAY, min_rows=10)
        self.assertFalse(c.ok)
        self.assertIn("freshness cannot be confirmed", c.problems[-1])

    def test_fresh_full_file_passes(self) -> None:
        c = cof.check_frame(cof.BuCheck("medical"), _frame("Medical", 30, "2026-09-30"), TODAY, min_rows=10)
        self.assertTrue(c.ok, c.problems)

    def test_last_months_export_fails_in_a_new_month(self) -> None:
        c = cof.check_frame(cof.BuCheck("medical"), _frame("Medical", 30, "2026-08-31"), TODAY, min_rows=10)
        self.assertFalse(c.ok)
        self.assertIn("old export", c.problems[0])

    def test_mid_month_run_accepts_the_first_of_month_export(self) -> None:
        c = cof.check_frame(cof.BuCheck("medical"), _frame("Medical", 30, "2026-09-30"),
                            dt.date(2026, 10, 27), min_rows=10)
        self.assertTrue(c.ok, c.problems)

    def test_subscription_cap_of_15000_rows_fails(self) -> None:
        c = cof.check_frame(cof.BuCheck("vet"), _frame("Animal Health", 15_000, "2026-09-30"), TODAY)
        self.assertTrue(any("cap" in p for p in c.problems))

    def test_below_row_floor_fails(self) -> None:
        c = cof.check_frame(cof.BuCheck("vet"), _frame("Animal Health", 30, "2026-09-30"), TODAY, min_rows=100)
        self.assertTrue(any("floor" in p for p in c.problems))

    def test_another_bus_export_under_this_name_fails(self) -> None:
        # The v4_dev Vet file was a copy of Medical until 2026-10-02.
        c = cof.check_frame(cof.BuCheck("vet"), _frame("Medical", 30, "2026-09-30"), TODAY, min_rows=10)
        self.assertTrue(any("another BU" in p for p in c.problems))


class TestFolderCheck(unittest.TestCase):
    def _check(self, root: Path) -> list[cof.BuCheck]:
        return cof.check_folder(
            root, TODAY, combine.read_closed_file, combine.validate_closed_frame,
            combine.discover_input_files, combine.infer_bu_from_name, min_rows=10)

    def _good(self) -> dict[str, pd.DataFrame]:
        return {f"Closed Opportunities - {bu}.xlsx": _frame(rt, 20, "2026-09-30")
                for bu, rt in RECORD_TYPES.items()}

    def test_clean_folder_passes_and_cli_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_folder(root, self._good())
            self.assertTrue(all(c.ok for c in self._check(root)))
            argv = ["--input-dir", str(root), "--as-of", "2026-10-02", "--min-rows", "10"]
            self.assertEqual(cli.main(argv), 0)

    def test_missing_bu_fails_and_cli_exits_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = self._good()
            del good["Closed Opportunities - Dental.xlsx"]
            _write_folder(root, good)
            dental = self._check(root)[0]
            self.assertFalse(dental.ok)
            argv = ["--input-dir", str(root), "--as-of", "2026-10-02", "--min-rows", "10"]
            self.assertEqual(cli.main(argv), 1)
            self.assertEqual(cli.main(argv + ["--policy", "warn"]), 0)

    def test_old_and_new_file_for_one_bu_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frames = self._good()
            frames["Closed Opportunities - Medical (old).xlsx"] = _frame("Medical", 20, "2026-08-31")
            _write_folder(root, frames)
            medical = self._check(root)[1]
            self.assertFalse(medical.ok)
            self.assertIn("double", medical.problems[0])

    def test_same_opportunity_in_two_bus_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frames = self._good()
            vet = frames["Closed Opportunities - Vet.xlsx"]
            vet.loc[0, "Opportunity ID"] = "MED3"             # a Medical deal also in Vet
            _write_folder(root, frames)
            dental, medical, vet_check = self._check(root)
            self.assertTrue(dental.ok, dental.problems)
            self.assertIn("counted twice", medical.problems[0])
            self.assertIn("counted twice", vet_check.problems[0])

    def test_file_no_bu_owns_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frames = self._good()
            frames["Sales Ops_Closed Deals_AH-2026-10-01-06-00-11.xlsx"] = _frame("Animal Health", 5, "2026-09-30")
            _write_folder(root, frames)
            self.assertTrue(all("no BU owns" in c.problems[-1] for c in self._check(root)))


if __name__ == "__main__":
    unittest.main()
