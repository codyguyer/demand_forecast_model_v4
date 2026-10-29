"""Export dbo.vw_forecast_upload_24mo to Stats_Model_Forecast_24mo.xlsx (the 0+12 planning file source).

The 2027 0+12 planning workbooks link straight to the SharePoint ``<year>\\Support Files`` copy of
this file (external references, like the current-year sheets to Stats_Model_Forecast.xlsx):
``XLOOKUP("prod|bu|Mon YY", '[Stats_Model_Forecast_24mo.xlsx]vw_forecast_upload_24mo'!$A:$A, ...!$H:$H)``,
with $AF prior, $AE caption and $AD transition label -- see LINKED_COLUMN_LETTERS. Excel updates
those values when a sheet's links are updated on open; there is no query to refresh.

The 24-month forecast itself comes from a planning run:
    python -u scripts/run_full_pipeline_sql.py --forecast-target-table test --forecast-horizon 24 ...
whose rows are copied from fact_forecast_monthly_test into fact_forecast_monthly_24mo
(``--load-run-id``), which the view reads (latest run per product in the current year).

Contract of the written workbook:
  * the 31 view columns in VIEW_COLUMNS order, then ``prior_forecast_value``: the
    forecast_value the previous version of this workbook held for the same key (the
    planning sheets' "Previous Month Forecast" row);
  * ``forecast_confidence_note`` is the current monthly upload view's note for the
    product (the trailing-3-month WAPE caption, migration 20260914), because the
    24mo view still carries the April history-length wording; products the monthly
    view does not know keep the 24mo view's note.

Run:
    python -m scripts.sql.export_forecast_upload_24mo --load-run-id RUN_... --dry-run
    python -m scripts.sql.export_forecast_upload_24mo --load-run-id RUN_... \
        --out "X:\\S&OP\\2027\\Support Files\\Stats_Model_Forecast_24mo.xlsx" --also-out <SharePoint copy>
"""

from __future__ import annotations

import argparse
import shutil
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from scripts.sql.export_forecast_upload_csv import (  # noqa: E402
    DATE_ONLY_FORMAT,
    DATETIME_FORMAT,
    _excel_value,
    _is_date_only,
    _replace_atomic,
    _staging_path,
)
from src.demand_forecast.config import load_sql_defaults  # noqa: E402
from src.demand_forecast.sql import connect_sql  # noqa: E402

SQL_DEFAULTS = load_sql_defaults()
SHEET_AND_TABLE = "vw_forecast_upload_24mo"
TABLE_STYLE = "TableStyleMedium7"
PRIOR_COLUMN = "prior_forecast_value"
BACKUP_DIR = BASE / "data" / "processed" / "stats_model_24mo_backups"

# Order the planning workbooks' Power Query "Changed Type" step was built on.
VIEW_COLUMNS: tuple[str, ...] = (
    "product_bu_forecast_month", "product_code", "bu_code", "forecast_month", "model_type",
    "model_label", "model_group", "forecast_value", "lower_ci", "upper_ci", "p_order", "d_order",
    "q_order", "sp_order", "sd_order", "sq_order", "regressor_names", "regressor_details",
    "model_status", "model_status_reason", "run_id", "training_start", "training_end",
    "horizon_months_ahead", "recommended_model", "source_file", "source_row_number",
    "load_batch_id", "load_dtm", "transition_label", "forecast_confidence_note",
)

# The 0+12 sheets link to this workbook by sheet + column LETTER, so these positions are a contract
# (like PLANNING_LINK_COLUMNS for Stats_Model_Forecast.xlsx). Checked before anything is written.
LINKED_COLUMN_LETTERS: dict[str, str] = {
    "A": "product_bu_forecast_month",
    "H": "forecast_value",
    "AD": "transition_label",
    "AE": "forecast_confidence_note",
    "AF": PRIOR_COLUMN,
}


def assert_linked_columns(columns) -> None:
    from openpyxl.utils import column_index_from_string

    cols = [str(c) for c in columns]
    for letter, name in LINKED_COLUMN_LETTERS.items():
        idx = column_index_from_string(letter) - 1
        found = cols[idx] if idx < len(cols) else None
        if found != name:
            raise SystemExit(f"column {letter} must be {name!r} (the 0+12 sheets link to it), found {found!r}")


