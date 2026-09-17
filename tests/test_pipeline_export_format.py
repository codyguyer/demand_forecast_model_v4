"""Tests for the monthly pipeline export identity check.

The guard tells the "Forecasting <BU> Pipeline" report apart from
"Sales Ops_Open Pipe_<BU>". The must-PASS cases matter at least as much as the
must-fail ones: an over-strict guard blocks the whole forecast run. A first draft
asserted a fixed header row and fixed column letters, and rejected three perfectly
good exports on its first live run, so several tests below pin the tolerances that
mistake taught us.
"""

import sys
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
for p in (BASE, BASE / "src"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from demand_forecast import pipeline_export_format as pef  # noqa: E402

# A real Forecasting header row, verified across all three BUs on 2026-09-17.
FORECASTING_HEADER = [
    None, "Account Name", None, "Opportunity Name", "Product Code",
    "Quantity W/ Decimal", "Opportunity Owner", "Demand Planning Need By Date",
    "Accessory", "Upholstery Color", "Probability", "Total Price",
    "Factored Revenue", "Factored Quantity", "Stage",
    "Opportunity Owner: Department", "Opportunity Owner: Manager",
    "Demand Planning Last Modified", "Account Type",
    "Demand Planning Created Date", "Close Date",
]

# A real "Sales Ops_Open Pipe" header row.
OPEN_PIPE_HEADER = [
    "Opportunity ID", "Opportunity Name", "Created By", "Opportunity Owner",
    "Opportunity Owner: Manager", "Opportunity Record Type", "Type", "Account Name",
    "Dealer", "Product Code", "Product Category", "Product Sub Family",
    "Product Family", "Created Date", "Close Date", "Last Stage Change Date",
    "Stage", "Probability", "Factored Quantity", "Factored Revenue",
    "Quantity W/ Decimal", "Total Price",
]


class TestHeaderEvaluation(unittest.TestCase):
    def test_the_real_forecasting_header_passes(self):
        problems, open_pipe = pef.evaluate_header(FORECASTING_HEADER)
        self.assertEqual(problems, [])
        self.assertFalse(open_pipe)

    def test_dental_extra_column_still_passes(self):
        """Dental carries an extra 'Last Modified Date' the others lack."""
        problems, _ = pef.evaluate_header(FORECASTING_HEADER + ["Last Modified Date"])
        self.assertEqual(problems, [])

    def test_column_order_does_not_matter(self):
        problems, _ = pef.evaluate_header(list(reversed(FORECASTING_HEADER)))
        self.assertEqual(problems, [])

    def test_case_and_whitespace_insensitive(self):
        noisy = [v.upper() + "  " if isinstance(v, str) else v for v in FORECASTING_HEADER]
        problems, _ = pef.evaluate_header(noisy)
        self.assertEqual(problems, [])

    def test_the_open_pipe_report_is_rejected_and_named(self):
        problems, open_pipe = pef.evaluate_header(OPEN_PIPE_HEADER)
        self.assertTrue(open_pipe)
        self.assertTrue(problems)
        self.assertIn("demand-planning", " ".join(problems))

    def test_open_pipe_fails_on_the_discriminator_not_the_shared_columns(self):
        """It satisfies every required concept, so only the missing block complains."""
        self.assertEqual(pef.missing_concepts(OPEN_PIPE_HEADER), [])
        self.assertTrue(pef.missing_columns(OPEN_PIPE_HEADER, pef.FORECASTING_ONLY_COLUMNS))

    def test_legacy_2022_header_still_passes(self):
        """Salesforce renamed two columns mid-history and the loader takes both.
        'Current OSC Product Name' became 'Product Code' in 2406 and 'Quantity'
        became 'Quantity W/ Decimal' in 2408. A draft that demanded only the modern
        spellings failed every file before mid-2024."""
        legacy = [
            "Account Name", "Opportunity Name", "Current OSC Product Name", "Quantity",
            "Opportunity Owner", "Demand Planning Need By Date", "Accessory",
            "Upholstery Color", "Probability", "Total Price", "Factored Revenue",
            "Factored Quantity", "Stage", "Opportunity Owner: Department",
            "Opportunity Owner: Manager", "Demand Planning Last Modified",
            "Account Type", "Demand Planning Created Date", "Close Date",
        ]
        problems, open_pipe = pef.evaluate_header(legacy)
        self.assertEqual(problems, [])
        self.assertFalse(open_pipe)

    def test_either_spelling_satisfies_its_concept(self):
        for product in ("Product Code", "Current OSC Product Name"):
            for qty in ("Quantity W/ Decimal", "Quantity"):
                hdr = [v for v in FORECASTING_HEADER
                       if v not in ("Product Code", "Quantity W/ Decimal")]
                hdr += [product, qty]
                self.assertEqual(pef.missing_concepts(hdr), [], f"{product}/{qty}")

    def test_a_missing_concept_names_both_spellings(self):
        hdr = [v for v in FORECASTING_HEADER if v != "Product Code"]
        missing = pef.missing_concepts(hdr)
        self.assertEqual(len(missing), 1)
        self.assertIn("Current OSC Product Name", missing[0])

    def test_one_missing_demand_planning_column_is_enough_to_fail(self):
        hdr = [v for v in FORECASTING_HEADER if v != "Upholstery Color"]
        problems, _ = pef.evaluate_header(hdr)
        self.assertTrue(any("Upholstery Color" in p for p in problems))

    def test_empty_header_fails(self):
        problems, _ = pef.evaluate_header([])
        self.assertTrue(problems)

    def test_a_single_open_pipe_word_does_not_accuse(self):
        """'Product Family' alone must not brand a file as the wrong report."""
        _, open_pipe = pef.evaluate_header(FORECASTING_HEADER + ["Product Family"])
        self.assertFalse(open_pipe)


class TestSheetName(unittest.TestCase):
    def test_accepts_each_real_truncation(self):
        for name in ("Forecasting Medical Pipeline Re",
                     "Forecasting Dental Pipeline Rep",
                     "Forecasting A-H Pipeline Report"):
            self.assertIsNone(pef.check_sheet_name(name), name)

    def test_rejects_a_generic_sheet(self):
        for name in ("Sheet1", "report", "Open Pipe", "", "   "):
            self.assertIsNotNone(pef.check_sheet_name(name), repr(name))


class TestBuCrossCheck(unittest.TestCase):
    """Exporting three reports back to back and filing one under another BU's name
    is an easy slip that produces silently wrong numbers. The sheet carries the
    report name, so it catches exactly that."""

    def test_each_bu_matches_its_own_sheet(self):
        for sheet, bu in (("Forecasting Medical Pipeline Re", "Medical"),
                          ("Forecasting Dental Pipeline Rep", "Dental"),
                          ("Forecasting A-H Pipeline Report", "Vet")):
            self.assertIsNone(pef.check_bu(sheet, bu), f"{sheet} / {bu}")

    def test_dental_export_filed_as_medical_is_caught(self):
        problem = pef.check_bu("Forecasting Dental Pipeline Rep", "Medical")
        self.assertIsNotNone(problem)
        self.assertIn("different BU", problem)

    def test_vet_is_matched_on_the_a_h_token(self):
        """Vet's report and filename both say A-H, never 'Vet'."""
        self.assertIsNotNone(pef.check_bu("Forecasting Vet Pipeline Report", "Vet"))
        self.assertIsNone(pef.check_bu("Forecasting A-H Pipeline Report", "Vet"))

    def test_unknown_bu_is_rejected(self):
        self.assertIsNotNone(pef.check_bu("Forecasting Medical Pipeline Re", "Surgical"))

    def test_empty_sheet_name_is_rejected(self):
        self.assertIsNotNone(pef.check_bu("", "Medical"))


class TestFilename(unittest.TestCase):
    def test_accepts_the_real_names(self):
        for n in ("2609 Medical Pipeline.xlsx", "2201 Dental Pipeline.xlsx",
                  "2609 A-H Pipeline.xlsx"):
            self.assertIsNone(pef.check_filename(n), n)

    def test_rejects_vet_spelled_out(self):
        """Vet is saved as A-H in every pipeline filename."""
        self.assertIsNotNone(pef.check_filename("2609 Vet Pipeline.xlsx"))

    def test_rejects_the_dpc_date_convention(self):
        """MM DD YY belongs on X:, not in the v4 history folder."""
        self.assertIsNotNone(pef.check_filename("09 17 26 Medical Pipeline.xlsx"))

    def test_rejects_a_csv(self):
        self.assertIsNotNone(
            pef.check_filename("Sales Ops_Open Pipe_Medical-2026-09-17-07-00-08.csv"))


class TestSubscriptionCsvNaming(unittest.TestCase):
    """Salesforce subscription attachments are CSVs with no sheet to name the report,
    so the report name comes from the filename. Verified against 653 Open Pipe
    attachments spanning two years of the existing subscription."""

    def test_extracts_the_report_name(self):
        self.assertEqual(
            pef.report_name_from_filename(
                "Forecasting Medical Pipeline Report-2026-09-18-06-00-05.csv"),
            "Forecasting Medical Pipeline Report")

    def test_extracts_from_the_open_pipe_naming_too(self):
        self.assertEqual(
            pef.report_name_from_filename(
                "Sales Ops_Open Pipe_Medical-2026-09-17-07-00-08.csv"),
            "Sales Ops_Open Pipe_Medical")

    def test_handles_xlsx_exports(self):
        self.assertEqual(
            pef.report_name_from_filename(
                "Forecasting A-H Pipeline Report-2026-09-17-14-15-36.xlsx"),
            "Forecasting A-H Pipeline Report")

    def test_returns_empty_for_a_filed_name(self):
        """A file already renamed to the target pattern carries no report name."""
        self.assertEqual(pef.report_name_from_filename("2609 Medical Pipeline.xlsx"), "")

    def test_the_extracted_name_drives_both_checks(self):
        name = pef.report_name_from_filename(
            "Forecasting Medical Pipeline Report-2026-09-18-06-00-05.csv")
        self.assertIsNone(pef.check_sheet_name(name))
        self.assertIsNone(pef.check_bu(name, "Medical"))
        self.assertIsNotNone(pef.check_bu(name, "Dental"))

    def test_an_open_pipe_subscription_csv_is_identified_as_the_wrong_report(self):
        name = pef.report_name_from_filename(
            "Sales Ops_Open Pipe_Medical-2026-09-17-07-00-08.csv")
        self.assertIsNotNone(pef.check_sheet_name(name))
        problems, open_pipe = pef.evaluate_header(OPEN_PIPE_HEADER)
        self.assertTrue(open_pipe)
        self.assertTrue(problems)


class TestRemediation(unittest.TestCase):
    def test_names_the_wrong_report_when_detected(self):
        c = pef.ExportCheck(path=Path("2609 Medical Pipeline.xlsx"),
                            problems=["missing the demand-planning columns"],
                            looks_like_open_pipe=True)
        text = "\n".join(pef.remediation(c))
        self.assertIn("Sales Ops_Open Pipe", text)
        self.assertIn("Forecasting", text)

    def test_always_says_what_to_re_export(self):
        c = pef.ExportCheck(path=Path("x.xlsx"), problems=["sheet is named 'Sheet1'"])
        self.assertIn("Re-export", "\n".join(pef.remediation(c)))


if __name__ == "__main__":
    unittest.main()
