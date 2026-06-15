from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

import scripts.ingest.refresh_essbase_inputs as refresh_inputs
import scripts.sql.load_shipments_only_to_sql as shipments_loader


def _pad_row(values: list[object], width: int) -> list[object]:
    return values + [None] * (width - len(values))


def _write_shipments_workbook(path: Path) -> None:
    scheduled_rows = [
        _pad_row([None, None, None, None, None, "Period", "Order Status", "Company"], 18),
        _pad_row([None, None, None, None, None, "Year", "Year", "Year"], 18),
        _pad_row([None, None, None, None, None, "Order Type", "Order Type", "Order Type"], 18),
        _pad_row([None, None, None, None, None, "Line Category Code", "Line Category Code", "Line Category Code"], 18),
        _pad_row([None, None, None, None, None, "Actual", "Actual", "Actual"], 18),
        _pad_row([None, None, None, None, None, "SCH_SHP_DT_JAN_2026", "SCH_SHP_DT_FEB_2026", "SCH_SHP_DT_2026"], 18),
        _pad_row(["D100", "Americas", "Location", "Prod_204", "Quantity_Ordered", 10, 12, 22], 18),
        _pad_row(["D100", "Americas", "Location", "Prod_204", "SO_Extended_Amount", 1000, 1200, 2200], 18),
        _pad_row(["D300", "Americas", "Location", "Prod_21500", "Quantity_Ordered", 3, 4, 7], 18),
    ]
    unscheduled_rows = [
        _pad_row([None, None, None, None, None, "Period", "Dates"], 17),
        _pad_row([None, None, None, None, None, "Year", "Year"], 17),
        _pad_row([None, None, None, None, None, "Order Type", "Order Type"], 17),
        _pad_row([None, None, None, None, None, "Line Category Code", "Line Category Code"], 17),
        _pad_row([None, None, None, None, None, "BOOKED - NOT SCHEDULED", "ENTERED"], 17),
        _pad_row(["D100", "Americas", "Location", "Prod_204", "Quantity_Ordered", 7, 2], 17),
        _pad_row(["D300", "Americas", "Location", "Prod_21500", "SO_Extended_Amount", 150, 25], 17),
    ]
    scheduled_warranty_rows = [
        _pad_row([None, None, None, None, None, "Period", "Order Status", "Company"], 18),
        _pad_row([None, None, None, None, None, "Year", "Year", "Year"], 18),
        _pad_row([None, None, None, None, None, "Order Type - SOP", "Order Type - SOP", "Order Type - SOP"], 18),
        _pad_row([None, None, None, None, None, "ORDER", "ORDER", "ORDER"], 18),
        _pad_row([None, None, None, None, None, "Actual", "Actual", "Actual"], 18),
        _pad_row([None, None, None, None, None, "SCH_SHP_DT_JAN_2026", "SCH_SHP_DT_FEB_2026", "SCH_SHP_DT_2026"], 18),
        _pad_row(["D300", "Americas", "Location", "Prod_21500", "Quantity_Ordered", 1, 2, 3], 18),
    ]
    unscheduled_warranty_rows = [
        _pad_row([None, None, None, None, None, "Period", "Dates"], 17),
        _pad_row([None, None, None, None, None, "Year", "Year"], 17),
        _pad_row([None, None, None, None, None, "Order Type - SOP", "Order Type - SOP"], 17),
        _pad_row([None, None, None, None, None, "ORDER", "ORDER"], 17),
        _pad_row([None, None, None, None, None, "BOOKED - NOT SCHEDULED", "ENTERED"], 17),
        _pad_row([None, None, None, None, None, None, None], 17),
        _pad_row(["D300", "Americas", "Location", "Prod_21500", "SO_Extended_Amount", 15, 5], 17),
    ]

    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        pd.DataFrame(scheduled_rows).to_excel(writer, sheet_name="Scheduled Shipments", header=False, index=False)
        pd.DataFrame(unscheduled_rows).to_excel(writer, sheet_name="Unscheduled Shipments", header=False, index=False)
        pd.DataFrame(scheduled_warranty_rows).to_excel(writer, sheet_name="Scheduled w Warranty", header=False, index=False)
        pd.DataFrame(unscheduled_warranty_rows).to_excel(writer, sheet_name="Unscheduled w Warranty", header=False, index=False)


def _write_catalog(path: Path) -> None:
    pd.DataFrame(
        [
            {
                "group_key": "204",
                "business_unit_code": "D100",
                "sku_list": "Prod_204",
                "salesforce_feature_mode": "quantity",
            },
            {
                "group_key": "21500",
                "business_unit_code": "D300",
                "sku_list": "Prod_21500",
                "salesforce_feature_mode": "quantity",
            },
        ]
    ).to_excel(path, index=False)


