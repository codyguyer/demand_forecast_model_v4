"""Tests for scripts/sql/export_forecast_upload_csv.py.

Covers the Stats_Model_Forecast.xlsx publish (layout contract the S&OP planning
files link to), the publish-path resolution precedence, and the atomic-replace
behaviour when Excel holds the target open. No database access: the frame is
synthetic and fetch_upload_view is never called.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd
from openpyxl import load_workbook

import scripts.sql.export_forecast_upload_csv as export_mod

EXTRA_COLUMNS = (
    "forecast_confidence_tier",
    "forecast_confidence_wape",
    "forecast_confidence_window_start",
    "forecast_confidence_window_end",
)


def _tmp_files(folder: Path) -> list[Path]:
    return sorted(folder.glob("*.tmp"))


def _frame(n: int = 3, *, extra: bool = True) -> pd.DataFrame:
    cols = list(export_mod.PLANNING_LINK_COLUMNS) + (list(EXTRA_COLUMNS) if extra else [])
    rows = []
    for i in range(n):
        month = pd.Timestamp(2026, 9 + i, 1)
        row = {c: None for c in cols}
        row.update(
            {
                "product_bu_forecast_month_version": f"SKU-{i}|D100|{month:%b %y}|current",
                "product_code": f"SKU-{i}",
                "bu_code": "D100",
                "forecast_month": month,
                "model_type": "BLEND",
                "forecast_value": 10.5 + i,
                "lower_ci": np.nan,
                "model_status": "ok",
                "run_id": "RUN_TEST",
                "training_start": pd.Timestamp(2022, 1, 1),
                "training_end": pd.Timestamp(2026, 7, 1),
                "horizon_months_ahead": i + 1,
                "recommended_model": True,
                "source_file": "forecast_library.parquet",
                "source_row_number": 100 + i,
                "load_batch_id": "batch",
                "load_dtm": pd.Timestamp(2026, 9, 1, 12, 31, 16, 500000),
                "forecast_version": "current",
                "forecast_confidence_note": "55 months - High confidence",
            }
        )
        if extra:
            row.update(
                {
                    "forecast_confidence_tier": "High",
                    "forecast_confidence_wape": 0.12,
                    "forecast_confidence_window_start": pd.Timestamp(2026, 6, 1),
                    "forecast_confidence_window_end": pd.NaT,
                }
            )
        rows.append(row)
    df = pd.DataFrame(rows, columns=cols)
    for c in ("forecast_month", "training_start", "training_end", "load_dtm"):
        df[c] = pd.to_datetime(df[c])
    if extra:
        for c in ("forecast_confidence_window_start", "forecast_confidence_window_end"):
            df[c] = pd.to_datetime(df[c])
    df["recommended_model"] = df["recommended_model"].astype(bool)
    df["horizon_months_ahead"] = df["horizon_months_ahead"].astype("int64")
    return df


class TestWriteStatsModelWorkbook(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.target = self.dir / "Stats_Model_Forecast.xlsx"
        self.backup = self.dir / "backup" / "Stats_Model_Forecast.prev.xlsx"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_layout_contract_sheet_table_header_and_values(self) -> None:
        df = _frame(3)
        export_mod.write_stats_model_workbook(df, self.target, backup_path=self.backup)

        wb = load_workbook(self.target)
        self.assertEqual(wb.sheetnames, ["Forecast_Data"])
        ws = wb["Forecast_Data"]
        self.assertIn("vw_forecast_upload_monthly", ws.tables)
        table = ws.tables["vw_forecast_upload_monthly"]
        self.assertEqual(table.ref, "A1:AJ4")  # 36 cols, header + 3 rows
        self.assertEqual(table.tableStyleInfo.name, "TableStyleMedium7")

        header = [c.value for c in ws[1]]
        self.assertEqual(header[:32], list(export_mod.PLANNING_LINK_COLUMNS))
        self.assertEqual(header[32:], list(EXTRA_COLUMNS))
        # The planning links read A (key) and H (forecast_value) by letter.
        self.assertEqual(ws["A2"].value, "SKU-0|D100|Sep 26|current")
        self.assertEqual(ws["H2"].value, 10.5)
        self.assertEqual(ws["AF2"].value, "55 months - High confidence")
        self.assertEqual(ws["AG2"].value, "High")

    def test_dates_are_real_datetimes_and_nan_is_blank(self) -> None:
        df = _frame(2)
        export_mod.write_stats_model_workbook(df, self.target, backup_path=self.backup)
        ws = load_workbook(self.target)["Forecast_Data"]

        self.assertIsInstance(ws["D2"].value, datetime)  # forecast_month
        self.assertEqual(ws["D2"].value, datetime(2026, 9, 1))
        self.assertEqual(ws["D2"].number_format, export_mod.DATE_ONLY_FORMAT)
        self.assertEqual(ws["AC2"].number_format, export_mod.DATETIME_FORMAT)  # load_dtm
        self.assertEqual(ws["AC2"].value, datetime(2026, 9, 1, 12, 31, 16, 500000))
        self.assertIsNone(ws["I2"].value)  # lower_ci NaN -> blank
        self.assertIsNone(ws["F2"].value)  # model_label None -> blank
        self.assertIsNone(ws["AJ2"].value)  # NaT -> blank
        self.assertIs(ws["Y2"].value, True)  # recommended_model bool
        self.assertEqual(ws["X2"].value, 1)  # horizon int, not numpy
        self.assertIsInstance(ws["X2"].value, int)

    def test_column_contract_guard_refuses_reordered_view(self) -> None:
        df = _frame(2)
        cols = list(df.columns)
        cols[1], cols[2] = cols[2], cols[1]  # swap product_code / bu_code
        with self.assertRaises(RuntimeError) as ctx:
            export_mod.write_stats_model_workbook(df[cols], self.target, backup_path=self.backup)
        self.assertIn("column letter", str(ctx.exception))
        self.assertIn("col 2", str(ctx.exception))
        self.assertFalse(self.target.exists())

    def test_column_contract_guard_refuses_missing_column(self) -> None:
        df = _frame(2).drop(columns=["transition_label"])
        with self.assertRaises(RuntimeError):
            export_mod.write_stats_model_workbook(df, self.target, backup_path=self.backup)

    def test_exact_32_columns_still_allowed(self) -> None:
        df = _frame(2, extra=False)
        export_mod.write_stats_model_workbook(df, self.target, backup_path=self.backup)
        ws = load_workbook(self.target)["Forecast_Data"]
        self.assertEqual(ws.tables["vw_forecast_upload_monthly"].ref, "A1:AF3")

    def test_missing_publish_folder_is_an_error_not_a_mkdir(self) -> None:
        missing = self.dir / "not-synced" / "Stats_Model_Forecast.xlsx"
        with self.assertRaises(FileNotFoundError):
            export_mod.write_stats_model_workbook(_frame(1), missing, backup_path=None)
        self.assertFalse(missing.parent.exists())

    def test_existing_target_is_backed_up_then_replaced_atomically(self) -> None:
        self.target.write_bytes(b"old workbook bytes")
        export_mod.write_stats_model_workbook(_frame(2), self.target, backup_path=self.backup)
        self.assertEqual(self.backup.read_bytes(), b"old workbook bytes")
        self.assertEqual(_tmp_files(self.dir), [])
        load_workbook(self.target)  # the replacement is a valid workbook

    def test_locked_target_keeps_old_file_and_removes_tmp(self) -> None:
        self.target.write_bytes(b"old workbook bytes")

        real_replace = export_mod.os.replace

        def locked_replace(src, dst):
            if Path(dst) == self.target:  # only the published workbook is "open in Excel"
                raise PermissionError("locked")
            real_replace(src, dst)

        with patch.object(export_mod.os, "replace", side_effect=locked_replace):
            with patch.object(export_mod.time, "sleep") as sleep:
                with self.assertRaises(PermissionError) as ctx:
                    export_mod.write_stats_model_workbook(
                        _frame(2), self.target, backup_path=self.backup
                    )
        self.assertIn("close it in Excel", str(ctx.exception))
        self.assertEqual(sleep.call_count, export_mod.REPLACE_ATTEMPTS - 1)
        self.assertEqual(self.target.read_bytes(), b"old workbook bytes")
        self.assertEqual(self.backup.read_bytes(), b"old workbook bytes")  # backup staged before replace
        self.assertEqual(_tmp_files(self.dir) + _tmp_files(self.backup.parent), [])

    def test_blank_or_case_duplicate_headers_are_rejected(self) -> None:
        df = _frame(1)
        blank = df.copy()
        blank.columns = list(df.columns[:-1]) + [""]
        with self.assertRaises(RuntimeError) as ctx:
            export_mod.write_stats_model_workbook(blank, self.target, backup_path=None)
        self.assertIn("blank column header", str(ctx.exception))
        dup = df.copy()
        dup.columns = list(df.columns[:-1]) + ["Forecast_Value"]  # case-insensitive dup of col H
        with self.assertRaises(RuntimeError) as ctx:
            export_mod.write_stats_model_workbook(dup, self.target, backup_path=None)
        self.assertIn("duplicated column headers", str(ctx.exception))
        self.assertFalse(self.target.exists())

    def test_formula_like_strings_stay_text(self) -> None:
        df = _frame(1)
        df.loc[0, "regressor_names"] = "=SUM(1,2)"
        df.columns = list(df.columns[:-1]) + ["=1+1"]  # formula-like appended header
        export_mod.write_stats_model_workbook(df, self.target, backup_path=None)
        ws = load_workbook(self.target)["Forecast_Data"]
        self.assertEqual(ws["Q2"].value, "=SUM(1,2)")
        self.assertEqual(ws["Q2"].data_type, "s")
        self.assertEqual(ws["AJ1"].value, "=1+1")
        self.assertEqual(ws["AJ1"].data_type, "s")

    def test_raw_numpy_datetime64_is_written_as_datetime(self) -> None:
        self.assertEqual(
            export_mod._excel_value(np.datetime64("2026-09-01T00:00:00.000000000")),
            datetime(2026, 9, 1),
        )
        self.assertEqual(export_mod._excel_value(np.int64(7)), 7)
        self.assertIs(export_mod._excel_value(np.bool_(True)), True)
        self.assertIsNone(export_mod._excel_value(pd.NA))

    def test_save_failure_leaves_target_backup_and_no_tmp(self) -> None:
        self.target.write_bytes(b"old workbook bytes")
        self.backup.parent.mkdir(parents=True)
        self.backup.write_bytes(b"previous backup")
        with patch("openpyxl.workbook.workbook.Workbook.save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                export_mod.write_stats_model_workbook(_frame(1), self.target, backup_path=self.backup)
        self.assertEqual(self.target.read_bytes(), b"old workbook bytes")
        self.assertEqual(self.backup.read_bytes(), b"previous backup")  # staged only after save
        self.assertEqual(_tmp_files(self.dir) + _tmp_files(self.backup.parent), [])

    def test_two_invocations_use_distinct_staging_names(self) -> None:
        a = export_mod._staging_path(self.target)
        b = export_mod._staging_path(self.target)
        self.assertNotEqual(a, b)
        self.assertEqual(a.parent, self.target.parent)
        self.assertTrue(a.name.startswith("Stats_Model_Forecast.xlsx.") and a.suffix == ".tmp")


class TestPublishYearWarning(unittest.TestCase):
    def test_warns_when_year_folder_is_not_this_year(self) -> None:
        path = Path(r"C:/x/S&OP Demand Planning - Documents/2026/Support Files/Stats_Model_Forecast.xlsx")
        msg = export_mod.warn_if_publish_year_mismatch(path, today=datetime(2027, 1, 5))
        self.assertIsNotNone(msg)
        self.assertIn("2027", msg)
        self.assertIn("in a 2026 folder", msg)
        # an unrelated ancestor containing the current year must not suppress the warning
        noisy = Path(r"C:/archive2027/S&OP Demand Planning - Documents/2026/Support Files/Stats_Model_Forecast.xlsx")
        self.assertIsNotNone(export_mod.warn_if_publish_year_mismatch(noisy, today=datetime(2027, 1, 5)))

    def test_silent_when_year_matches_or_no_year_folder(self) -> None:
        path = Path(r"C:/x/S&OP Demand Planning - Documents/2026/Support Files/Stats_Model_Forecast.xlsx")
        self.assertIsNone(export_mod.warn_if_publish_year_mismatch(path, today=datetime(2026, 9, 15)))
        self.assertIsNone(
            export_mod.warn_if_publish_year_mismatch(Path("C:/x/Stats_Model_Forecast.xlsx"), today=datetime(2027, 1, 5))
        )


class TestWriteUploadCsv(unittest.TestCase):
    def test_csv_keeps_date_only_rendering_and_leaves_frame_untouched(self) -> None:
        df = _frame(2)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "forecast_upload_monthly.csv"
            export_mod.write_upload_csv(df, out)
            text = out.read_text(encoding="utf-8-sig").splitlines()
            self.assertTrue(text[0].startswith("product_bu_forecast_month_version,product_code"))
            self.assertIn(",2026-09-01,", text[1])
            self.assertEqual(_tmp_files(Path(tmp)), [])
        # the xlsx writer needs real datetimes afterwards, so the input frame must be untouched
        self.assertTrue(pd.api.types.is_datetime64_any_dtype(df["forecast_month"]))


class TestResolvePublishXlsxPath(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.cfg = self.dir / ".local" / "forecast_publish.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_cfg(self, value) -> None:
        self.cfg.parent.mkdir(parents=True, exist_ok=True)
        self.cfg.write_text(
            json.dumps({export_mod.PUBLISH_CONFIG_KEY: value}), encoding="utf-8"
        )

    def test_cli_wins_over_config(self) -> None:
        self._write_cfg(str(self.dir / "from-config.xlsx"))
        got = export_mod.resolve_publish_xlsx_path(
            str(self.dir / "from-cli.xlsx"), config_path=self.cfg
        )
        self.assertEqual(got, (self.dir / "from-cli.xlsx").resolve())

    def test_config_used_when_no_cli(self) -> None:
        self._write_cfg(str(self.dir / "from-config.xlsx"))
        got = export_mod.resolve_publish_xlsx_path(None, config_path=self.cfg)
        self.assertEqual(got, (self.dir / "from-config.xlsx").resolve())

    def test_none_when_nothing_configured(self) -> None:
        self.assertIsNone(export_mod.resolve_publish_xlsx_path(None, config_path=self.cfg))

    def test_empty_config_value_means_skip(self) -> None:
        self._write_cfg("")
        self.assertIsNone(export_mod.resolve_publish_xlsx_path(None, config_path=self.cfg))

    def test_disabled_overrides_everything(self) -> None:
        self._write_cfg(str(self.dir / "from-config.xlsx"))
        self.assertIsNone(
            export_mod.resolve_publish_xlsx_path(
                str(self.dir / "from-cli.xlsx"), disabled=True, config_path=self.cfg
            )
        )


class TestExportDriver(unittest.TestCase):
    def test_driver_writes_csv_and_workbook_from_one_fetch(self) -> None:
        df = _frame(2)
        with tempfile.TemporaryDirectory() as tmp:
            csv_out = Path(tmp) / "forecast_upload_monthly.csv"
            xlsx_out = Path(tmp) / "Stats_Model_Forecast.xlsx"
            with patch.object(export_mod, "fetch_upload_view", return_value=df) as fetch:
                with patch.object(export_mod, "DEFAULT_BACKUP_PATH", Path(tmp) / "prev.xlsx"):
                    n = export_mod.export_forecast_upload_csv(
                        server="s",
                        database="d",
                        driver="drv",
                        output_path=csv_out,
                        publish_xlsx_path=xlsx_out,
                    )
            self.assertEqual(n, 2)
            self.assertEqual(fetch.call_count, 1)
            self.assertTrue(csv_out.exists())
            self.assertTrue(xlsx_out.exists())

    def test_driver_skips_workbook_when_no_path(self) -> None:
        df = _frame(2)
        with tempfile.TemporaryDirectory() as tmp:
            csv_out = Path(tmp) / "forecast_upload_monthly.csv"
            with patch.object(export_mod, "fetch_upload_view", return_value=df):
                with patch.object(export_mod, "write_stats_model_workbook") as writer:
                    export_mod.export_forecast_upload_csv(
                        server="s", database="d", driver="drv", output_path=csv_out
                    )
            writer.assert_not_called()
            self.assertTrue(csv_out.exists())

    def test_driver_column_drift_leaves_csv_untouched_when_publishing(self) -> None:
        df = _frame(2)
        cols = list(df.columns)
        cols[1], cols[2] = cols[2], cols[1]
        df = df[cols]
        with tempfile.TemporaryDirectory() as tmp:
            csv_out = Path(tmp) / "forecast_upload_monthly.csv"
            csv_out.write_text("old csv", encoding="utf-8")
            xlsx_out = Path(tmp) / "Stats_Model_Forecast.xlsx"
            with patch.object(export_mod, "fetch_upload_view", return_value=df):
                with self.assertRaises(RuntimeError):
                    export_mod.export_forecast_upload_csv(
                        server="s", database="d", driver="drv", output_path=csv_out, publish_xlsx_path=xlsx_out
                    )
            self.assertEqual(csv_out.read_text(encoding="utf-8"), "old csv")
            self.assertFalse(xlsx_out.exists())
            # CSV-only mode has no planning-link contract and still writes
            with patch.object(export_mod, "fetch_upload_view", return_value=df):
                export_mod.export_forecast_upload_csv(server="s", database="d", driver="drv", output_path=csv_out)
            self.assertNotEqual(csv_out.read_text(encoding="utf-8-sig"), "old csv")

    def test_driver_min_rows_guard_touches_nothing(self) -> None:
        df = _frame(1)
        with tempfile.TemporaryDirectory() as tmp:
            csv_out = Path(tmp) / "forecast_upload_monthly.csv"
            xlsx_out = Path(tmp) / "Stats_Model_Forecast.xlsx"
            with patch.object(export_mod, "fetch_upload_view", return_value=df):
                with self.assertRaises(RuntimeError):
                    export_mod.export_forecast_upload_csv(
                        server="s",
                        database="d",
                        driver="drv",
                        output_path=csv_out,
                        min_rows=5,
                        publish_xlsx_path=xlsx_out,
                    )
            self.assertFalse(csv_out.exists())
            self.assertFalse(xlsx_out.exists())


if __name__ == "__main__":
    unittest.main()
