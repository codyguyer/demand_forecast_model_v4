from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, List, Sequence, Tuple

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.runtime_paths import create_run_dir
from src.demand_forecast.sql import connect_sql


SQL_DEFAULTS = load_sql_defaults()
DEFAULT_SKU_PAIRS = [
    "224:D100",
    "204:D100",
    "M11-050:D100",
    "M9-050:D100",
    "M11-050:D200",
    "M9-050:D200",
    "Casework:D100",
    "Casework:D300",
    "Artizan Casework:D200",
    "Synthesis Casework:D200",
    "Preva:D200",
    "255:D300",
    "Stainless Steel Cages:D300",
    "Stainless Steel Kennels:D300",
]


def _parse_sku_pairs(raw: str) -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = []
    for token in raw.split(","):
        tok = token.strip()
        if not tok:
            continue
        if ":" not in tok:
            raise ValueError(f"Invalid --sku-pairs token: {tok}")
        product, bu = tok.split(":", 1)
        product = product.strip()
        bu = bu.strip().upper()
        if not product or not bu:
            raise ValueError(f"Invalid --sku-pairs token: {tok}")
        out.append((product, bu))
    if not out:
        raise ValueError("No valid SKU pairs provided.")
    return out


def _pairs_csv(pairs: Sequence[Tuple[str, str]]) -> str:
    return ",".join(f"{p}:{b}" for p, b in pairs)


def _run(cmd: list[str]) -> None:
    print(">>", " ".join(cmd))
    subprocess.run(cmd, cwd=REPO_ROOT, check=True)


def _latest_new_stage_dir(stage_suffix: str, before: set[Path]) -> Path:
    after = set(REPO_ROOT.glob(f"outputs/*_{stage_suffix}"))
    new_dirs = sorted(after - before)
    if new_dirs:
        return new_dirs[-1]
    latest = sorted(after)
    if not latest:
        raise FileNotFoundError(f"No outputs dir found for stage suffix '{stage_suffix}'.")
    return latest[-1]


def _resolve_baseline_run_id(conn, explicit: str | None) -> str:
    if explicit:
        return explicit
    q = pd.read_sql_query(
        """
        SELECT TOP 1 run_id
        FROM dbo.fact_pipeline_stage_run
        WHERE stage_name = 'run_forecasts' AND stage_status = 'SUCCESS'
        ORDER BY stage_finished_at_utc DESC, stage_run_timestamp_utc DESC
        """,
        conn,
    )
    if not q.empty:
        return str(q.iloc[0]["run_id"])
    q = pd.read_sql_query(
        "SELECT TOP 1 run_id FROM dbo.dim_forecast_run ORDER BY run_created_at DESC",
        conn,
    )
    if q.empty:
        raise ValueError("Unable to resolve baseline run_id; pass --baseline-run-id.")
    return str(q.iloc[0]["run_id"])


