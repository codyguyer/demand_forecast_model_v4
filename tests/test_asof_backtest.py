from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.analysis import score_asof_backtest as scorer
from scripts.analysis.build_asof_snapshot import build_snapshot
from scripts.analysis.run_asof_backtest import _as_of_month, _restore_handoffs


def _write_xlsx(path: Path, df: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_excel(path, index=False, sheet_name="Sheet1")


def _make_source_repo(root: Path) -> None:
    months = pd.date_range("2025-01-01", "2025-12-01", freq="MS")
    actuals = pd.DataFrame(
        {
            "Product": ["224"] * len(months),
            "Division": ["D100"] * len(months),
            "Month": months,
            "Actuals": np.arange(1, len(months) + 1, dtype=float),
            "Bookings": np.arange(1, len(months) + 1, dtype=float) * 2,
        }
    )
    _write_xlsx(root / "data" / "raw" / "all_products_actuals_and_bookings.xlsx", actuals)

    summary = pd.DataFrame(
        {
            "Month": months,
            "group_key": ["224"] * len(months),
            "BU": ["D100"] * len(months),
            "Open_Opportunities": np.arange(len(months), dtype=float),
        }
    )
    _write_xlsx(
        root / "data" / "processed" / "salesforce" / "Salesforce Pipeline Monthly Summary.xlsx",
        summary,
    )

    pipe_2025 = pd.DataFrame(
        {
            "Month": months,
            "Product Code": ["224"] * len(months),
            "Business Unit": ["D100"] * len(months),
            "Quantity": np.ones(len(months)),
        }
    )
    _write_xlsx(root / "data" / "raw" / "salesforce" / "Merged Salesforce Pipeline 2025.xlsx", pipe_2025)

    pipe_2026 = pipe_2025.copy()
    pipe_2026["Month"] = pd.date_range("2026-01-01", periods=len(months), freq="MS")
    _write_xlsx(root / "data" / "raw" / "salesforce" / "Merged Salesforce Pipeline 2026.xlsx", pipe_2026)

    _write_xlsx(
        root / "data" / "raw" / "product_catalog_master.xlsx",
        pd.DataFrame({"group_key": ["224"], "business_unit_code": ["D100"]}),
    )
    (root / "data" / "raw" / "sf_product_reference_key.csv").write_text(
        "business_unit_code,salesforce_product_name,group_key\nD100,Exam Table,224\n",
        encoding="utf-8",
    )
    _write_xlsx(
        root / "data" / "raw" / "sarima_order_overrides.xlsx",
        pd.DataFrame({"Product": ["225"], "Division": ["D100"]}),
    )


class TestBuildAsofSnapshot(unittest.TestCase):
    def test_truncates_all_month_bearing_files_and_skips_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            snap = Path(tmp) / "snap"
            _make_source_repo(root)

            manifest = build_snapshot("2025-06", root, snap, include_overrides=False)

            self.assertEqual(manifest["as_of_month"], "2025-07")
            actuals = pd.read_excel(snap / "data" / "raw" / "all_products_actuals_and_bookings.xlsx")
            self.assertEqual(len(actuals), 6)
            self.assertTrue((pd.to_datetime(actuals["Month"]) <= pd.Timestamp("2025-06-01")).all())

            summary = pd.read_excel(
                snap / "data" / "processed" / "salesforce" / "Salesforce Pipeline Monthly Summary.xlsx"
            )
            self.assertTrue((pd.to_datetime(summary["Month"]) <= pd.Timestamp("2025-06-01")).all())

            self.assertTrue(
                (snap / "data" / "raw" / "salesforce" / "Merged Salesforce Pipeline 2025.xlsx").exists()
            )
            # 2026 file has no rows at/before cutoff -> must not be written.
            self.assertFalse(
                (snap / "data" / "raw" / "salesforce" / "Merged Salesforce Pipeline 2026.xlsx").exists()
            )
            self.assertFalse(manifest["artifacts"]["Merged Salesforce Pipeline 2026.xlsx"]["written"])

            # Overrides excluded by default for PIT fidelity.
            self.assertFalse((snap / "data" / "raw" / "sarima_order_overrides.xlsx").exists())
            self.assertFalse(manifest["artifacts"]["sarima_order_overrides.xlsx"]["copied"])

    def test_include_overrides_flag_copies_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            snap = Path(tmp) / "snap"
            _make_source_repo(root)
            build_snapshot("2025-06", root, snap, include_overrides=True)
            self.assertTrue((snap / "data" / "raw" / "sarima_order_overrides.xlsx").exists())


class TestRunAsofBacktestHelpers(unittest.TestCase):
    def test_as_of_month_is_cutoff_plus_one(self) -> None:
        self.assertEqual(_as_of_month("2025-05"), "2025-06")
        self.assertEqual(_as_of_month("2025-12"), "2026-01")

    def test_restore_handoffs_copies_done_stage_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cell = Path(tmp) / "cell"
            worktree = Path(tmp) / "wt"
            cell.mkdir()
            (cell / "order_search_summary.xlsx").write_bytes(b"stage1")
            (cell / "multi_sku_engine.xlsx").write_bytes(b"stage2")
            state = {
                "stages": {
                    "1": {"status": "done"},
                    "2": {"status": "failed"},
                }
            }
            _restore_handoffs(state, cell, worktree)
            self.assertTrue((worktree / "data" / "processed" / "order_search_summary.xlsx").exists())
            self.assertFalse((worktree / "data" / "processed" / "multi_sku_engine.xlsx").exists())


class TestScoreAsofBacktest(unittest.TestCase):
    def _build_cell(self, root: Path, variant: str, cutoff: str) -> Path:
        cell = root / variant / cutoff
        cell.mkdir(parents=True)
        months = pd.date_range("2025-06-01", periods=4, freq="MS")
        rows = []
        for model, rec in (("BLENDED_SOFTMAX", False), ("ETS_baseline", True)):
            for m in months:
                rows.append(
                    {
                        "product_id": "224",
                        "bu_id": "D100",
                        "forecast_month": m.strftime("%m/%d/%Y"),
                        "model_type": model,
                        "forecast_value": 110.0 if model == "BLENDED_SOFTMAX" else 90.0,
                        "recommended_model": rec,
                        "model_status": "ok",
                    }
                )
        # A second SKU without a blend row: falls back to recommended.
        for m in months:
            rows.append(
                {
                    "product_id": "225",
                    "bu_id": "D100",
                    "forecast_month": m.strftime("%m/%d/%Y"),
                    "model_type": "SBA",
                    "forecast_value": 50.0,
                    "recommended_model": True,
                    "model_status": "ok",
                }
            )
        pd.DataFrame(rows).to_parquet(cell / "forecast_library.parquet", index=False)
        return cell

    def test_score_cell_blend_preferred_and_wape_math(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_root = scorer.BACKTESTS_ROOT
            scorer.BACKTESTS_ROOT = root
            try:
                cell = self._build_cell(root, "baseline", "2025-05")
                months = pd.date_range("2025-06-01", periods=4, freq="MS")
                actuals = pd.DataFrame(
                    {
                        "Product": ["224"] * 4 + ["225"] * 4,
                        "Division": ["D100"] * 8,
                        "Month": list(months) * 2,
                        "Actuals": [100.0] * 4 + [40.0] * 4,
                        "Bookings": [0.0] * 8,
                    }
                )
                actuals_path = root / "actuals.xlsx"
                actuals.to_excel(actuals_path, index=False)

                summary = scorer.score_cell(
                    "baseline", "2025-05", actuals_path, score_through="2025-09"
                )
                # SKU 224 scored on BLEND (110 vs 100 -> abs err 10/mo);
                # SKU 225 scored on recommended SBA (50 vs 40 -> abs err 10/mo).
                # pooled WAPE = (4*10 + 4*10) / (4*100 + 4*40) = 80 / 560
                self.assertAlmostEqual(summary["pooled_wape"], 80.0 / 560.0, places=9)
                self.assertEqual(summary["sku_count"], 2)
                per_sku = pd.read_csv(cell / "wape_by_sku.csv", dtype={"product": str})
                scored_224 = per_sku[per_sku["product"] == "224"]["scored_series"].iloc[0]
                self.assertEqual(scored_224, "BLENDED_SOFTMAX")
                scored_225 = per_sku[per_sku["product"] == "225"]["scored_series"].iloc[0]
                self.assertTrue(scored_225.startswith("RECOMMENDED:"))
                # Flat forecast paths -> zero spike metric.
                self.assertAlmostEqual(summary["max_sku_spike_metric"], 0.0, places=9)
            finally:
                scorer.BACKTESTS_ROOT = old_root

    def test_compare_emits_delta_table_and_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_root = scorer.BACKTESTS_ROOT
            scorer.BACKTESTS_ROOT = root
            try:
                months = pd.date_range("2025-06-01", periods=4, freq="MS")
                actuals = pd.DataFrame(
                    {
                        "Product": ["224"] * 4 + ["225"] * 4,
                        "Division": ["D100"] * 8,
                        "Month": list(months) * 2,
                        "Actuals": [100.0] * 4 + [40.0] * 4,
                        "Bookings": [0.0] * 8,
                    }
                )
                actuals_path = root / "actuals.xlsx"
                actuals.to_excel(actuals_path, index=False)

                self._build_cell(root, "baseline", "2025-05")
                self._build_cell(root, "expA", "2025-05")
                scorer.score_cell("baseline", "2025-05", actuals_path, "2025-09")
                scorer.score_cell("expA", "2025-05", actuals_path, "2025-09")

                out = root / "report"
                table = scorer.compare_cells(["baseline", "expA"], ["2025-05"], out)
                self.assertTrue((out / "wape_delta_table.csv").exists())
                self.assertTrue((out / "sku_regressions.csv").exists())
                pooled = table[table["cutoff"] == "ALL"]
                self.assertEqual(len(pooled), 2)
                # Identical cells -> identical pooled WAPE, no regressions.
                self.assertAlmostEqual(
                    float(pooled["pooled_wape"].iloc[0]),
                    float(pooled["pooled_wape"].iloc[1]),
                    places=12,
                )
                regressions = pd.read_csv(out / "sku_regressions.csv")
                self.assertEqual(len(regressions), 0)
            finally:
                scorer.BACKTESTS_ROOT = old_root


if __name__ == "__main__":
    unittest.main()
