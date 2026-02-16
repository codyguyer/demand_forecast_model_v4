from __future__ import annotations

import unittest

import pandas as pd

from src.demand_forecast.contracts import (
    ContractValidationError,
    DataFrameContract,
    validate_dataframe_contract,
)


class TestInputContracts(unittest.TestCase):
    def test_missing_columns_fails_with_clear_error(self) -> None:
        contract = DataFrameContract(
            name="test_contract",
            required_columns=["Product", "Division", "Month"],
            date_columns=["Month"],
        )
        df = pd.DataFrame({"Product": ["100"], "Division": ["D100"]})
        with self.assertRaises(ContractValidationError):
            validate_dataframe_contract(df, contract, source_name="fixture_missing_cols")

    def test_date_normalization_to_month_start(self) -> None:
        contract = DataFrameContract(
            name="test_contract",
            required_columns=["Product", "Division", "Month"],
            date_columns=["Month"],
        )
        df = pd.DataFrame(
            {
                "Product": ["100"],
                "Division": ["D100"],
                "Month": ["2026-02-18"],
            }
        )
        out = validate_dataframe_contract(df, contract, source_name="fixture_dates")
        self.assertEqual(str(out.loc[0, "Month"].date()), "2026-02-01")

    def test_duplicate_key_detection(self) -> None:
        contract = DataFrameContract(
            name="test_contract",
            required_columns=["Product", "Division", "Month"],
            date_columns=["Month"],
            unique_key=["Product", "Division", "Month"],
        )
        df = pd.DataFrame(
            {
                "Product": ["100", "100"],
                "Division": ["D100", "D100"],
                "Month": ["2026-02-01", "2026-02-28"],
            }
        )
        with self.assertRaises(ContractValidationError):
            validate_dataframe_contract(df, contract, source_name="fixture_duplicates")


if __name__ == "__main__":
    unittest.main()
