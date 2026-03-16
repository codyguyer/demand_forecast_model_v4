import unittest

import pandas as pd

from src.demand_forecast.salesforce_stage_totals import build_stage_4_7_monthly_totals


class TestSalesforceStageTotals(unittest.TestCase):
    def test_build_stage_4_7_monthly_totals_filters_and_aggregates(self) -> None:
        pipeline = pd.DataFrame(
            [
                {
                    "Month": "2026-03",
                    "Business Unit": "D100",
                    "Current OSC Product Name": "224",
                    "Product Code": "224",
                    "Stage": "4 - Quote",
                    "Quantity": 2,
                    "Total Price": 100,
                    "Factored Revenue": 60,
                    "Factored Quantity": 1.2,
                },
                {
                    "Month": "2026-03-15",
                    "Business Unit": "D100",
                    "Current OSC Product Name": "224",
                    "Product Code": "224",
                    "Stage": "7 Closed",
                    "Quantity": 3,
                    "Total Price": 150,
                    "Factored Revenue": 90,
                    "Factored Quantity": 1.8,
                },
                {
                    "Month": "2026-03",
                    "Business Unit": "D100",
                    "Current OSC Product Name": "224",
                    "Product Code": "224",
                    "Stage": "2 Early",
                    "Quantity": 99,
                    "Total Price": 999,
                    "Factored Revenue": 999,
                    "Factored Quantity": 999,
                },
                {
                    "Month": "2026-03",
                    "Business Unit": "D100",
                    "Current OSC Product Name": None,
                    "Product Code": "230",
                    "Stage": "5",
                    "Quantity": 4,
                    "Total Price": 200,
                    "Factored Revenue": 100,
                    "Factored Quantity": 2,
                },
            ]
        )
        reference = pd.DataFrame(
            [
                {"business_unit_code": "D100", "salesforce_product_name": "224", "group_key": "224"},
                {"business_unit_code": "D100", "salesforce_product_name": "230", "group_key": "230"},
            ]
        )

        out = build_stage_4_7_monthly_totals(pipeline, reference)

        self.assertEqual(len(out), 2)
        row_224 = out[out["group_key"] == "224"].iloc[0]
        self.assertEqual(str(row_224["month_value"].date()), "2026-03-01")
        self.assertEqual(row_224["bu_code"], "D100")
        self.assertEqual(row_224["sum_quantity"], 5)
        self.assertEqual(row_224["sum_total_price"], 250)
        self.assertEqual(row_224["sum_factored_revenue"], 150)
        self.assertEqual(row_224["sum_factored_quantity"], 3)

        row_230 = out[out["group_key"] == "230"].iloc[0]
        self.assertEqual(row_230["sum_quantity"], 4)
        self.assertEqual(row_230["sum_total_price"], 200)


if __name__ == "__main__":
    unittest.main()
