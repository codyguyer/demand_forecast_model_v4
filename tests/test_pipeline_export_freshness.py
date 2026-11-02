"""Freshness half of check_pipeline_export_format (--require-period).

2026-11-02: the identity check passed while 2610 and 2611 had never been filed for
any BU, so the run trained with October's pipeline features blank for every SKU.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import sys
import tempfile
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from scripts.preflight import check_pipeline_export_format as chk  # noqa: E402


def _tree(root: Path, files: dict[str, list[str]]) -> None:
    for bu, periods in files.items():
        folder_name, pattern = chk.BU_FOLDERS[bu]
        token = pattern.lstrip("*")
        folder = root / folder_name
        folder.mkdir(parents=True, exist_ok=True)
        for period in periods:
            (folder / f"{period} {token}").write_bytes(b"not a real workbook")


class TestResolvePeriod(unittest.TestCase):
    def test_current_is_this_month(self):
        self.assertEqual(chk.resolve_period("current", dt.date(2026, 11, 2)), "2611")
        self.assertEqual(chk.resolve_period("CURRENT", dt.date(2027, 1, 1)), "2701")

    def test_yymm_passes_through(self):
        self.assertEqual(chk.resolve_period("2610"), "2610")

    def test_rejects_bad_values(self):
        for bad in ("261", "2613", "2026-10", "Oct"):
            with self.assertRaises(ValueError):
                chk.resolve_period(bad)


class TestMissingForPeriod(unittest.TestCase):
    def test_the_2026_11_02_state_is_caught_for_every_bu(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _tree(root, {bu: ["2608", "2609"] for bu in chk.BU_FOLDERS})
            self.assertEqual(chk.missing_for_period(root, sorted(chk.BU_FOLDERS), "2610"),
                             sorted(chk.BU_FOLDERS))

    def test_only_the_missing_bu_is_named(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _tree(root, {"Medical": ["2611"], "Dental": ["2611"], "Vet": ["2610"]})
            self.assertEqual(chk.missing_for_period(root, sorted(chk.BU_FOLDERS), "2611"), ["Vet"])

    def test_prefix_must_be_the_whole_period(self):
        # '26111 ...' or a DPC-style name must not satisfy 2611.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            folder = root / chk.BU_FOLDERS["Medical"][0]
            folder.mkdir(parents=True)
            (folder / "26111 Medical Pipeline.xlsx").write_bytes(b"x")
            self.assertEqual(chk.missing_for_period(root, ["Medical"], "2611"), ["Medical"])

    def test_missing_folder_counts_as_missing(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(chk.missing_for_period(Path(d), ["Dental"], "2611"), ["Dental"])


class TestFreshnessReport(unittest.TestCase):
    def test_ok(self):
        lines, code = chk.freshness_report([], "2611", "fail")
        self.assertEqual(code, 0)
        self.assertIn("pipeline_export_freshness OK", lines[0])

    def test_fail_policy_exits_1_and_names_the_fix(self):
        lines, code = chk.freshness_report(["Medical", "Vet"], "2611", "fail")
        self.assertEqual(code, 1)
        self.assertIn("pipeline_export_freshness FAIL", lines[0])
        text = "\n".join(lines)
        self.assertIn("--bu Medical --from-mail --period 2611", text)
        self.assertIn("--bu Vet --from-mail --period 2611", text)

    def test_warn_policy_exits_0(self):
        lines, code = chk.freshness_report(["Dental"], "2611", "warn")
        self.assertEqual(code, 0)
        self.assertIn("pipeline_export_freshness WARN", lines[0])


class TestMainExitCodes(unittest.TestCase):
    """The placeholder files fail the identity check, so run identity on 'warn' to isolate freshness."""

    def _main(self, root: Path, *extra: str) -> tuple[int, str]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = chk.main(["--root", str(root), "--policy", "warn", *extra])
        return code, buf.getvalue()

    def test_missing_month_fails_by_default(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _tree(root, {bu: ["2609"] for bu in chk.BU_FOLDERS})
            code, out = self._main(root, "--require-period", "2610")
            self.assertEqual(code, 1)
            self.assertIn("pipeline_export_freshness FAIL", out)

    def test_missing_month_warn_policy_passes(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _tree(root, {bu: ["2609"] for bu in chk.BU_FOLDERS})
            code, _ = self._main(root, "--require-period", "2610", "--freshness-policy", "warn")
            self.assertEqual(code, 0)

    def test_present_month_passes(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _tree(root, {bu: ["2609", "2610"] for bu in chk.BU_FOLDERS})
            code, out = self._main(root, "--require-period", "2610")
            self.assertEqual(code, 0)
            self.assertIn("pipeline_export_freshness OK", out)

    def test_without_require_period_freshness_is_not_checked(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _tree(root, {bu: ["2609"] for bu in chk.BU_FOLDERS})
            code, out = self._main(root)
            self.assertEqual(code, 0)
            self.assertNotIn("pipeline_export_freshness", out)

    def test_bad_period_is_an_error(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _tree(root, {bu: ["2609"] for bu in chk.BU_FOLDERS})
            code, _ = self._main(root, "--require-period", "2613")
            self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
