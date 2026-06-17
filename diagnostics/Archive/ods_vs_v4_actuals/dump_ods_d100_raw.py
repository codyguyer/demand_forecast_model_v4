"""Dump raw ODS actuals-view rows for the D100 (Medical) BU, a given year.

Purpose: give a faithful look at sbfb_data.v_monthly_sales_actuals filtered to
the D100 product set, exported to Excel (since Excel can't connect to Postgres
here). NOT a matching exercise - it simply applies v4's authoritative D100
membership (dim_product_bu_attributes) to scope which ODS part numbers belong to
the Medical BU.

Membership rules, derived per v4 D100 dim row:
  - sku_list 'ITEM_<part>'        -> exact match on ordered_product_number
  - numeric/family product_code   -> prefix match (e.g. 224 -> 224-*, 250 -> 250-*)
  - QC* sterilizer product_code   -> QC<n>[R]- prefix
  - else (Workstations, 996 stools, 13300, Casework) -> UNRESOLVED (no ODS
    part-number form; casework family spans all BUs and can't be isolated here)

Output workbook (default to Archive):
  Tab "ODS Raw D100 <year>" - every matched raw order line (SELECT * + ODS
                              master family/subfamily appended as context).
  Tab "Scope"               - per v4 D100 code: match rule, ODS pattern, and
                              ODS line/qty counts (UNRESOLVED flagged).

Credentials: PGPASSWORD env var (Postgres); SQL Server is LocalDB/Windows auth.
"""

from __future__ import annotations

import argparse
import os
import re
import sys

import pandas as pd
import psycopg2
import pyodbc

PG = dict(
    host="psqlflex-ost-ods-a4i-cus-dev-001.postgres.database.azure.com",
    port=5432, dbname="ODS", user="cguyer", sslmode="require", connect_timeout=30,
)
SQLSERVER = (
    r"DRIVER={ODBC Driver 17 for SQL Server};"
    r"SERVER=(localdb)\MSSQLLocalDB;DATABASE=Forecast_Database;Trusted_Connection=yes"
)
NUMERIC_FAMILY = re.compile(r"^\d{3,5}$")  # 224, 250, 13300, ...


def load_d100_membership(year: int) -> pd.DataFrame:
    cn = pyodbc.connect(SQLSERVER)
    try:
        dim = pd.read_sql(
            "SELECT product_code, product_family, sku_list FROM dim_product_bu_attributes "
            "WHERE bu_code='D100' ORDER BY product_code", cn)
        v4 = pd.read_sql(
            "SELECT product_code, SUM(actuals) AS v4_actuals "
            "FROM fact_actuals_monthly WHERE bu_code='D100' "
            "AND month_start >= ? AND month_start < ? GROUP BY product_code",
            cn, params=(f"{year}-01-01", f"{year+1}-01-01"))
    finally:
        cn.close()
    # case-insensitive join: fact stores rollup names UPPER (CASEWORK), dim
    # stores title-case (Casework) - same PREVA/Preva collation gap.
    dim["_k"] = dim["product_code"].str.upper().str.strip()
    v4["_k"] = v4["product_code"].str.upper().str.strip()
    return dim.merge(v4.drop(columns=["product_code"]), on="_k", how="left").drop(columns="_k")


