from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd

import scripts.sql.load_to_sql_server as load_to_sql_server
from src.demand_forecast.discontinued import (
    load_discontinued_sku_map,
    normalize_catalog_forecast_status,
)


class TestArchiveStatusControls(unittest.TestCase):
    def test_catalog_archived_rows_drive_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            catalog_dir = base / "data" / "raw"
            catalog_dir.mkdir(parents=True, exist_ok=True)
            pd.DataFrame(
                [
                    {"group_key": "A-095-12-930-166", "business_unit_code": "D100", "forecast_status": "archived"},
                    {"group_key": "204", "business_unit_code": "D100", "forecast_status": ""},
                ]
            ).to_excel(catalog_dir / "product_catalog_master.xlsx", index=False)

            archived = load_discontinued_sku_map(base)

        self.assertEqual(archived, {("A-095-12-930-166", "D100"): "archived"})

    def test_placeholder_catalog_frame_falls_back_to_the_workbook(self) -> None:
        """--disable-salesforce left the callers' empty placeholder frame in place and the
        archive screen raised on it; a column-less frame now means 'read the workbook'."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            catalog_dir = base / "data" / "raw"
            catalog_dir.mkdir(parents=True, exist_ok=True)
            pd.DataFrame(
                [
                    {"group_key": "A-095-12-930-166", "business_unit_code": "D100", "forecast_status": "archived"},
                    {"group_key": "204", "business_unit_code": "D100", "forecast_status": ""},
                ]
            ).to_excel(catalog_dir / "product_catalog_master.xlsx", index=False)

            archived = load_discontinued_sku_map(base, catalog_df=pd.DataFrame())
            no_workbook = load_discontinued_sku_map(base / "missing", catalog_df=pd.DataFrame())

        self.assertEqual(archived, {("A-095-12-930-166", "D100"): "archived"})
        self.assertEqual(no_workbook, {})

    def test_loaded_catalog_with_no_rows_is_still_used(self) -> None:
        empty_but_loaded = pd.DataFrame(columns=["group_key", "business_unit_code", "forecast_status"])
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(load_discontinued_sku_map(Path(td), catalog_df=empty_but_loaded), {})

    def test_catalog_status_overrides_legacy_csv(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            catalog_dir = base / "data" / "raw"
            config_dir = base / "config"
            catalog_dir.mkdir(parents=True, exist_ok=True)
            config_dir.mkdir(parents=True, exist_ok=True)
            pd.DataFrame(
                [
                    {"group_key": "204", "business_unit_code": "D100", "forecast_status": "active"},
                    {"group_key": "A-095-12-930-166", "business_unit_code": "D100", "forecast_status": "archived"},
                ]
            ).to_excel(catalog_dir / "product_catalog_master.xlsx", index=False)
            pd.DataFrame(
                [
                    {"product_code": "204", "bu_code": "D100", "reason": "legacy-discontinued"},
                    {"product_code": "225", "bu_code": "D100", "reason": "legacy-discontinued"},
                ]
            ).to_csv(config_dir / "discontinued_sku_pairs.csv", index=False)

            archived = load_discontinued_sku_map(base)

        self.assertNotIn(("204", "D100"), archived)
        self.assertEqual(archived[("A-095-12-930-166", "D100")], "archived")
        self.assertEqual(archived[("225", "D100")], "legacy-discontinued")

    def test_catalog_defaults_blank_status_to_active(self) -> None:
        raw = pd.DataFrame(
            [
                {
                    "group_key": "204",
                    "business_unit_code": "D100",
                    "business_unit_name": "Medical",
                    "sku_list": "Prod_204",
                    "product_family": "Medical Tables",
                    "marketing_manager": "Owner",
                    "salesforce_feature_mode": "quantity",
                    "forecast_status": "",
                },
                {
                    "group_key": "A-095-12-930-166",
                    "business_unit_code": "D100",
                    "business_unit_name": "Medical",
                    "sku_list": "Prod_930",
                    "product_family": "Medical Tables",
                    "marketing_manager": "Owner",
                    "salesforce_feature_mode": "quantity",
                    "forecast_status": "archived",
                },
            ]
        )

        normalized = normalize_catalog_forecast_status(raw)

        self.assertEqual(
            normalized["forecast_status"].tolist(),
            ["active", "archived"],
        )

    def test_dim_product_load_uses_catalog_driven_active_flag(self) -> None:
        data = {
            "catalog": pd.DataFrame(
                [
                    {
                        "group_key": "204",
                        "business_unit_code": "D100",
                        "business_unit_name": "Medical",
                        "sku_list": "Prod_204",
                        "product_family": "Medical Tables",
                        "marketing_manager": "Owner",
                        "salesforce_feature_mode": "quantity",
                        "forecast_status": "active",
                    },
                    {
                        "group_key": "A-095-12-930-166",
                        "business_unit_code": "D100",
                        "business_unit_name": "Medical",
                        "sku_list": "Prod_930",
                        "product_family": "Medical Tables",
                        "marketing_manager": "Owner",
                        "salesforce_feature_mode": "quantity",
                        "forecast_status": "archived",
                    },
                ]
            ),
            "actuals": pd.DataFrame({"Division": ["D100"]}),
        }
        # load_dimensions upserts dim_product via the backend-agnostic upsert()
        # helper; capture the dim_product call's rows (ordered key_cols + value_cols).
        captured: dict[str, dict] = {}

        def capture_upsert(cur, table, key_cols, value_cols, rows):
            captured[table] = {"key_cols": key_cols, "value_cols": value_cols, "rows": rows}

        with patch.object(load_to_sql_server, "upsert", side_effect=capture_upsert), patch(
            "src.demand_forecast.scheduled_changes.catalog_reload_guard", return_value=set()
        ):
            load_to_sql_server.load_dimensions(cur=MagicMock(), data=data)

        prod = captured["dim_product"]
        cols = list(prod["key_cols"]) + list(prod["value_cols"])
        ia = cols.index("is_active")
        fs = cols.index("forecast_status")
        prod_rows = prod["rows"]
        # is_active is catalog-driven: active -> True, archived -> False
        self.assertTrue(prod_rows[0][ia])
        self.assertFalse(prod_rows[1][ia])
        self.assertEqual(prod_rows[0][fs], "active")
        self.assertEqual(prod_rows[1][fs], "archived")


class TestArchiveStatusNormalization(unittest.TestCase):
    def test_missing_forecast_status_column_defaults_to_active(self) -> None:
        out = normalize_catalog_forecast_status(
            pd.DataFrame({"group_key": ["204"], "business_unit_code": ["D100"]})
        )
        self.assertEqual(out.loc[0, "forecast_status"], "active")


if __name__ == "__main__":
    unittest.main()
