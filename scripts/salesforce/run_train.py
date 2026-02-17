"""Train hazard model from raw Salesforce pipeline files."""

from __future__ import annotations

import argparse
import logging
import time
from pathlib import Path

import pandas as pd

from src.demand_forecast.paths import REPO_ROOT
from src.demand_forecast.salesforce_hazard.add_keys import add_keys
from src.demand_forecast.salesforce_hazard.clean import _parse_yy_m, clean_snapshots
from src.demand_forecast.salesforce_hazard.io_load import DEFAULT_SF_ROOT, load_all
from src.demand_forecast.salesforce_hazard.keys import normalize_series
from src.demand_forecast.salesforce_hazard.labels import _prepare_closed, build_hazard_rows
from src.demand_forecast.salesforce_hazard.model import train_hazard_model
from src.demand_forecast.salesforce_hazard.panel import build_panel


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Train hazard model.")
    parser.add_argument(
        "--root",
        type=Path,
        default=DEFAULT_SF_ROOT,
        help="Root folder with snapshot files and reference data.",
    )
    parser.add_argument(
        "--columns-config",
        type=Path,
        default=REPO_ROOT / "config" / "salesforce_hazard_columns.yaml",
        help="Path to columns.yaml mapping.",
    )
    parser.add_argument(
        "--data-source",
        choices=["sql", "excel"],
        default="sql",
        help="Data source for snapshots/closed-opps/reference inputs.",
    )
    parser.add_argument(
        "--fallback-to-excel",
        action="store_true",
        help="Allow SQL load failures to fall back to Excel files under --root.",
    )
    parser.add_argument(
        "--cutoff-month",
        type=str,
        required=False,
        help="Cutoff month (YYYY-MM) for time-based split.",
    )
    parser.add_argument(
        "--mode",
        choices=["won", "any"],
        default="won",
        help="Labeling mode: won closes only or any close.",
    )
    parser.add_argument(
        "--model-path",
        type=Path,
        default=REPO_ROOT / "models" / "hazard_model.pkl",
        help="Output model path.",
    )
    parser.add_argument(
        "--max-rows",
        type=int,
        default=None,
        help="Optional max rows for quick testing (applied after keys are added).",
    )
    parser.add_argument(
        "--sample-by-month",
        action="store_true",
        help="Sample evenly across snapshot_month when --max-rows is set.",
    )
    parser.add_argument(
        "--max-files",
        type=int,
        default=None,
        help="Limit number of snapshot files to read (newest first).",
    )
    parser.add_argument(
        "--years",
        type=str,
        default=None,
        help="Comma-separated list of years to include (e.g., 2024,2025).",
    )
    parser.add_argument(
        "--use-cache",
        action="store_true",
        help="Use cached merged snapshots parquet if available.",
    )
    parser.add_argument(
        "--force-refresh",
        action="store_true",
        help="Ignore cache and rebuild snapshots parquet.",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable faster sanity-run defaults.",
    )
    parser.add_argument(
        "--profile",
        action="store_true",
        help="Print stage durations after pipeline completes.",
    )
    parser.add_argument(
        "--preflight",
        action="store_true",
        help="Load/clean/keys and report match rates, then exit.",
    )
    return parser.parse_args()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = parse_args()
    stage_times: dict[str, float] = {}

    def mark(stage: str) -> None:
        now = time.time()
        stage_times[stage] = now
        logging.info(
            "STAGE START: %s at %s",
            stage,
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
        )

    def mark_end(stage: str) -> None:
        now = time.time()
        duration = now - stage_times.get(stage, now)
        logging.info("STAGE END: %s duration=%.1fs", stage, duration)
        stage_times[f"{stage}_duration"] = duration

    years = None
    if args.years:
        years = [int(y.strip()) for y in args.years.split(",") if y.strip()]
    if args.debug and args.max_files is None and years is None:
        args.max_files = 1

    mark("load")
    df_snapshots, df_closed, _ = load_all(
        args.root,
        max_files=args.max_files,
        years=years,
        use_cache=args.use_cache,
        force_refresh=args.force_refresh,
        data_source=args.data_source,
        fallback_to_excel=args.fallback_to_excel,
    )
    mark_end("load")

    mark("clean")
    df_clean = clean_snapshots(df_snapshots, args.columns_config)
    mark_end("clean")

    mark("add_keys")
    df_clean = add_keys(df_clean, kind="snapshot")
    mark_end("add_keys")

    if args.debug:
        cap = 5000 if args.max_rows is None else min(args.max_rows, 5000)
        logging.warning("DEBUG enabled: capping max_rows to %d", cap)
        args.max_rows = cap

    if args.max_rows:
        if args.sample_by_month and "snapshot_month" in df_clean.columns:
            months = df_clean["snapshot_month"].dropna().unique()
            num_months = len(months)
            if num_months:
                per_month = int((args.max_rows + num_months - 1) / num_months)
                df_clean = (
                    df_clean.groupby("snapshot_month", dropna=False)
                    .sample(n=per_month, random_state=42)
                    .reset_index(drop=True)
                )
            df_clean = df_clean.sample(
                n=min(args.max_rows, len(df_clean)), random_state=42
            ).reset_index(drop=True)
        else:
            df_clean = df_clean.sample(
                n=min(args.max_rows, len(df_clean)), random_state=42
            ).reset_index(drop=True)

    if not df_closed.empty:
        df_closed = df_closed.rename(
            columns={
                "Account Name": "account_name",
                "Opportunity Name": "opportunity_name",
                "Created Date": "created_date",
            }
        )
        if "created_date" in df_closed.columns:
            created_raw = df_closed["created_date"].astype(str).str.strip()
            is_yy_m = created_raw.str.match(r"^\d{2}/\d{1,2}$")
            df_closed.loc[is_yy_m, "created_date"] = _parse_yy_m(
                df_closed.loc[is_yy_m, "created_date"]
            )
            df_closed.loc[~is_yy_m, "created_date"] = pd.to_datetime(
                df_closed.loc[~is_yy_m, "created_date"], errors="coerce"
            )
        df_closed = add_keys(df_closed, kind="closed")

    if args.preflight:
        n_snapshot_opp = df_clean["opp_key"].nunique(dropna=True)
        n_closed_opp = df_closed["opp_key"].nunique(dropna=True) if not df_closed.empty else 0
        logging.info("Unique snapshot opp_key: %d", n_snapshot_opp)
        logging.info("Unique closed opp_key: %d", n_closed_opp)
        if not df_closed.empty:
            n_matched = df_clean["opp_key"].isin(df_closed["opp_key"]).sum()
            match_rate = n_matched / len(df_clean) if len(df_clean) else 0
            logging.info("Matched snapshot rows: %d (%.2f%%)", n_matched, match_rate * 100)
        return

    mark("panel")
    df_panel = build_panel(df_clean, df_closed=df_closed)
    mark_end("panel")

    if "snapshot_month" in df_clean.columns:
        logging.info(
            "Snapshot month range (clean): %s to %s",
            df_clean["snapshot_month"].min(),
            df_clean["snapshot_month"].max(),
        )
    if "snapshot_month" in df_panel.columns:
        logging.info(
            "Snapshot month range (panel): %s to %s",
            df_panel["snapshot_month"].min(),
            df_panel["snapshot_month"].max(),
        )
    if "opp_key" in df_clean.columns:
        missing_mask = df_clean["opp_key"].isna()
        if missing_mask.any():
            acct_norm = normalize_series(df_clean["account_name"])
            opp_norm = normalize_series(df_clean["opportunity_name"])
            created_missing = df_clean["created_date"].isna()
            acct_missing = df_clean["account_name"].isna() | df_clean["account_name"].astype(str).str.strip().eq("")
            opp_missing = df_clean["opportunity_name"].isna() | df_clean["opportunity_name"].astype(str).str.strip().eq("")
            acct_empty = acct_norm.eq("")
            opp_empty = opp_norm.eq("")
            reasons = []
            for idx in df_clean.index[missing_mask]:
                reason_parts = []
                if acct_missing.at[idx]:
                    reason_parts.append("account_missing")
                if opp_missing.at[idx]:
                    reason_parts.append("opportunity_missing")
                if created_missing.at[idx]:
                    reason_parts.append("created_missing")
                if acct_empty.at[idx]:
                    reason_parts.append("account_empty_norm")
                if opp_empty.at[idx]:
                    reason_parts.append("opportunity_empty_norm")
                if not reason_parts:
                    reason_parts.append("unknown")
                reasons.append("|".join(reason_parts))
            reason_counts = pd.Series(reasons).value_counts().head(20).to_dict()
            logging.info("Top missing opp_key reasons: %s", reason_counts)

    n_snapshot_opp = df_clean["opp_key"].nunique(dropna=True)
    n_closed_opp = df_closed["opp_key"].nunique(dropna=True) if not df_closed.empty else 0
    logging.info("Unique snapshot opp_key: %d", n_snapshot_opp)
    logging.info("Unique closed opp_key: %d", n_closed_opp)
    if not df_closed.empty:
        n_matched = df_clean["opp_key"].isin(df_closed["opp_key"]).sum()
        match_rate = n_matched / len(df_clean) if len(df_clean) else 0
        logging.info("Matched snapshot rows: %d (%.2f%%)", n_matched, match_rate * 100)
        closed_prepped = _prepare_closed(df_closed)
        if "is_won" in closed_prepped.columns:
            won_counts = closed_prepped["is_won"].value_counts(dropna=False).to_dict()
            logging.info("Closed is_won counts: %s", won_counts)
        unmatched = df_clean[~df_clean["opp_key"].isin(df_closed["opp_key"])].copy()
        if not unmatched.empty and {"account_name", "opportunity_name"}.issubset(unmatched.columns):
            unmatched["account_norm"] = normalize_series(unmatched["account_name"])
            unmatched["opp_norm"] = normalize_series(unmatched["opportunity_name"])
            closed_sample = df_closed.copy()
            closed_sample["account_norm"] = normalize_series(closed_sample["account_name"])
            closed_sample["opp_norm"] = normalize_series(closed_sample["opportunity_name"])
            probe = unmatched.sample(n=min(2000, len(unmatched)), random_state=42)
            merged = probe.merge(
                closed_sample[["account_norm", "opp_norm", "account_name", "opportunity_name"]],
                on="account_norm",
                how="inner",
                suffixes=("_snap", "_closed"),
            )
            merged = merged[merged["opp_norm_snap"] != merged["opp_norm_closed"]]
            sample_pairs = merged.sample(n=min(50, len(merged)), random_state=42)
            if not sample_pairs.empty:
                out_path = Path("outputs/unmatched_name_samples.csv")
                out_path.parent.mkdir(parents=True, exist_ok=True)
                sample_pairs[
                    [
                        "account_name_snap",
                        "opportunity_name_snap",
                        "account_name_closed",
                        "opportunity_name_closed",
                    ]
                ].to_csv(out_path, index=False)
                logging.info("Unmatched name samples saved to %s", out_path)
            else:
                logging.info("No unmatched name samples found for diagnostics.")

    mark("labels")
    df_train = build_hazard_rows(df_panel, df_closed, mode=args.mode)
    mark_end("labels")

    mark("train")
    results = train_hazard_model(
        df_train,
        cutoff_month=args.cutoff_month,
        model_path=args.model_path,
    )
    mark_end("train")
    logging.info("Train rows: %d", results["train_rows"])
    logging.info("Validation rows: %d", results["val_rows"])

    if args.profile:
        durations = {k: v for k, v in stage_times.items() if k.endswith("_duration")}
        if durations:
            logging.info("Stage durations summary:")
            for key, value in durations.items():
                logging.info("  %s: %.1fs", key.replace("_duration", ""), value)


if __name__ == "__main__":
    main()
