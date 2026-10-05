"""The combined actuals/bookings builder must fail closed on a shifted grid.

Regression for 2026-10-01: a stray typed cell moved the Bookings grid one column
right, every row lost its product, and the build wrote no Bookings without error.
"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import openpyxl

from scripts.ingest import build_actuals_bookings_from_raw as b

HEADER_ROWS = 3


def _maps() -> b.CatalogMaps:
    return b.CatalogMaps(
        by_sku_bu={("204", "D100"): "204", ("224", "D100"): "224"},
        by_sku={"204": "204", "224": "224"},
        by_group={"204": "204", "224": "224"},
    )


def _grid(path: Path, rows, offset: int = 0) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Essbase_raw_data"
    for _ in range(HEADER_ROWS):
        ws.append([None] * 6 + ["Dates"])
    for row in rows:
        ws.append([None] * offset + list(row))
    wb.save(path)


def _two_sheet_grid(path: Path, main_offset: int) -> None:
    wb = openpyxl.Workbook()
    main = wb.active
    main.title = "Essbase_raw_data"
    division = wb.create_sheet("Essbase_raw_data (division)")
    for ws in (main, division):
        for _ in range(HEADER_ROWS):
            ws.append([None] * 6 + ["Dates"])
    for row in ROWS:
        main.append([None] * main_offset + list(row))
    division.append(["ITEM_224", "D100", "Mar", "FY26", 9.0])
    wb.save(path)


ROWS = [
    ("Prod_204", "D100", "Jan", "FY26", 100.0),
    ("Prod_204", "D100", "Feb", "FY26", 110.0),
    ("Prod_224", "D100", "Jan", "FY26", 50.0),
]


class TestGridLayoutGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.dir = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _load(self, path: Path):
        return b.load_raw_sheet(path, "Essbase_raw_data", HEADER_ROWS, "Bookings", _maps())

    def test_normal_grid_parses(self) -> None:
        path = self.dir / "grid.xlsx"
        _grid(path, ROWS)
        df, invalid = self._load(path)
        self.assertEqual(len(df), 3)
        self.assertTrue(invalid.empty)

    def test_grid_shifted_one_column_right_raises(self) -> None:
        path = self.dir / "shifted.xlsx"
        _grid(path, ROWS, offset=1)
        with self.assertRaises(b.GridLayoutError) as ctx:
            self._load(path)
        self.assertIn("shifted", str(ctx.exception))

    def test_shifted_grid_with_a_stray_cell_in_column_a_still_raises(self) -> None:
        """The real incident had a stray 'a' in column A at the bottom of the grid."""
        path = self.dir / "stray.xlsx"
        _grid(path, ROWS + [("a",)], offset=0)
        wb = openpyxl.load_workbook(path)
        ws = wb.active
        ws.insert_cols(1)
        ws.cell(row=ws.max_row, column=1, value="a")
        ws.cell(row=ws.max_row, column=2, value=None)
        wb.save(path)
        with self.assertRaises(b.GridLayoutError):
            self._load(path)

    def test_empty_sheet_raises(self) -> None:
        path = self.dir / "empty.xlsx"
        _grid(path, [])
        with self.assertRaises(b.GridLayoutError):
            self._load(path)

    def test_shifted_main_sheet_raises_even_with_a_healthy_division_sheet(self) -> None:
        """2026-10-01 exactly: main sheet shifted, the small (division) sheet still fine."""
        path = self.dir / "two_sheets.xlsx"
        _two_sheet_grid(path, main_offset=1)
        sheets = (("Essbase_raw_data", HEADER_ROWS), ("Essbase_raw_data (division)", HEADER_ROWS))
        with self.assertRaises(b.GridLayoutError):
            b.load_raw_sheets(path, sheets, "Bookings", _maps())

    def test_rows_with_no_parseable_month_raise(self) -> None:
        path = self.dir / "nomonth.xlsx"
        _grid(path, [("Prod_204", "D100", "Q1", "XX", 1.0)])
        with self.assertRaises(b.GridLayoutError):
            self._load(path)

    def test_main_leaves_the_prior_combined_file_untouched_on_failure(self) -> None:
        good = self.dir / "actuals.xlsx"
        _two_sheet_grid(good, main_offset=0)
        shifted = self.dir / "bookings.xlsx"
        _two_sheet_grid(shifted, main_offset=1)
        output = self.dir / "combined.xlsx"
        output.write_bytes(b"PRIOR")
        sheets = (("Essbase_raw_data", HEADER_ROWS), ("Essbase_raw_data (division)", HEADER_ROWS))
        with mock.patch.multiple(
            b,
            ACTUALS_RAW_PATH=good, BOOKINGS_RAW_PATH=shifted, PRODUCT_CATALOG_PATH=good,
            OUTPUT_PATH=output, DATA_DIR=self.dir, ACTUALS_SHEETS=sheets, BOOKINGS_SHEETS=sheets,
            build_catalog_maps=lambda *a, **k: _maps(),
        ), mock.patch.object(sys, "argv", ["build", "--skip-refresh"]):
            with self.assertRaises(b.GridLayoutError):
                b.main()
        self.assertEqual(output.read_bytes(), b"PRIOR")

    def test_main_refuses_all_blank_actuals_and_keeps_the_prior_file(self) -> None:
        blank = self.dir / "actuals_blank.xlsx"
        _grid(blank, [(r[0], r[1], r[2], r[3], None) for r in ROWS])
        good = self.dir / "bookings_good.xlsx"
        _grid(good, ROWS)
        output = self.dir / "combined.xlsx"
        output.write_bytes(b"PRIOR")
        sheets = (("Essbase_raw_data", HEADER_ROWS),)
        with mock.patch.multiple(
            b,
            ACTUALS_RAW_PATH=blank, BOOKINGS_RAW_PATH=good, PRODUCT_CATALOG_PATH=good,
            OUTPUT_PATH=output, DATA_DIR=self.dir, ACTUALS_SHEETS=sheets, BOOKINGS_SHEETS=sheets,
            build_catalog_maps=lambda *a, **k: _maps(),
        ), mock.patch.object(sys, "argv", ["build", "--skip-refresh"]):
            with self.assertRaises(b.GridLayoutError):
                b.main()
        self.assertEqual(output.read_bytes(), b"PRIOR")

    def test_unmapped_rows_are_reported_not_raised(self) -> None:
        path = self.dir / "unmapped.xlsx"
        _grid(path, ROWS + [("ITEM_UNKNOWN", "D100", "Jan", "FY26", 5.0)])
        df, invalid = self._load(path)
        self.assertEqual(len(df), 3)
        self.assertEqual(len(invalid), 1)


if __name__ == "__main__":
    unittest.main()