def resolve(dim: pd.DataFrame):
    """Return (scope_df, exact_parts:set, prefix_regex:str|None)."""
    rows, exact, prefixes_numeric, prefixes_qc = [], set(), set(), set()
    # parent bare-numeric codes (e.g. '626') so a suffixed sub-variant like
    # '626_S_WD' is only called "covered" when its parent is actually pulled.
    bare_numeric = {str(c).strip() for c in dim["product_code"]
                    if NUMERIC_FAMILY.match(str(c).strip())}
    for _, r in dim.iterrows():
        code = str(r["product_code"]).strip()
        skul = str(r["sku_list"]).strip()
        rule = ods_pat = None
        if skul.lower().startswith("item_"):
            part = skul[5:].strip()
            exact.add(part)
            rule, ods_pat = "exact (ITEM_)", f"= '{part}'"
        elif NUMERIC_FAMILY.match(code):
            prefixes_numeric.add(code)
            rule, ods_pat = "numeric prefix", f"^{code}(-|non-digit|$)"
        elif "/" in code and all(NUMERIC_FAMILY.match(p) for p in code.split("/")):
            for p in code.split("/"):
                prefixes_numeric.add(p)
            rule, ods_pat = "numeric prefix", " or ".join(f"^{p}" for p in code.split("/"))
        elif re.match(r"^QC\d+R?$", code):
            prefixes_qc.add(code)
            rule, ods_pat = "QC prefix", f"^{code}-"
        elif re.match(r"^\d{3,5}[_-]", code) and re.match(r"^(\d{3,5})", code).group(1) in bare_numeric:
            # numeric family with a sub-variant suffix (e.g. 626_S_WD) whose
            # parent bare code IS pulled - its volume is already captured.
            lead = re.match(r"^(\d{3,5})", code).group(1)
            rule, ods_pat = f"covered by {lead} prefix", f"(within ^{lead})"
        else:
            rule, ods_pat = "UNRESOLVED (no ODS part form)", ""
        rows.append({"v4_product_code": code, "v4_product_family": r["product_family"],
                     "v4_sku_list": skul, "v4_2025_actuals": r.get("v4_actuals"),
                     "match_rule": rule, "ods_pattern": ods_pat})
    scope = pd.DataFrame(rows)
    # build a single ARE regex for prefixes (longest QC first to disambiguate QC3 vs QC3R)
    parts = []
    if prefixes_numeric:
        parts.append("(?:" + "|".join(sorted(prefixes_numeric, key=len, reverse=True)) + ")(?:[^0-9]|$)")
    if prefixes_qc:
        parts.append("(?:" + "|".join(sorted(prefixes_qc, key=len, reverse=True)) + ")-")
    prefix_regex = "^(?:" + "|".join(parts) + ")" if parts else None
    return scope, exact, prefix_regex


def pull(year: int, exact: set, prefix_regex: str | None):
    pw = os.environ.get("PGPASSWORD")
    if not pw:
        sys.exit("PGPASSWORD env var not set - cannot reach Azure ODS Postgres.")
    cn = psycopg2.connect(password=pw, **PG)
    try:
        conds, params = [], []
        if prefix_regex:
            conds.append("a.ordered_product_number ~ %s")
            params.append(prefix_regex)
        if exact:
            conds.append("a.ordered_product_number = ANY(%s)")
            params.append(list(exact))
        where_prod = "(" + " OR ".join(conds) + ")" if conds else "TRUE"
        params = [f"{year}-01-01", f"{year+1}-01-01"] + params
        sql = f"""
            SELECT a.*, m.product_family AS ods_master_family,
                   m.product_subfamily AS ods_master_subfamily
            FROM sbfb_data.v_monthly_sales_actuals a
            LEFT JOIN sbfb_data.v_product_master m ON a.product_id = m.product_id
            WHERE a.actual_ship_month >= %s AND a.actual_ship_month < %s
              AND {where_prod}
            ORDER BY a.ordered_product_number, a.actual_ship_month, a.sales_order_number
        """
        raw = pd.read_sql(sql, cn, params=params)
        # per-ordered_product_number counts for the scope tab
        cur = cn.cursor()
        cur.execute(f"""
            SELECT a.ordered_product_number, count(*), sum(a.quantity)
            FROM sbfb_data.v_monthly_sales_actuals a
            WHERE a.actual_ship_month >= %s AND a.actual_ship_month < %s AND {where_prod}
            GROUP BY 1""", params)
        opn_counts = {r[0]: (r[1], float(r[2] or 0)) for r in cur.fetchall()}
    finally:
        cn.close()
    return raw, opn_counts


def attach_scope_counts(scope, raw):
    """Roll matched ODS lines back onto each v4 code's pattern for transparency."""
    lines, qty = [], []
    opn = raw["ordered_product_number"].astype(str)
    for _, s in scope.iterrows():
        code = s["v4_product_code"]
        rule = s["match_rule"]
        if rule.startswith("exact"):
            part = s["ods_pattern"].split("'")[1]
            mask = opn.eq(part)
        elif rule == "numeric prefix":
            pres = [p for p in re.findall(r"\^(\d+)", s["ods_pattern"])] or [code]
            mask = opn.str.match("^(" + "|".join(pres) + r")(\D|$)")
        elif rule == "QC prefix":
            mask = opn.str.match(f"^{code}-")
        else:
            mask = opn.eq("\0")  # none
        lines.append(int(mask.sum()))
        qty.append(float(raw.loc[mask, "quantity"].sum()))
    scope = scope.copy()
    scope["ods_2025_lines"] = lines
    scope["ods_2025_qty"] = qty
    return scope


