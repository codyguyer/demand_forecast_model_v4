from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import pandas as pd

import scripts.salesforce.combine_closed_opportunities as combine


def _write_html_xls(path: Path, bu: str, product_code: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    html = (
        "<head><META http-equiv=\"Content-Type\" content=\"text/html; charset=ISO-8859-1\"></head>"
        "<table>"
        "<tr><th>Opportunity ID</th><th>Product Code</th><th>Business Unit</th><th>Close Date</th></tr>"
        f"<tr><td>OPP-{bu}-1</td><td>{product_code}</td><td>{bu}</td><td>2026-01-15</td></tr>"
        "</table>"
    )
    path.write_text(html, encoding="latin-1")


class TestSalesforceClosedOppsCombine(unittest.TestCase):
    def test_combine_html_xls_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            input_dir = root / "Closed Opportunities"
            output_file = root / "closed_opportunities_allBUs.xlsx"
            _write_html_xls(input_dir / "Closed Opportunities - Dental.xls", "Dental", "D-100")
            _write_html_xls(input_dir / "Closed Opportunities - Medical.xls", "Medical", "M-100")
            _write_html_xls(input_dir / "Closed Opportunities - Vet.xls", "Vet", "V-100")

            files = combine.discover_input_files(input_dir)
            combine.validate_required_bu(files)
            df, rowcounts = combine.combine_files(files)
            self.assertEqual(len(df), 3)
            self.assertEqual(sum(rowcounts.values()), 3)

            combine.write_atomic(df, output_file)
            written = pd.read_excel(output_file)
            self.assertEqual(len(written), 3)

    def test_validate_required_bu_fails_when_missing_bu(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            input_dir = root / "Closed Opportunities"
            _write_html_xls(input_dir / "Closed Opportunities - Dental.xls", "Dental", "D-100")
            _write_html_xls(input_dir / "Closed Opportunities - Vet.xls", "Vet", "V-100")

            files = combine.discover_input_files(input_dir)
            with self.assertRaises(RuntimeError):
                combine.validate_required_bu(files)


if __name__ == "__main__":
    unittest.main()
