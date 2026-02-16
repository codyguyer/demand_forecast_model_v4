from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Sequence

import pandas as pd

CONTRACT_SCHEMA_VERSION = "2026-02-12.v1"


class ContractValidationError(ValueError):
    pass


@dataclass(frozen=True)
class DataFrameContract:
    name: str
    required_columns: Sequence[str]
    date_columns: Sequence[str] = ()
    unique_key: Sequence[str] = ()


def validate_dataframe_contract(
    df: pd.DataFrame,
    contract: DataFrameContract,
    *,
    source_name: Optional[str] = None,
) -> pd.DataFrame:
    out = df.copy()
    source = source_name or "input"
    missing_cols = [c for c in contract.required_columns if c not in out.columns]
    if missing_cols:
        raise ContractValidationError(
            f"[{contract.name}] Missing required columns in {source}: {missing_cols}"
        )

    for date_col in contract.date_columns:
        parsed = pd.to_datetime(out[date_col], errors="coerce")
        bad_mask = out[date_col].notna() & parsed.isna()
        bad_count = int(bad_mask.sum())
        if bad_count > 0:
            sample = out.loc[bad_mask, date_col].head(5).tolist()
            raise ContractValidationError(
                f"[{contract.name}] Unparseable dates in {source}.{date_col}: "
                f"{bad_count} row(s), sample={sample}"
            )
        out[date_col] = parsed.dt.to_period("M").dt.to_timestamp()

    if contract.unique_key:
        dup_mask = out.duplicated(list(contract.unique_key), keep=False)
        dup_count = int(dup_mask.sum())
        if dup_count > 0:
            sample = (
                out.loc[dup_mask, list(contract.unique_key)]
                .head(5)
                .to_dict(orient="records")
            )
            raise ContractValidationError(
                f"[{contract.name}] Duplicate key rows in {source} for key "
                f"{list(contract.unique_key)}: {dup_count} row(s), sample={sample}"
            )

    return out


ORDER_SELECTOR_INPUT_CONTRACT = DataFrameContract(
    name="order_selector_input",
    required_columns=["Product", "Division", "Month", "Actuals"],
    date_columns=["Month"],
    unique_key=["Product", "Division", "Month"],
)

MULTI_SKU_INPUT_CONTRACT = DataFrameContract(
    name="multi_sku_input",
    required_columns=["Product", "Division", "Month", "Actuals", "Bookings"],
    date_columns=["Month"],
    unique_key=["Product", "Division", "Month"],
)

FORECAST_INPUT_CONTRACT = DataFrameContract(
    name="forecast_input",
    required_columns=["Product", "Division", "Month", "Actuals", "Bookings"],
    date_columns=["Month"],
    unique_key=["Product", "Division", "Month"],
)

MODEL_SUMMARY_CONTRACT = DataFrameContract(
    name="model_summary",
    required_columns=["Product", "Division", "Chosen_Model"],
    unique_key=["Product", "Division"],
)

ORDER_SUMMARY_CONTRACT = DataFrameContract(
    name="order_summary",
    required_columns=["Product", "Division", "Chosen_Order", "Chosen_Seasonal_Order"],
    unique_key=["Product", "Division"],
)