# fact_forecast_monthly_24mo has the prod/test columns minus training_history_*.
COPY_COLUMNS: tuple[str, ...] = (
    "product_code", "bu_code", "forecast_month", "model_type", "model_label", "model_group",
    "forecast_value", "lower_ci", "upper_ci", "p_order", "d_order", "q_order", "sp_order",
    "sd_order", "sq_order", "season_period", "regressor_names", "regressor_details",
    "model_status", "model_status_reason", "run_id", "training_start", "training_end",
    "horizon_months_ahead", "recommended_model", "product_bu_forecast_month_model_type",
    "source_file", "source_row_number", "load_batch_id", "load_dtm",
)

LATEST_NOTE_SQL = """
SELECT product_code, bu_code, forecast_confidence_note
FROM (
    SELECT product_code, bu_code, forecast_confidence_note,
           ROW_NUMBER() OVER (PARTITION BY product_code, bu_code ORDER BY forecast_month DESC) AS rn
    FROM dbo.vw_forecast_upload_monthly
    WHERE forecast_version = 'current' AND forecast_confidence_note IS NOT NULL
) t
WHERE rn = 1
"""

NO_HISTORY_NOTE = "No sales history yet - no statistical forecast (shown as 0); plan from Marketing"
NO_HISTORY_SQL = """
SELECT a.product_code, a.bu_code
FROM dbo.dim_product_bu_attributes a
WHERE a.forecast_status = 'active'
  AND NOT EXISTS (
      SELECT 1 FROM dbo.fact_forecast_monthly_test f
      WHERE f.run_id = ? AND LOWER(f.product_code) = LOWER(a.product_code) AND f.bu_code = a.bu_code)
  AND COALESCE((
      SELECT SUM(ABS(x.actuals)) FROM dbo.fact_actuals_monthly x
      WHERE LOWER(x.product_code) = LOWER(a.product_code) AND x.bu_code = a.bu_code), 0) = 0
ORDER BY 1, 2
"""


def _connect():
    return connect_sql(SQL_DEFAULTS.server, SQL_DEFAULTS.database, SQL_DEFAULTS.driver)


def copy_run_to_24mo(run_id: str, *, dry_run: bool) -> int:
    """Copy one planning run from fact_forecast_monthly_test into fact_forecast_monthly_24mo
    (replacing any earlier copy of the same run_id). Returns the row count copied."""
    cols = ", ".join(COPY_COLUMNS)
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM dbo.fact_forecast_monthly_test WHERE run_id = ?", run_id)
        n = int(cur.fetchone()[0])
        if n == 0:
            raise SystemExit(f"No rows for {run_id} in dbo.fact_forecast_monthly_test -- load the planning run first.")
        if dry_run:
            print(f"[dry-run] would copy {n} rows of {run_id} into dbo.fact_forecast_monthly_24mo")
            return n
        cur.execute("DELETE FROM dbo.fact_forecast_monthly_24mo WHERE run_id = ?", run_id)
        cur.execute(
            f"INSERT INTO dbo.fact_forecast_monthly_24mo ({cols}) "
            f"SELECT {cols} FROM dbo.fact_forecast_monthly_test WHERE run_id = ?",
            run_id,
        )
        cur.execute("SELECT COUNT(*) FROM dbo.fact_forecast_monthly_24mo WHERE run_id = ?", run_id)
        copied = int(cur.fetchone()[0])
        if copied != n:
            conn.rollback()
            raise SystemExit(f"Copy mismatch for {run_id}: test={n} 24mo={copied}; rolled back.")
        conn.commit()
        print(f"Copied {copied} rows of {run_id} into dbo.fact_forecast_monthly_24mo")
        return copied
    finally:
        conn.close()


def fetch_view() -> tuple[pd.DataFrame, pd.DataFrame]:
    conn = _connect()
    try:
        view = pd.read_sql_query("SELECT * FROM dbo.vw_forecast_upload_24mo", conn)
        notes = pd.read_sql_query(LATEST_NOTE_SQL, conn)
    finally:
        conn.close()
    return view, notes


