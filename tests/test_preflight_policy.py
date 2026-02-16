from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from src.demand_forecast.preflight import (
    allows_implicit_excel_fallback,
    required_preflight_passed,
    validate_fallback_policy,
    write_preflight_artifact,
)


class TestPreflightPolicy(unittest.TestCase):
    def test_validate_fallback_policy_rejects_invalid(self) -> None:
        with self.assertRaises(ValueError):
            validate_fallback_policy("auto", "sometimes")

    def test_validate_fallback_policy_rejects_excel_auto(self) -> None:
        with self.assertRaises(ValueError):
            validate_fallback_policy("excel", "auto")

    def test_allows_implicit_excel_fallback_only_auto_auto(self) -> None:
        self.assertTrue(allows_implicit_excel_fallback("auto", "auto"))
        self.assertFalse(allows_implicit_excel_fallback("sql", "auto"))
        self.assertFalse(allows_implicit_excel_fallback("auto", "manual"))

    def test_required_preflight_passed_honors_required_checks(self) -> None:
        checks = [
            {"required": True, "status": "ok"},
            {"required": False, "status": "missing"},
        ]
        self.assertTrue(required_preflight_passed(checks))
        checks.append({"required": True, "status": "missing"})
        self.assertFalse(required_preflight_passed(checks))

    def test_write_preflight_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            checks = [{"kind": "sql", "name": "dbo.fact_actuals_monthly", "required": True, "status": "ok"}]
            payload = write_preflight_artifact(
                run_dir=run_dir,
                stage_name="run_forecasts",
                data_source="sql",
                fallback_policy="never",
                checks=checks,
            )
            self.assertEqual(payload["status"], "pass")
            out = json.loads((run_dir / "preflight.json").read_text(encoding="utf-8"))
            self.assertEqual(out["stage_name"], "run_forecasts")
            self.assertEqual(out["checks"][0]["status"], "ok")


if __name__ == "__main__":
    unittest.main()
