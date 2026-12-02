"""The all-BU Essbase "Division" member is labelled D200 by the actuals/bookings builder.

9A599001 / 9A682001 are planned by Dental as one all-BU number; their grid rows
sit under "Division". The builder keeps that all-BU DATA but writes BU D200, and
refuses to rebuild if a product-month also has a D200 row (that would double count).
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import pandas as pd

from scripts.ingest.build_actuals_bookings_from_raw import (
    DivisionBuCollisionError,
    build_catalog_maps,
    check_division_collisions,
    fold_division_bu,
    load_raw_sheets,
    map_group_key,
)


def _catalog(path: Path, bu: str) -> None:
    pd.DataFrame(
        [
            {"group_key": "9A599001", "business_unit_code": bu, "sku_list": "ITEM_9A599001"},
            {"group_key": "204", "business_unit_code": "D100", "sku_list": "Prod_204"},
        ]
    ).to_excel(path, index=False)


def _grid(path: Path, sheets: dict[str, list[list[object]]], skiprows: int = 5) -> None:
    """Grid-like sheets: POV rows, a measure header row, then member|BU|Month|FY|value rows."""
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        for name, rows in sheets.items():
            header = [[None, None, None, None, "Inv Qty"]]
            pd.DataFrame(header + rows).to_excel(
                writer, sheet_name=name, header=False, index=False, startrow=skiprows
            )


class FoldDivisionBuTests(unittest.TestCase):
    def test_fold(self) -> None:
        self.assertEqual(fold_division_bu("Division"), "D200")
        self.assertEqual(fold_division_bu(" DIVISION "), "D200")
        self.assertEqual(fold_division_bu("d100"), "D100")
        self.assertEqual(fold_division_bu("D300"), "D300")
        self.assertEqual(fold_division_bu(None), "")


class BuilderFoldTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.dir = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_catalog_division_row_is_keyed_d200(self) -> None:
        for bu in ("Division", "D200"):
            with self.subTest(catalog_bu=bu):
                cat = self.dir / f"cat_{bu}.xlsx"
                _catalog(cat, bu)
                maps = build_catalog_maps(cat)
                self.assertEqual(maps.by_sku_bu[("ITEM_9A599001", "D200")], "9A599001")
                self.assertNotIn(("ITEM_9A599001", "DIVISION"), maps.by_sku_bu)
                self.assertEqual(map_group_key("ITEM_9A599001", "Division", maps), "9A599001")

    def test_division_rows_written_as_d200_with_all_bu_values(self) -> None:
        cat = self.dir / "cat.xlsx"
        _catalog(cat, "Division")
        maps = build_catalog_maps(cat)
        grid = self.dir / "made_up_grid.xlsx"
        _grid(
            grid,
            {
                "qty": [["Prod_204", "D100", "Jan", "FY26", 5]],
                "qty (Division)": [
                    ["ITEM_9A599001", "Division", "Jan", "FY26", 30],
                    ["ITEM_9A599001", "Division", "Feb", "FY26", 35],
                ],
            },
        )
        df, invalid = load_raw_sheets(grid, [("qty", 5), ("qty (Division)", 5)], "Actuals", maps)
        self.assertTrue(invalid.empty)
        self.assertNotIn("source_bu", df.columns)
        self.assertEqual(list(df.columns), ["Product", "Division", "Month", "Actuals"])
        rows = df[df["Product"] == "9A599001"]
        self.assertEqual(set(rows["Division"]), {"D200"})
        self.assertEqual(rows["Actuals"].sum(), 65)  # the all-BU total, unchanged
        self.assertNotIn("DIVISION", set(df["Division"]))

    def test_same_product_month_under_division_and_d200_is_refused(self) -> None:
        cat = self.dir / "cat.xlsx"
        _catalog(cat, "D200")
        maps = build_catalog_maps(cat)
        grid = self.dir / "made_up_grid.xlsx"
        _grid(
            grid,
            {
                "qty": [["ITEM_9A599001", "D200", "Jan", "FY26", 3]],
                "qty (Division)": [["ITEM_9A599001", "Division", "Jan", "FY26", 30]],
            },
        )
        with self.assertRaises(DivisionBuCollisionError) as ctx:
            load_raw_sheets(grid, [("qty", 5), ("qty (Division)", 5)], "Actuals", maps)
        self.assertIn("9A599001", str(ctx.exception))

    def test_catalog_sku_under_division_and_d200_for_different_products_is_refused(self) -> None:
        cat = self.dir / "cat.xlsx"
        pd.DataFrame(
            [
                {"group_key": "9A599001", "business_unit_code": "Division", "sku_list": "ITEM_9A599001"},
                {"group_key": "OTHER", "business_unit_code": "D200", "sku_list": "ITEM_9A599001"},
            ]
        ).to_excel(cat, index=False)
        with self.assertRaises(ValueError) as ctx:
            build_catalog_maps(cat)
        self.assertIn("ITEM_9A599001", str(ctx.exception))

    def test_loader_shaped_frame_collision_is_refused(self) -> None:
        """Budget / forecast-input loaders call the same guard on their raw_bu_code column."""
        frame = pd.DataFrame(
            {
                "product_code": ["9A599001", "9A599001", "204"],
                "budget_month": pd.to_datetime(["2026-01-01"] * 3),
                "budget_measure": ["quantity"] * 3,
                "raw_bu_code": ["Division", "D200", "D100"],
            }
        )
        keys = ("product_code", "budget_month", "budget_measure")
        with self.assertRaises(DivisionBuCollisionError):
            check_division_collisions(frame, "budget", key_cols=keys, source_col="raw_bu_code")
        # Different measures (quantity vs dollars) are separate keys, not a collision.
        frame.loc[1, "budget_measure"] = "dollars"
        check_division_collisions(frame, "budget", key_cols=keys, source_col="raw_bu_code")

    def test_different_months_do_not_collide(self) -> None:
        cat = self.dir / "cat.xlsx"
        _catalog(cat, "D200")
        maps = build_catalog_maps(cat)
        grid = self.dir / "made_up_grid.xlsx"
        _grid(
            grid,
            {
                "qty": [["ITEM_9A599001", "D200", "Jan", "FY26", 3]],
                "qty (Division)": [["ITEM_9A599001", "Division", "Feb", "FY26", 30]],
            },
        )
        df, _ = load_raw_sheets(grid, [("qty", 5), ("qty (Division)", 5)], "Actuals", maps)
        self.assertEqual(len(df), 2)


if __name__ == "__main__":
    unittest.main()
