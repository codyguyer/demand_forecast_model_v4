from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from src.demand_forecast.runtime_paths import create_run_dir, resolve_input_file


class TestRuntimePaths(unittest.TestCase):
    def test_resolve_input_file_prefers_first_existing_dir(self) -> None:
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
            p1 = Path(d1)
            p2 = Path(d2)
            (p2 / "sample.xlsx").write_text("x", encoding="utf-8")
            found = resolve_input_file("sample.xlsx", search_dirs=[p1, p2], required=True)
            self.assertEqual(found, p2 / "sample.xlsx")

    def test_create_run_dir(self) -> None:
        run_dir = create_run_dir("unit_test_job")
        self.assertTrue(run_dir.exists())
        self.assertIn("unit_test_job", run_dir.name)


if __name__ == "__main__":
    unittest.main()

