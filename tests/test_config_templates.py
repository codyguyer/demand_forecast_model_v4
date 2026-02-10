import json
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestConfigTemplates(unittest.TestCase):
    def test_sql_connection_example_has_expected_keys(self) -> None:
        template_path = REPO_ROOT / "config" / "sql_connection.example.json"
        payload = json.loads(template_path.read_text(encoding="utf-8"))
        for key in ("server", "database", "driver"):
            self.assertIn(key, payload)


if __name__ == "__main__":
    unittest.main()