def _write_casework_split_workbook(path: Path) -> None:
    """Workbook where D200 casework arrives as a single 'Total Casework' product
    with the Artizan/Synthesis split carried in the location column (the post
    May-2026 Essbase report shape)."""
    scheduled_rows = [
        _pad_row([None, None, None, None, None, "Period", "Order Status", "Company"], 18),
        _pad_row([None, None, None, None, None, "Year", "Year", "Year"], 18),
        _pad_row([None, None, None, None, None, "Order Type", "Order Type", "Order Type"], 18),
        _pad_row([None, None, None, None, None, "Line Category Code", "Line Category Code", "Line Category Code"], 18),
        _pad_row([None, None, None, None, None, "Actual", "Actual", "Actual"], 18),
        _pad_row([None, None, None, None, None, "SCH_SHP_DT_JAN_2026", "SCH_SHP_DT_FEB_2026", "SCH_SHP_DT_2026"], 18),
        _pad_row(["D200", "Americas", "          Loc1020", "     Total Casework", "SO_Extended_Amount", 100, 200, 300], 18),
        _pad_row(["D200", "Americas", "          Loc1080", "     Total Casework", "SO_Extended_Amount", 11, 22, 33], 18),
    ]
    empty_unscheduled = [
        _pad_row([None, None, None, None, None, "Period", "Dates"], 17),
        _pad_row([None, None, None, None, None, "Year", "Year"], 17),
        _pad_row([None, None, None, None, None, "Order Type", "Order Type"], 17),
        _pad_row([None, None, None, None, None, "Line Category Code", "Line Category Code"], 17),
        _pad_row([None, None, None, None, None, "BOOKED - NOT SCHEDULED", "ENTERED"], 17),
    ]
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        pd.DataFrame(scheduled_rows).to_excel(writer, sheet_name="Scheduled Shipments", header=False, index=False)
        pd.DataFrame(empty_unscheduled).to_excel(writer, sheet_name="Unscheduled Shipments", header=False, index=False)


def _write_casework_catalog(path: Path) -> None:
    pd.DataFrame(
        [
            {"group_key": "Artizan Casework", "business_unit_code": "D200", "sku_list": "Artizan Casework", "salesforce_feature_mode": "dollars"},
            {"group_key": "Synthesis Casework", "business_unit_code": "D200", "sku_list": "Synthesis Casework", "salesforce_feature_mode": "dollars"},
            {"group_key": "CASEWORK", "business_unit_code": "D200", "sku_list": "Total Casework", "salesforce_feature_mode": "dollars"},
        ]
    ).to_excel(path, index=False)