def no_history_rows(run_id: str) -> pd.DataFrame:
    """Rows (forecast 0, model_type NO_HISTORY) for active catalog products with zero lifetime sales
    that the planning run could not forecast, over the run's forecast months. A product that has
    history but no forecast is NOT filled -- its planning cells keep showing CHECK."""
    conn = _connect()
    try:
        months = pd.read_sql_query(
            "SELECT DISTINCT forecast_month FROM dbo.fact_forecast_monthly_test WHERE run_id = ? ORDER BY 1",
            conn, params=[run_id])
        products = pd.read_sql_query(NO_HISTORY_SQL, conn, params=[run_id])
    finally:
        conn.close()
    if products.empty or months.empty:
        return pd.DataFrame(columns=list(VIEW_COLUMNS))
    months["forecast_month"] = pd.to_datetime(months["forecast_month"])
    df = products.merge(months, how="cross")
    df["product_bu_forecast_month"] = (
        df["product_code"] + "|" + df["bu_code"] + "|" + df["forecast_month"].dt.strftime("%b %y"))
    df["model_type"] = df["model_label"] = df["model_group"] = "NO_HISTORY"
    df["forecast_value"] = 0.0
    df["model_status"] = "no_history"
    df["model_status_reason"] = "No sales history yet; the statistical model has nothing to fit."
    df["run_id"] = run_id
    df["horizon_months_ahead"] = df.groupby(["product_code", "bu_code"]).cumcount() + 1
    df["recommended_model"] = True
    df["forecast_confidence_note"] = NO_HISTORY_NOTE
    for col in VIEW_COLUMNS:
        if col not in df.columns:
            df[col] = None
    return df[list(VIEW_COLUMNS)]


def build_frame(view: pd.DataFrame, notes: pd.DataFrame, prior: pd.DataFrame | None,
                fill: pd.DataFrame | None = None) -> pd.DataFrame:
    missing = [c for c in VIEW_COLUMNS if c not in view.columns]
    if missing:
        raise SystemExit(f"vw_forecast_upload_24mo is missing columns the planning queries read: {missing}")
    df = view[list(VIEW_COLUMNS)].copy()

    note_map = {(r.product_code, r.bu_code): r.forecast_confidence_note for r in notes.itertuples(index=False)}
    keys = list(zip(df["product_code"], df["bu_code"], strict=True))
    df["forecast_confidence_note"] = [note_map.get(k, old) for k, old in zip(keys, df["forecast_confidence_note"], strict=True)]

    if fill is not None and not fill.empty:
        have = set(df["product_bu_forecast_month"].str.lower())
        fill = fill[~fill["product_bu_forecast_month"].str.lower().isin(have)]
        df = pd.concat([df, fill], ignore_index=True)

    # XLOOKUP matches case-insensitively, so keys must be unique ignoring case.
    lower_keys = df["product_bu_forecast_month"].astype(str).str.lower()
    if lower_keys.duplicated().any():
        dupes = df.loc[lower_keys.duplicated(), "product_bu_forecast_month"].head(5).tolist()
        raise SystemExit(f"duplicate lookup keys ignoring case (XLOOKUP would pick one): {dupes}")

    if prior is not None and not prior.empty:
        prior_map = dict(zip(prior["product_bu_forecast_month"].astype(str).str.lower(), prior["forecast_value"],
                             strict=True))
        df[PRIOR_COLUMN] = lower_keys.map(prior_map)
    else:
        df[PRIOR_COLUMN] = pd.NA
    return df


def read_prior(path: Path) -> pd.DataFrame | None:
    if not path.exists():
        return None
    prior = pd.read_excel(path, sheet_name=SHEET_AND_TABLE)
    if "product_bu_forecast_month" not in prior.columns or "forecast_value" not in prior.columns:
        raise SystemExit(f"{path} is not a vw_forecast_upload_24mo export; pass --prior-xlsx explicitly.")
    return prior[["product_bu_forecast_month", "forecast_value"]]


