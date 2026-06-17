"""Compare ODS raw order-line actuals vs v4 (Essbase) monthly actuals.

Pulls raw shipped order lines from the Azure ODS data product
``sbfb_data.v_monthly_sales_actuals`` for a single product family (matched by a
prefix on ``ordered_product_number``, since the ODS view carries raw part
numbers and no forecast ``group_key``), and compares the monthly summed
quantity (units) against the v4 forecast DB ``fact_actuals_monthly`` actuals.

Output workbook has two tabs:
  1. "ODS Raw <code>"      - every raw ODS order line for the family (SELECT *).
  2. "Monthly Analysis"    - month x source comparison with variance columns.

Template: defaults to D100 / 224 (Ritter Barrier-Free Exam Chairs). Re-point to
another SKU with --bu / --product-code / --prefix.

Credentials:
  - Postgres password is read from the PGPASSWORD environment variable only.
  - SQL Server is local (LocalDB, Windows auth).
"""

from __future__ import annotations

import argparse
import os
import sys

import pandas as pd
import psycopg2
import pyodbc

PG = dict(
    host="psqlflex-ost-ods-a4i-cus-dev-001.postgres.database.azure.com",
    port=5432,
    dbname="ODS",
    user="cguyer",
    sslmode="require",
    connect_timeout=30,
)
SQLSERVER = (
    r"DRIVER={ODBC Driver 17 for SQL Server};"
    r"SERVER=(localdb)\MSSQLLocalDB;DATABASE=Forecast_Database;Trusted_Connection=yes"
)

# Curated, business-friendly column order for the raw tab (SELECT * preserved,
# but reordered so the useful identifiers lead).
RAW_LEAD_COLS = [
    "actual_ship_month", "actual_ship_date", "booked_date", "invoice_date",
    "sales_order_number", "order_type", "order_status", "line_number",
    "line_type", "line_status", "ordered_product_number", "internal_product_number",
    "product_description", "quantity", "unit_of_measure", "unit_price",
    "line_extended_price", "sold_to_customer_name", "ship_to_location",
    "invoice_number", "invoice_amount",
]


def pull_ods_raw(prefix_regex: str) -> pd.DataFrame:
    pw = os.environ.get("PGPASSWORD")
    if not pw:
        sys.exit("PGPASSWORD env var not set - cannot reach Azure ODS Postgres.")
    cn = psycopg2.connect(password=pw, **PG)
    try:
        sql = (
            "SELECT * FROM sbfb_data.v_monthly_sales_actuals "
            "WHERE ordered_product_number ~ %s "
            "ORDER BY actual_ship_month, sales_order_number, line_number"
        )
        df = pd.read_sql(sql, cn, params=(prefix_regex,))
    finally:
        cn.close()
    # reorder columns: curated leaders first, then any remaining
    lead = [c for c in RAW_LEAD_COLS if c in df.columns]
    rest = [c for c in df.columns if c not in lead]
    return df[lead + rest]


def monthly_ods(df: pd.DataFrame) -> pd.DataFrame:
    """Monthly quantity cuts from the raw ODS lines."""
    d = df.copy()
    d["m"] = pd.to_datetime(d["actual_ship_month"]).dt.to_period("M")
    is_std = d["order_type"].eq("Standard Order")
    is_intl = d["order_type"].eq("International Order")
    is_ret = d["line_type"].str.startswith("Return", na=False)
    g = d.groupby("m")
    out = pd.DataFrame({
        "ods_total_qty": g["quantity"].sum(),
        "ods_standard_qty": d[is_std].groupby("m")["quantity"].sum(),
        "ods_international_qty": d[is_intl].groupby("m")["quantity"].sum(),
        "ods_return_lines_qty": d[is_ret].groupby("m")["quantity"].sum(),
        "ods_lines": g.size(),
    })
    return out.fillna(0.0)


def pull_v4(bu: str, product_code: str) -> pd.DataFrame:
    cn = pyodbc.connect(SQLSERVER)
    try:
        df = pd.read_sql(
            "SELECT month_start, actuals, bookings FROM fact_actuals_monthly "
            "WHERE product_code = ? AND bu_code = ? ORDER BY month_start",
            cn, params=(product_code, bu),
        )
    finally:
        cn.close()
    df["m"] = pd.to_datetime(df["month_start"]).dt.to_period("M")
    return df.set_index("m")[["actuals", "bookings"]].rename(
        columns={"actuals": "v4_actuals_units", "bookings": "v4_bookings_usd"}
    )


def build_analysis(ods_m: pd.DataFrame, v4_m: pd.DataFrame) -> pd.DataFrame:
    a = ods_m.join(v4_m, how="outer").fillna(0.0)
    a.index = a.index.to_timestamp()
    a.index.name = "month"
    a = a.sort_index()
    # variances vs v4 actuals (units). ODS gross total is the empirical match to
    # v4 for this family (v4 actuals include international); the standard-only cut
    # is shown for reference but runs systematically below v4.
    a["var_total_minus_v4"] = a["ods_total_qty"] - a["v4_actuals_units"]
    a["var_standard_minus_v4"] = a["ods_standard_qty"] - a["v4_actuals_units"]

    def _pct(num_col):
        return a.apply(
            lambda r: (r[num_col] - r["v4_actuals_units"]) / r["v4_actuals_units"]
            if r["v4_actuals_units"] else (1.0 if r[num_col] else 0.0),
            axis=1,
        )

    a["pct_total_vs_v4"] = _pct("ods_total_qty")
    a["pct_standard_vs_v4"] = _pct("ods_standard_qty")

    # status flag for the month (graded on the gross-total match)
    def flag(r):
        if r["ods_total_qty"] == 0 and r["v4_actuals_units"] == 0:
            return "no data (future/empty)"
        if r["ods_total_qty"] == 0 and r["v4_actuals_units"] > 0:
            return "ODS MISSING (v4 has data)"
        if r["v4_actuals_units"] == 0 and r["ods_total_qty"] > 0:
            return "v4 missing (ODS has data)"
        if abs(r["pct_total_vs_v4"]) <= 0.03:
            return "match (<=3%)"
        if abs(r["pct_total_vs_v4"]) <= 0.10:
            return "close (3-10%)"
        return "differs (>10%)"
    a["status"] = a.apply(flag, axis=1)
    return a.reset_index()


