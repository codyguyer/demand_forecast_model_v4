from __future__ import annotations

import io
import json
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import pandas as pd

import scripts.sql.refresh_salesforce_pipeline_to_sql as refresh_sql


def _write_html_xls(path: Path, bu: str, product_code: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    html = (
        "<head><META http-equiv=\"Content-Type\" content=\"text/html; charset=ISO-8859-1\"></head>"
        "<table>"
        "<tr><th>Opportunity ID</th><th>Product Code</th><th>Business Unit</th><th>Stage</th>"
        "<th>Created Date</th><th>Close Date</th></tr>"
        f"<tr><td>OPP-{bu}-1</td><td>{product_code}</td><td>{bu}</td><td>Closed Won</td>"
        "<td>2025-11-03</td><td>2026-01-15</td></tr>"
        "</table>"
    )
    path.write_text(html, encoding="latin-1")


class TestRefreshSalesforcePipelineToSql(unittest.TestCase):
    def test_dry_run_executes_closed_opps_combine_and_reports_rowcounts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pipeline_root = root / "salesforce"
            pipeline_root.mkdir(parents=True, exist_ok=True)

            merged_file = pipeline_root / "Merged Salesforce Pipeline 2026.xlsx"
            pd.DataFrame(
                [
                    {"Month": "2026-01", "Business Unit": "D100", "Product Code": "224"},
                ]
            ).to_excel(merged_file, index=False)

            summary_file = root / "Salesforce Pipeline Monthly Summary.xlsx"
            pd.DataFrame([{"Month": "2026-01", "group_key": "224", "BU": "D100"}]).to_excel(
                summary_file, index=False
            )

            reference_file = root / "sf_product_reference_key.csv"
            pd.DataFrame(
                [
                    {
                        "business_unit_code": "D100",
                        "salesforce_product_name": "224",
                        "group_key": "224",
                        "Units": "1",
                    }
                ]
            ).to_csv(reference_file, index=False)

            closed_dir = pipeline_root / "Closed Opportunities"
            _write_html_xls(closed_dir / "Closed Opportunities - Dental.xls", "Dental", "D-100")
            _write_html_xls(closed_dir / "Closed Opportunities - Medical.xls", "Medical", "M-100")
            _write_html_xls(closed_dir / "Closed Opportunities - Vet.xls", "Vet", "V-100")
            closed_output = pipeline_root / "closed_opportunities_allBUs.xlsx"

            args = Namespace(
                server="",
                database="Forecast_Database",
                driver="ODBC Driver 17 for SQL Server",
                pipeline_root=str(pipeline_root),
                merge_script=str(refresh_sql.DEFAULT_MERGE_SCRIPT),
                combine_closed_opps_script=str(refresh_sql.DEFAULT_CLOSED_COMBINE_SCRIPT),
                summary_script=str(refresh_sql.DEFAULT_SUMMARY_SCRIPT),
                summary_file=str(summary_file),
                reference_file=str(reference_file),
                closed_opps_dir=str(closed_dir),
                closed_opps_file=str(closed_output),
                skip_merge=True,
                skip_closed_opps_combine=False,
                skip_summary=True,
                merge_years=None,
                require_period="current",
                pipeline_freshness_policy="off",
                dry_run=True,
            )

            with patch.object(refresh_sql, "parse_args", return_value=args):
                with patch("sys.stdout", new=io.StringIO()) as output:
                    refresh_sql.main()
                    text = output.getvalue()

            self.assertTrue(closed_output.exists())
            payload = json.loads(text.split("Dry run succeeded.\n", 1)[1])
            self.assertTrue(payload["closed_opps_combined"])
            self.assertEqual(payload["closed_opps_file"], str(closed_output))
            self.assertEqual(payload["rowcounts"]["closed_opportunities"], 3)
            self.assertEqual(payload["rowcounts"]["closed_opportunities_combined_file"], 3)

    def test_build_closed_rows_uses_business_unit_and_product_code(self) -> None:
        df = pd.DataFrame(
            [
                {
                    "Opportunity ID": "OPP-1",
                    "Product Code": "224",
                    "Business Unit": "D100",
                    "Close Date": "2026-01-15",
                }
            ]
        )
        rows = refresh_sql.build_closed_rows(df, "closed_opportunities_allBUs.xlsx", batch_id="batch-id")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][4], "224")
        self.assertEqual(rows[0][5], "D100")


if __name__ == "__main__":
    unittest.main()
