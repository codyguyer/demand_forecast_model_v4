from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import scripts.salesforce.merge_pipeline as merge_pipeline
import scripts.sql.refresh_salesforce_pipeline_to_sql as refresh_sql


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")


class TestSalesforcePipelineFolderDiscovery(unittest.TestCase):
    def test_merge_pipeline_discovers_renamed_bu_folders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _touch(root / "Dental Open Pipeline History" / "2601 Dental Pipeline.xlsx")
            _touch(root / "Medical Open Pipeline History" / "2601 Medical Pipeline.xlsx")
            _touch(root / "Vet Open Pipeline History" / "2601 A-H Pipeline.xlsx")

            files = merge_pipeline.discover_files(root)
            self.assertEqual(len(files), 3)

    def test_merge_pipeline_legacy_folder_fallback_warns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _touch(root / "Dental" / "2601 Dental Pipeline.xlsx")
            _touch(root / "Medical" / "2601 Medical Pipeline.xlsx")
            _touch(root / "Vet" / "2601 A-H Pipeline.xlsx")

            with patch.object(merge_pipeline.LOGGER, "warning") as warning_mock:
                files = merge_pipeline.discover_files(root)
            self.assertEqual(len(files), 3)
            self.assertGreaterEqual(warning_mock.call_count, 1)

    def test_refresh_discover_inputs_uses_renamed_and_legacy_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _touch(root / "Dental Open Pipeline History" / "2601 Dental Pipeline.xlsx")
            _touch(root / "Medical" / "2601 Medical Pipeline.xlsx")
            _touch(root / "Vet Open Pipeline History" / "2601 A-H Pipeline.xlsx")

            with patch.object(refresh_sql.LOGGER, "warning") as warning_mock:
                files = refresh_sql.discover_bu_inputs(root)
            self.assertEqual(len(files), 3)
            self.assertGreaterEqual(warning_mock.call_count, 1)


if __name__ == "__main__":
    unittest.main()