class TestCaseworkLocationSplit(unittest.TestCase):
    def test_resolve_split_product_maps_d200_casework_by_location(self) -> None:
        rsp = shipments_loader._resolve_split_product
        self.assertEqual(rsp("D200", "          Loc1020", "     Total Casework"), "Artizan Casework")
        self.assertEqual(rsp("D200", "          Loc1080", "     Total Casework"), "Synthesis Casework")
        # DIVISION normalizes to D200
        self.assertEqual(rsp("DIVISION", "Loc1020", "Total Casework"), "Artizan Casework")
        # Non-casework, other BUs, and aggregate 'Location' rows pass through unchanged.
        self.assertEqual(rsp("D200", "Loc1020", "Prod_204"), "Prod_204")
        self.assertEqual(rsp("D100", "Location", "     Total Casework"), "     Total Casework")
        self.assertEqual(rsp("D200", "Location", "     Total Casework"), "     Total Casework")

    def test_scheduled_d200_casework_splits_into_two_skus(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            shipments_path = base / "Shipments (scheduled and unscheduled).xlsx"
            catalog_path = base / "product_catalog_master.xlsx"
            _write_casework_split_workbook(shipments_path)
            _write_casework_catalog(catalog_path)
            catalog_maps = shipments_loader.build_catalog_maps(catalog_path)
            valid, invalid = shipments_loader.load_scheduled_sheet(
                shipments_path, "Scheduled Shipments", "without_warranty", 5, 6, catalog_maps, {}
            )

        self.assertEqual(int(len(invalid)), 0)
        codes = {row["product_code"] for _, row in valid.iterrows()}
        # The two locations must NOT collapse into a single combined "CASEWORK" code.
        self.assertEqual(len(codes), 2)
        self.assertNotIn("CASEWORK", codes)
        by_code_month = {
            (row["product_code"], str(pd.Timestamp(row["shipment_month"]).date())): float(row["shipment_value"])
            for _, row in valid.iterrows()
        }
        artizan = shipments_loader.map_group_key("Artizan Casework", "D200", catalog_maps)
        synthesis = shipments_loader.map_group_key("Synthesis Casework", "D200", catalog_maps)
        self.assertAlmostEqual(by_code_month[(artizan, "2026-01-01")], 100.0)
        self.assertAlmostEqual(by_code_month[(artizan, "2026-02-01")], 200.0)
        self.assertAlmostEqual(by_code_month[(synthesis, "2026-01-01")], 11.0)
        self.assertAlmostEqual(by_code_month[(synthesis, "2026-02-01")], 22.0)


class _FakeCursor:
    def __init__(self) -> None:
        self.commands: list[tuple[str, tuple]] = []
        self.insert_rows: dict[str, list[tuple]] = {"scheduled": [], "unscheduled": []}
        self.fast_executemany = False

    def execute(self, sql: str, *params) -> None:
        self.commands.append((sql, params))

    def executemany(self, sql: str, rows: list[tuple]) -> None:
        self.commands.append((sql, ()))
        target = "scheduled" if "fact_shipments_scheduled_monthly" in sql else "unscheduled"
        self.insert_rows[target].extend(rows)

    def fetchone(self):
        return (1,)


class _FakeConnection:
    def __init__(self) -> None:
        self.cursor_obj = _FakeCursor()
        self.commits = 0

    def cursor(self) -> _FakeCursor:
        return self.cursor_obj

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        return None

    def close(self) -> None:
        return None


class TestShipmentsLoader(unittest.TestCase):
    def test_load_shipments_workbook_normalizes_scheduled_and_unscheduled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            shipments_path = base / "Shipments (scheduled and unscheduled).xlsx"
            catalog_path = base / "product_catalog_master.xlsx"
            _write_shipments_workbook(shipments_path)
            _write_catalog(catalog_path)

            (
                scheduled,
                scheduled_invalid,
                unscheduled,
                unscheduled_invalid,
                row_counts,
                invalid_counts,
            ) = shipments_loader.load_shipments_workbook(shipments_path, catalog_path)

        self.assertEqual(int(len(scheduled_invalid)), 0)
        self.assertEqual(int(len(unscheduled_invalid)), 0)
        self.assertEqual(row_counts["Scheduled Shipments"], 6)
        self.assertEqual(row_counts["Unscheduled Shipments"], 4)
        self.assertEqual(row_counts["Scheduled w Warranty"], 2)
        self.assertEqual(row_counts["Unscheduled w Warranty"], 2)
        self.assertEqual(invalid_counts["Scheduled Shipments"], 0)
        scheduled_keys = {
            (row["product_code"], row["bu_code"], str(pd.Timestamp(row["shipment_month"]).date()), row["shipment_measure"], row["warranty_scope"]): row
            for _, row in scheduled.iterrows()
        }
        unscheduled_keys = {
            (row["product_code"], row["bu_code"], row["bucket_name"], row["shipment_measure"], row["warranty_scope"]): row
            for _, row in unscheduled.iterrows()
        }
        self.assertAlmostEqual(float(scheduled_keys[("204", "D100", "2026-01-01", "quantity", "without_warranty")]["shipment_value"]), 10.0)
        self.assertAlmostEqual(float(scheduled_keys[("21500", "D300", "2026-02-01", "quantity", "with_warranty")]["shipment_value"]), 2.0)
        self.assertEqual(scheduled_keys[("204", "D100", "2026-02-01", "quantity", "without_warranty")]["uom_reference"], "quantity")
        self.assertAlmostEqual(float(unscheduled_keys[("204", "D100", "BOOKED_NOT_SCHEDULED", "quantity", "without_warranty")]["shipment_value"]), 7.0)
        self.assertAlmostEqual(float(unscheduled_keys[("21500", "D300", "ENTERED", "dollars", "with_warranty")]["shipment_value"]), 5.0)

    def test_main_replaces_only_matching_snapshot_slice(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            shipments_path = base / "Shipments (scheduled and unscheduled).xlsx"
            catalog_path = base / "product_catalog_master.xlsx"
            _write_shipments_workbook(shipments_path)
            _write_catalog(catalog_path)
            fake_conn = _FakeConnection()

            argv = [
                "load_shipments_only_to_sql.py",
                "--server",
                "TEST_SERVER",
                "--shipments-file",
                str(shipments_path),
                "--snapshot-month",
                "2026-03",
            ]
            with patch.object(sys, "argv", argv):
                with patch.object(shipments_loader, "PRODUCT_CATALOG_PATH", catalog_path):
                    with patch.object(shipments_loader, "connect", return_value=fake_conn):
                        shipments_loader.main()

        delete_params = [
            params
            for cmd, params in fake_conn.cursor_obj.commands
            if "DELETE FROM dbo.fact_shipments_scheduled_monthly" in cmd or "DELETE FROM dbo.fact_shipments_unscheduled_snapshot" in cmd
        ]
        self.assertEqual(delete_params[0], ("Shipments (scheduled and unscheduled).xlsx", "2026-03-01"))
        self.assertEqual(delete_params[1], ("Shipments (scheduled and unscheduled).xlsx", "2026-03-01"))
        self.assertEqual(len(fake_conn.cursor_obj.insert_rows["scheduled"]), 8)
        self.assertEqual(len(fake_conn.cursor_obj.insert_rows["unscheduled"]), 6)
        self.assertGreaterEqual(fake_conn.commits, 1)

    def test_refresh_wrapper_invokes_shipments_workbook(self) -> None:
        argv = ["refresh_essbase_inputs.py", "--password", "secret"]
        with patch.object(sys, "argv", argv):
            with patch.object(refresh_inputs, "refresh_workbook") as refresh_workbook:
                refresh_inputs.main()

        workbook_calls = [call.args[0] for call in refresh_workbook.call_args_list]
        self.assertIn("Shipments (scheduled and unscheduled).xlsx", workbook_calls)


if __name__ == "__main__":
    unittest.main()
