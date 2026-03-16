from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

import scripts.ingest.refresh_essbase_inputs as refresh_inputs
import scripts.sql.load_budget_only_to_sql as budget_loader


def _write_budget_workbook(path: Path) -> None:
    qty = pd.DataFrame(
        [
            [None, None, None, None, "Inv Qty"],
            ["     Prod_204", "D100", "Jan", "FY25", 100.0],
            ["     Prod_204", "D100", "Jan", "FY25", 20.0],
            ["ITEM_9A599001", "Division", "Feb", "FY25", 30.0],
        ]
    )
    qty_division = pd.DataFrame(
        [
            [None, None, None, None, "Inv Qty"],
            ["ITEM_9A599001", "Division", "Mar", "FY25", 5.0],
        ]
    )
    dollars = pd.DataFrame(
        [
            [None, None, None, None, "Gross Sales"],
            ["Prod_13300", "D100", "Jan", "FY25", 1500.0],
        ]
    )
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        qty.to_excel(writer, sheet_name="Essbase_raw_data_qty", header=False, index=False, startrow=5)
        qty_division.to_excel(writer, sheet_name="Essbase_raw_data_qty (Division)", header=False, index=False, startrow=4)
        dollars.to_excel(writer, sheet_name="Essbase_raw_data_dollars", header=False, index=False, startrow=4)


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
                "group_key": "9A599001",
                "business_unit_code": "D200",
                "sku_list": "ITEM_9A599001",
                "salesforce_feature_mode": "quantity",
            },
            {
                "group_key": "13300",
                "business_unit_code": "D100",
                "sku_list": "Prod_13300",
                "salesforce_feature_mode": "dollars",
            },
        ]
    ).to_excel(path, index=False)


class _FakeCursor:
    def __init__(self) -> None:
        self.commands: list[tuple[str, tuple]] = []
        self.insert_rows: list[tuple] = []
        self._table_exists_result = (1,)
        self.fast_executemany = False

    def execute(self, sql: str, *params) -> None:
        self.commands.append((sql, params))

    def executemany(self, sql: str, rows: list[tuple]) -> None:
        self.commands.append((sql, ()))
        self.insert_rows.extend(rows)

    def fetchone(self):
        return self._table_exists_result


class _FakeConnection:
    def __init__(self) -> None:
        self.cursor_obj = _FakeCursor()
        self.commits = 0
        self.rollbacks = 0

    def cursor(self) -> _FakeCursor:
        return self.cursor_obj

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        return None


class TestBudgetLoader(unittest.TestCase):
    def test_load_budget_sheets_normalizes_measure_keys_and_uom(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            budget_path = base / "Budget_raw_data.xlsx"
            catalog_path = base / "product_catalog_master.xlsx"
            _write_budget_workbook(budget_path)
            _write_catalog(catalog_path)

            valid, invalid, row_counts, invalid_counts = budget_loader.load_budget_sheets(budget_path, catalog_path)

        self.assertEqual(int(len(invalid)), 0)
        self.assertEqual(row_counts["Essbase_raw_data_qty"], 2)
        self.assertEqual(row_counts["Essbase_raw_data_qty (Division)"], 1)
        self.assertEqual(row_counts["Essbase_raw_data_dollars"], 1)
        self.assertEqual(invalid_counts["Essbase_raw_data_qty"], 0)
        key_rows = {
            (row["product_code"], row["bu_code"], str(pd.Timestamp(row["budget_month"]).date()), row["budget_measure"]): row
            for _, row in valid.iterrows()
        }
        self.assertAlmostEqual(float(key_rows[("204", "D100", "2025-01-01", "quantity")]["budget_value"]), 120.0)
        self.assertEqual(key_rows[("9A599001", "D200", "2025-02-01", "quantity")]["uom_reference"], "quantity")
        self.assertEqual(key_rows[("13300", "D100", "2025-01-01", "dollars")]["uom_reference"], "dollars")

    def test_main_replaces_only_matching_snapshot_slice(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            budget_path = base / "Budget_raw_data.xlsx"
            catalog_path = base / "product_catalog_master.xlsx"
            _write_budget_workbook(budget_path)
            _write_catalog(catalog_path)
            fake_conn = _FakeConnection()

            argv = [
                "load_budget_only_to_sql.py",
                "--server",
                "TEST_SERVER",
                "--budget-file",
                str(budget_path),
                "--snapshot-month",
                "2026-03",
            ]
            with patch.object(sys, "argv", argv):
                with patch.object(budget_loader, "PRODUCT_CATALOG_PATH", catalog_path):
                    with patch.object(budget_loader, "connect", return_value=fake_conn):
                        budget_loader.main()

        delete_cmds = [cmd for cmd, _ in fake_conn.cursor_obj.commands if "DELETE FROM dbo.fact_budget_monthly" in cmd]
        self.assertEqual(len(delete_cmds), 1)
        delete_params = [
            params
            for cmd, params in fake_conn.cursor_obj.commands
            if "DELETE FROM dbo.fact_budget_monthly" in cmd
        ][0]
        self.assertEqual(delete_params, ("Budget_raw_data.xlsx", "2026-03-01"))
        self.assertEqual(len(fake_conn.cursor_obj.insert_rows), 4)
        self.assertGreaterEqual(fake_conn.commits, 1)

    def test_refresh_wrapper_invokes_all_three_workbooks_in_order(self) -> None:
        argv = ["refresh_essbase_inputs.py", "--password", "secret"]
        with patch.object(sys, "argv", argv):
            with patch.object(refresh_inputs, "refresh_workbook") as refresh_workbook:
                refresh_inputs.main()

        workbook_calls = [call.args[0] for call in refresh_workbook.call_args_list]
        self.assertEqual(
            workbook_calls,
            [
                "Actuals_raw_data.xlsx",
                "Bookings_raw_data.xlsx",
                "Budget_raw_data.xlsx",
                "Shipments (scheduled and unscheduled).xlsx",
                "Forecasts_raw_data.xlsx",
            ],
        )

    def test_refresh_wrapper_uses_local_credentials_file(self) -> None:
        argv = ["refresh_essbase_inputs.py"]
        with patch.object(sys, "argv", argv):
            with patch.object(refresh_inputs, "load_local_credentials", return_value={"username": "local_user", "password": "local_pass"}):
                with patch.object(refresh_inputs, "refresh_workbook") as refresh_workbook:
                    refresh_inputs.main()

        first_call = refresh_workbook.call_args_list[0]
        self.assertEqual(first_call.args, ("Actuals_raw_data.xlsx", "local_user", "local_pass"))

    def test_parse_snapshot_month_defaults_to_month_start(self) -> None:
        parsed = budget_loader.parse_snapshot_month("2026-07")
        self.assertEqual(parsed, "2026-07-01")


if __name__ == "__main__":
    unittest.main()