def write_workbook(df: pd.DataFrame, xlsx_path: Path) -> Path:
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.table import Table, TableStyleInfo

    if not xlsx_path.parent.is_dir():
        raise FileNotFoundError(f"Folder does not exist: {xlsx_path.parent} (refusing to create it).")
    assert_linked_columns(df.columns)
    columns = [str(c) for c in df.columns]
    date_formats = {
        idx: (DATE_ONLY_FORMAT if _is_date_only(df[col]) else DATETIME_FORMAT)
        for idx, col in enumerate(df.columns, start=1)
        if pd.api.types.is_datetime64_any_dtype(df[col])
    }
    wb = Workbook()
    ws = wb.active
    ws.title = SHEET_AND_TABLE
    ws.append(columns)
    for r, row in enumerate(df.itertuples(index=False, name=None), start=2):
        values = [_excel_value(v) for v in row]
        ws.append(values)
        for c, v in enumerate(values, start=1):
            if isinstance(v, str) and v.startswith("="):
                ws.cell(row=r, column=c).data_type = "s"
    for col_idx, fmt in date_formats.items():
        for r in range(2, len(df) + 2):
            ws.cell(row=r, column=col_idx).number_format = fmt
    table = Table(displayName=SHEET_AND_TABLE, ref=f"A1:{get_column_letter(len(columns))}{len(df) + 1}")
    table.tableStyleInfo = TableStyleInfo(name=TABLE_STYLE, showRowStripes=True)
    ws.add_table(table)

    tmp_path = _staging_path(xlsx_path)
    try:
        wb.save(tmp_path)
        if xlsx_path.exists():
            BACKUP_DIR.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            tag = "X" if str(xlsx_path).upper().startswith("X:") else "SP"
            shutil.copy2(xlsx_path, BACKUP_DIR / f"{xlsx_path.stem}.{tag}.{stamp}.xlsx")
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    _replace_atomic(tmp_path, xlsx_path)
    return xlsx_path


def _parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--load-run-id", help="Copy this planning run from fact_forecast_monthly_test into fact_forecast_monthly_24mo first.")
    ap.add_argument("--expect-run-id", help="The planning run the export is for (default: --load-run-id). Fails if the view "
                                            "has no rows from it; warns about products an earlier run still serves "
                                            "inside its forecast window.")
    ap.add_argument("--out", type=Path, help="Workbook the planning queries read (X:\\S&OP\\<year>\\Support Files\\...).")
    ap.add_argument("--also-out", type=Path, action="append", default=[], help="Additional copy (e.g. the SharePoint Support Files).")
    ap.add_argument("--prior-xlsx", type=Path, help="Previous export for prior_forecast_value (default: --out before overwrite).")
    ap.add_argument("--fill-no-history", action="store_true",
                    help="Add 0-forecast NO_HISTORY rows for active catalog products with zero lifetime sales "
                         "that the run could not forecast (needs --load-run-id or --expect-run-id).")
    ap.add_argument("--dry-run", action="store_true", help="Copy nothing, write nothing; print the summary.")
    return ap.parse_args()


def main() -> int:
    args = _parse_args()
    if args.load_run_id:
        copy_run_to_24mo(args.load_run_id, dry_run=args.dry_run)
    view, notes = fetch_view()
    expect = args.expect_run_id or args.load_run_id
    if expect and not args.dry_run:
        run_months = pd.to_datetime(view.loc[view["run_id"] == expect, "forecast_month"])
        if run_months.empty:
            raise SystemExit(f"vw_forecast_upload_24mo has no rows from {expect}; copy it with --load-run-id first.")
        in_window = pd.to_datetime(view["forecast_month"]) >= run_months.min()
        other = view.loc[(view["run_id"] != expect) & in_window, ["product_code", "bu_code", "run_id"]].drop_duplicates()
        if not other.empty:
            print(f"[WARN] {len(other)} product(s) are served from an earlier run inside {expect}'s forecast window:")
            print(other.to_string(index=False))
    fill = None
    if args.fill_no_history:
        if not expect:
            raise SystemExit("--fill-no-history needs --load-run-id or --expect-run-id")
        fill = no_history_rows(expect)
        print(f"NO_HISTORY fill: {fill[['product_code', 'bu_code']].drop_duplicates().shape[0]} product(s): "
              f"{sorted(set(zip(fill['product_code'], fill['bu_code'], strict=True)))}")
    prior_path = args.prior_xlsx or args.out
    prior = read_prior(prior_path) if prior_path else None
    df = build_frame(view, notes, prior, fill)
    months = pd.to_datetime(df["forecast_month"])
    print(
        f"rows={len(df)} products={df[['product_code', 'bu_code']].drop_duplicates().shape[0]} "
        f"months={months.min():%Y-%m}..{months.max():%Y-%m} runs={sorted(df['run_id'].unique())} "
        f"prior_matched={int(df[PRIOR_COLUMN].notna().sum())}"
    )
    if args.dry_run or not args.out:
        print("Nothing written (dry run or no --out).")
        return 0
    for target in [args.out, *args.also_out]:
        write_workbook(df, target)
        print(f"Wrote {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