def write_workbook(path, raw, scope, year, meta):
    from openpyxl.styles import Font, PatternFill, Alignment
    sheet_raw = f"ODS Raw D100 {year}"
    with pd.ExcelWriter(path, engine="openpyxl") as xl:
        raw.to_excel(xl, sheet_name=sheet_raw, index=False, startrow=len(meta) + 1)
        scope.to_excel(xl, sheet_name="Scope", index=False, startrow=2)
        wb = xl.book
        fill = PatternFill("solid", fgColor="1F4E78")
        # raw tab meta + header
        ws = wb[sheet_raw]
        ws.cell(1, 1, f"ODS sbfb_data.v_monthly_sales_actuals - raw rows, D100 (Medical), {year}").font = Font(bold=True, size=12)
        for i, line in enumerate(meta, start=2):
            ws.cell(i, 1, line).font = Font(italic=True, size=9, color="555555")
        hdr = len(meta) + 2
        for c in range(1, raw.shape[1] + 1):
            cell = ws.cell(hdr, c); cell.font = Font(bold=True, color="FFFFFF"); cell.fill = fill
        ws.freeze_panes = ws.cell(hdr + 1, 1)
        _autofit(ws, hdr)
        # scope tab
        sw = wb["Scope"]
        sw.cell(1, 1, f"D100 membership scope (from dim_product_bu_attributes) -> ODS match rule, {year}").font = Font(bold=True, size=12)
        for c in range(1, scope.shape[1] + 1):
            cell = sw.cell(3, c); cell.font = Font(bold=True, color="FFFFFF"); cell.fill = fill
            cell.alignment = Alignment(wrap_text=True)
        sw.freeze_panes = "A4"
        for rr in range(4, 4 + len(scope)):
            sw.cell(rr, scope.columns.get_loc("ods_2025_qty") + 1).number_format = "#,##0"
            sw.cell(rr, scope.columns.get_loc("ods_2025_lines") + 1).number_format = "#,##0"
            sw.cell(rr, scope.columns.get_loc("v4_2025_actuals") + 1).number_format = "#,##0"
        _autofit(sw, 3, cap=46)


def _autofit(ws, header_row=1, cap=34):
    from openpyxl.utils import get_column_letter
    for col in range(1, ws.max_column + 1):
        width = 10
        for row in range(header_row, min(ws.max_row, header_row + 150) + 1):
            v = ws.cell(row, col).value
            if v is not None:
                width = max(width, len(str(v)) + 2)
        ws.column_dimensions[get_column_letter(col)].width = min(width, cap)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--year", type=int, default=2025)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    dim = load_d100_membership(args.year)
    scope, exact, prefix_regex = resolve(dim)
    print(f"D100 codes: {len(dim)} | exact parts: {len(exact)} | prefix regex: {prefix_regex}")
    raw, _ = pull(args.year, exact, prefix_regex)
    print(f"Pulled {len(raw):,} raw ODS lines for {args.year}")
    scope = attach_scope_counts(scope, raw)
    unresolved = scope[scope["match_rule"].str.startswith("UNRESOLVED")]["v4_product_code"].tolist()
    print(f"Unresolved v4 codes (no ODS part form): {unresolved}")

    meta = [
        "Raw rows from the official ODS data product (raw order lines, bucketed by actual_ship_month).",
        "Scope = v4 D100 membership (dim_product_bu_attributes) applied as ODS part-number filters; see 'Scope' tab.",
        f"UNRESOLVED v4 codes NOT in this dump (no ODS part-number form): {', '.join(unresolved) if unresolved else 'none'}.",
        "Casework excluded: ODS casework family spans all BUs and cannot be isolated to D100 from this view alone.",
        "Scope tab shows v4_2025_actuals per code so coverage gaps are visible (codes with v4 volume but 0 ODS rows are not part-number-resolvable from this view). NOTE: v4 actuals are UNITS for most SKUs but DOLLARS for Casework.",
        "Last two trailing columns (ods_master_*) are joined from v_product_master for context; all other columns are the raw view.",
    ]
    out = args.out or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   f"ODS_raw_D100_{args.year}.xlsx")
    write_workbook(out, raw, scope, args.year, meta)
    print(f"Wrote {out}")


if __name__ == "__main__":
    main()