def _load_current_forecasts(conn, run_id: str, pairs: Sequence[Tuple[str, str]]) -> pd.DataFrame:
    clauses = " OR ".join(["(UPPER(product_code)=? AND UPPER(bu_code)=?)" for _ in pairs])
    params: list[object] = [run_id]
    for product, bu in pairs:
        params.extend([product.upper(), bu.upper()])
    sql = f"""
        SELECT
            product_code,
            bu_code,
            forecast_month,
            model_type,
            CAST(forecast_value AS FLOAT) AS forecast_value
        FROM dbo.fact_forecast_monthly
        WHERE run_id = ?
          AND recommended_model = 1
          AND ({clauses})
    """
    df = pd.read_sql_query(sql, conn, params=params)
    if df.empty:
        raise ValueError(f"No recommended forecast rows found for run_id={run_id} and selected SKU pairs.")
    df["forecast_month"] = pd.to_datetime(df["forecast_month"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    return df.rename(
        columns={
            "product_code": "product_id",
            "bu_code": "bu_id",
            "model_type": "current_model_type",
            "forecast_value": "current_units",
        }
    )


def _load_no_sf_forecasts(forecast_parquet: Path, pairs: Sequence[Tuple[str, str]]) -> pd.DataFrame:
    df = pd.read_parquet(forecast_parquet)
    if "recommended_model" not in df.columns:
        raise ValueError("forecast_library.parquet missing required column 'recommended_model'.")
    df = df[df["recommended_model"] == True].copy()  # noqa: E712
    df["forecast_month"] = pd.to_datetime(df["forecast_month"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    keyset = {(p.upper(), b.upper()) for p, b in pairs}
    df = df[df.apply(lambda r: (str(r["product_id"]).upper(), str(r["bu_id"]).upper()) in keyset, axis=1)]
    if df.empty:
        raise ValueError("No no-Salesforce recommended forecast rows found for selected SKU pairs.")
    keep = ["product_id", "bu_id", "forecast_month", "model_type", "forecast_value", "run_id"]
    for col in keep:
        if col not in df.columns:
            raise ValueError(f"forecast_library.parquet missing expected column: {col}")
    out = df[keep].rename(columns={"model_type": "no_sf_model_type", "forecast_value": "no_sf_units"})
    return out


def _build_comparison(current_df: pd.DataFrame, no_sf_df: pd.DataFrame) -> pd.DataFrame:
    merged = current_df.merge(
        no_sf_df,
        on=["product_id", "bu_id", "forecast_month"],
        how="outer",
        indicator=True,
    )
    merged["delta_units"] = merged["no_sf_units"] - merged["current_units"]
    merged["pct_delta"] = merged["delta_units"] / merged["current_units"].where(merged["current_units"] != 0)
    merged["model_switch_flag"] = (
        merged["current_model_type"].fillna("").astype(str)
        != merged["no_sf_model_type"].fillna("").astype(str)
    )
    merged = merged.sort_values(["product_id", "bu_id", "forecast_month"]).reset_index(drop=True)
    return merged


def _write_story_pack(
    out_path: Path,
    comparison_df: pd.DataFrame,
    metadata: dict,
) -> None:
    monthly = comparison_df.copy()
    monthly["forecast_month"] = pd.to_datetime(monthly["forecast_month"], errors="coerce")

    rollup = (
        comparison_df.groupby(["product_id", "bu_id"], dropna=False)
        .agg(
            current_units_12m=("current_units", "sum"),
            no_sf_units_12m=("no_sf_units", "sum"),
            delta_units_12m=("delta_units", "sum"),
            rows_present=("forecast_month", "count"),
            model_switch_months=("model_switch_flag", "sum"),
        )
        .reset_index()
    )
    rollup["pct_delta_12m"] = rollup["delta_units_12m"] / rollup["current_units_12m"].where(
        rollup["current_units_12m"] != 0
    )

    portfolio = pd.DataFrame(
        [
            {
                "baseline_run_id": metadata["baseline_run_id"],
                "sku_pairs_requested": metadata["sku_pairs_requested"],
                "monthly_rows_compared": int(len(comparison_df)),
                "current_units_total": float(comparison_df["current_units"].sum(skipna=True)),
                "no_sf_units_total": float(comparison_df["no_sf_units"].sum(skipna=True)),
                "delta_units_total": float(comparison_df["delta_units"].sum(skipna=True)),
                "pct_delta_total": float(
                    comparison_df["delta_units"].sum(skipna=True)
                    / comparison_df["current_units"].sum(skipna=True)
                )
                if comparison_df["current_units"].sum(skipna=True) != 0
                else None,
                "model_switch_months_total": int(comparison_df["model_switch_flag"].sum()),
            }
        ]
    )

    switches = comparison_df[comparison_df["model_switch_flag"] == True].copy()  # noqa: E712
    metadata_df = pd.DataFrame(
        [{"key": k, "value": json.dumps(v) if isinstance(v, (list, dict)) else str(v)} for k, v in metadata.items()]
    )

    with pd.ExcelWriter(out_path, engine="openpyxl") as writer:
        monthly.to_excel(writer, index=False, sheet_name="SKU_Monthly_Compare")
        rollup.to_excel(writer, index=False, sheet_name="SKU_12M_Rollup")
        portfolio.to_excel(writer, index=False, sheet_name="Portfolio_Summary")
        switches.to_excel(writer, index=False, sheet_name="Model_Switches")
        metadata_df.to_excel(writer, index=False, sheet_name="Run_Metadata")


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Run no-Salesforce impact experiment (Stage 2 + Stage 3 only, fixed orders from baseline run)."
    )
    ap.add_argument("--server", default=SQL_DEFAULTS.server)
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument("--baseline-run-id", default=None)
    ap.add_argument("--sku-pairs", default=",".join(DEFAULT_SKU_PAIRS))
    ap.add_argument("--max-workers", type=int, default=None)
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    pairs = _parse_sku_pairs(args.sku_pairs)
    sku_pairs_csv = _pairs_csv(pairs)
    run_dir = create_run_dir("salesforce_impact")

    conn = connect_sql(args.server, args.database, args.driver)
    try:
        baseline_run_id = _resolve_baseline_run_id(conn, args.baseline_run_id)
        current_df = _load_current_forecasts(conn, baseline_run_id, pairs)
    finally:
        conn.close()

    multi_before = set(REPO_ROOT.glob("outputs/*_run_multi_sku_engine"))
    cmd_multi = [
        sys.executable,
        "-m",
        "scripts.forecast.run_multi_sku_engine",
        "--data-source",
        "sql",
        "--fallback-policy",
        "never",
        "--model-run-id",
        baseline_run_id,
        "--write-mode",
        "db",
        "--sku-pairs",
        sku_pairs_csv,
        "--disable-salesforce",
        "--disable-ml",
        "--disable-prophet",
        "--server",
        args.server,
        "--database",
        args.database,
        "--driver",
        args.driver,
    ]
    if args.max_workers is not None:
        cmd_multi += ["--max-workers", str(args.max_workers)]
    _run(cmd_multi)
    multi_run_dir = _latest_new_stage_dir("run_multi_sku_engine", multi_before)
    model_summary_file = multi_run_dir / "multi_sku_engine.xlsx"
    if not model_summary_file.exists():
        raise FileNotFoundError(f"Expected model summary workbook not found: {model_summary_file}")

    forecasts_before = set(REPO_ROOT.glob("outputs/*_run_forecasts"))
    cmd_fc = [
        sys.executable,
        "-m",
        "scripts.forecast.run_forecasts",
        "--data-source",
        "sql",
        "--fallback-policy",
        "never",
        "--model-run-id",
        baseline_run_id,
        "--model-summary-file",
        str(model_summary_file),
        "--write-mode",
        "db",
        "--sku-pairs",
        sku_pairs_csv,
        "--disable-salesforce",
        "--disable-ml",
        "--disable-prophet",
        "--server",
        args.server,
        "--database",
        args.database,
        "--driver",
        args.driver,
    ]
    if args.max_workers is not None:
        cmd_fc += ["--max-workers", str(args.max_workers)]
    _run(cmd_fc)
    forecasts_run_dir = _latest_new_stage_dir("run_forecasts", forecasts_before)
    no_sf_parquet = forecasts_run_dir / "forecast_library.parquet"
    if not no_sf_parquet.exists():
        raise FileNotFoundError(f"Expected forecast parquet not found: {no_sf_parquet}")

    no_sf_df = _load_no_sf_forecasts(no_sf_parquet, pairs)
    comparison_df = _build_comparison(current_df, no_sf_df)

    no_sf_parquet_out = run_dir / "no_salesforce_final_forecasts.parquet"
    no_sf_csv_out = run_dir / "no_salesforce_final_forecasts.csv"
    no_sf_xlsx_out = run_dir / "no_salesforce_final_forecasts.xlsx"
    comparison_parquet_out = run_dir / "salesforce_impact_comparison.parquet"
    story_pack_out = run_dir / "salesforce_impact_story_pack.xlsx"

    no_sf_df.to_parquet(no_sf_parquet_out, index=False)
    no_sf_df.to_csv(no_sf_csv_out, index=False)
    no_sf_df.to_excel(no_sf_xlsx_out, index=False)
    comparison_df.to_parquet(comparison_parquet_out, index=False)

    metadata = {
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "baseline_run_id": baseline_run_id,
        "sku_pairs_requested": [f"{p}:{b}" for p, b in pairs],
        "stage1_order_selector_rerun": False,
        "stage2_run_dir": str(multi_run_dir),
        "stage3_run_dir": str(forecasts_run_dir),
        "stage2_model_summary_file": str(model_summary_file),
        "stage3_forecast_parquet": str(no_sf_parquet),
        "commands": {
            "stage2": cmd_multi,
            "stage3": cmd_fc,
        },
        "row_counts": {
            "current_recommended_rows": int(len(current_df)),
            "no_sf_recommended_rows": int(len(no_sf_df)),
            "comparison_rows": int(len(comparison_df)),
        },
    }
    _write_story_pack(story_pack_out, comparison_df, metadata)
    (run_dir / "run_manifest.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")

    print(f"Baseline run_id: {baseline_run_id}")
    print(f"Experiment output dir: {run_dir}")
    print(f"No-SF final forecasts parquet: {no_sf_parquet_out}")
    print(f"No-SF final forecasts csv: {no_sf_csv_out}")
    print(f"No-SF final forecasts xlsx: {no_sf_xlsx_out}")
    print(f"Comparison parquet: {comparison_parquet_out}")
    print(f"Story pack: {story_pack_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
