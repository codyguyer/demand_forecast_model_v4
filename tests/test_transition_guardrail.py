from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from src.demand_forecast import transition


class TestTransitionGuardrail(unittest.TestCase):
    def _active_transition(self) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "transition_id": [1],
                "legacy_product_code": ["ITEM_OLD"],
                "legacy_bu_code": ["D200"],
                "new_product_code": ["ITEM_NEW"],
                "new_bu_code": ["D200"],
                "relationship_type": ["replacement"],
                "blend_weight": [1.0],
                "blend_start_date": [pd.NaT],
                "transition_status": ["blending"],
                "legacy_product_norm": ["ITEM_OLD"],
                "legacy_bu_norm": ["D200"],
                "new_product_norm": ["ITEM_NEW"],
                "new_bu_norm": ["D200"],
                "new_group_key": ["Asepsis Demo"],
                "new_group_key_norm": ["ASEPSIS DEMO"],
            }
        )

    def _input_df(self) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "Product": ["Asepsis Demo"],
                "Division": ["D200"],
                "Month": [pd.Timestamp("2026-01-01")],
                "Actuals": [0.0],
                "Bookings": [0.0],
            }
        )

    def test_matching_transition_with_zero_blended_months_fails(self) -> None:
        with patch.object(transition, "load_transition_map", return_value=self._active_transition()):
            with patch.object(transition, "evaluate_cutover", return_value=[]):
                with patch.object(transition, "_write_audit_and_graduate", return_value=0):
                    with patch.object(
                        transition,
                        "blend_legacy_history",
                        return_value=(
                            self._input_df(),
                            [
                                {
                                    "legacy_product": "ITEM_OLD",
                                    "legacy_bu": "D200",
                                    "new_product": "ITEM_NEW",
                                    "new_bu": "D200",
                                    "blend_weight": 1.0,
                                    "legacy_months_available": 12,
                                    "months_blended": 0,
                                }
                            ],
                        ),
                    ):
                        with self.assertRaisesRegex(RuntimeError, "produced no blended months"):
                            transition.apply_product_transitions(self._input_df(), object(), "RUN_TEST")

    def test_transition_report_counts_blended_months(self) -> None:
        with patch.object(transition, "load_transition_map", return_value=self._active_transition()):
            with patch.object(transition, "evaluate_cutover", return_value=[{"decision": "keep"}]):
                with patch.object(transition, "_write_audit_and_graduate", return_value=0):
                    with patch.object(
                        transition,
                        "blend_legacy_history",
                        return_value=(
                            self._input_df(),
                            [
                                {
                                    "legacy_product": "ITEM_OLD",
                                    "legacy_bu": "D200",
                                    "new_product": "ITEM_NEW",
                                    "new_bu": "D200",
                                    "blend_weight": 1.0,
                                    "legacy_months_available": 12,
                                    "months_blended": 7,
                                }
                            ],
                        ),
                    ):
                        _, report = transition.apply_product_transitions(self._input_df(), object(), "RUN_TEST")

        self.assertEqual(report["active_mapping_count"], 1)
        self.assertEqual(report["matched_mapping_count"], 1)
        self.assertEqual(report["blended_mapping_count"], 1)
        self.assertEqual(report["total_blended_months"], 7)
        self.assertEqual(report["audit_record_count"], 1)

    def test_stage_scripts_do_not_swallow_transition_errors(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        for rel_path in [
            "scripts/forecast/run_order_selector.py",
            "scripts/forecast/run_multi_sku_engine.py",
            "scripts/forecast/run_forecasts.py",
        ]:
            text = (repo / rel_path).read_text(encoding="utf-8")
            self.assertNotIn("Product transition blending skipped", text)
            self.assertIn('"transition_mappings"', text)


if __name__ == "__main__":
    unittest.main()