def write_workbook(path, raw, analysis, meta):
    with pd.ExcelWriter(path, engine="openpyxl") as xl:
        analysis.to_excel(xl, sheet_name="Monthly Analysis", index=False, startrow=len(meta) + 2)
        raw.to_excel(xl, sheet_name=f"ODS Raw {meta_code(meta)}", index=False)
        wb = xl.book
        # ---- write meta header block on analysis sheet ----
        ws = wb["Monthly Analysis"]
        from openpyxl.styles import Font, PatternFill, Alignment
        ws.cell(1, 1, "ODS v_monthly_sales_actuals  vs  v4 fact_actuals_monthly").font = Font(bold=True, size=13)
        for i, line in enumerate(meta, start=2):
            ws.cell(i, 1, line).font = Font(italic=True, size=9, color="555555")
        # header styling for the analysis table
        hdr_row = len(meta) + 3
        fill = PatternFill("solid", fgColor="1F4E78")
        for c in range(1, analysis.shape[1] + 1):
            cell = ws.cell(hdr_row, c)
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = fill
            cell.alignment = Alignment(horizontal="center", wrap_text=True)
        ws.freeze_panes = ws.cell(hdr_row + 1, 2)
        # number formats
        ncols = {c: i + 1 for i, c in enumerate(analysis.columns)}
        for r in range(hdr_row + 1, hdr_row + 1 + len(analysis)):
            ws.cell(r, ncols["month"]).number_format = "yyyy-mm"
            for col in ["ods_total_qty", "ods_standard_qty", "ods_international_qty",
                        "ods_return_lines_qty", "ods_lines", "v4_actuals_units",
                        "var_total_minus_v4", "var_standard_minus_v4"]:
                ws.cell(r, ncols[col]).number_format = "#,##0"
            ws.cell(r, ncols["v4_bookings_usd"]).number_format = "$#,##0"
            ws.cell(r, ncols["pct_total_vs_v4"]).number_format = "0.0%"
            ws.cell(r, ncols["pct_standard_vs_v4"]).number_format = "0.0%"
        _autofit(ws, header_row=hdr_row)
        # ---- raw sheet styling ----
        rws = wb[f"ODS Raw {meta_code(meta)}"]
        for c in range(1, raw.shape[1] + 1):
            cell = rws.cell(1, c)
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = fill
        rws.freeze_panes = "A2"
        _autofit(rws, header_row=1, cap=42)


def _autofit(ws, header_row=1, cap=32):
    from openpyxl.utils import get_column_letter
    for col in range(1, ws.max_column + 1):
        width = 10
        for row in range(header_row, min(ws.max_row, header_row + 200) + 1):
            v = ws.cell(row, col).value
            if v is not None:
                width = max(width, len(str(v)) + 2)
        ws.column_dimensions[get_column_letter(col)].width = min(width, cap)


def meta_code(meta):
    return meta[-1]  # last meta line stashes the short code


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bu", default="D100")
    ap.add_argument("--product-code", default="224", help="v4 fact_actuals_monthly product_code")
    ap.add_argument("--prefix", default="224", help="leading code matched on ODS ordered_product_number")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    prefix_regex = f"^{args.prefix}"
    print(f"Pulling ODS raw lines for ordered_product_number ~ '{prefix_regex}' ...")
    raw = pull_ods_raw(prefix_regex)
    print(f"  {len(raw):,} raw order lines")
    ods_m = monthly_ods(raw)
    v4_m = pull_v4(args.bu, args.product_code)
    print(f"  v4 actuals months: {len(v4_m)}")
    analysis = build_analysis(ods_m, v4_m)

    code = f"{args.bu} {args.prefix}"
    meta = [
        f"Family: {code}   (ODS match: ordered_product_number ~ '{prefix_regex}'; v4: product_code='{args.product_code}', bu_code='{args.bu}')",
        f"ODS source: Azure sbfb_data.v_monthly_sales_actuals (raw shipped order lines, bucketed by actual_ship_month).",
        "v4 source: SQL Server Forecast_Database.dbo.fact_actuals_monthly (Essbase-derived actuals in units).",
        "Headline comparable = ODS GROSS total qty vs v4 actuals units (empirically the closest match; v4 224 actuals include International). 'pct_standard_vs_v4' is shown for reference and runs ~5% below v4.",
        "NOTE: ODS feed lags - recent months may read 0 in ODS while v4 is complete. Confirm ODS load date before trusting recent months.",
        code,  # stashed short code for sheet naming (consumed by meta_code)
    ]
    out = args.out or os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        f"ODS_vs_v4_actuals_{args.bu}_{args.prefix}.xlsx",
    )
    write_workbook(out, raw, analysis, meta)
    print(f"Wrote {out}")


if __name__ == "__main__":
    main()
