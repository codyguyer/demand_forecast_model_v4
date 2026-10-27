"""One-off backfill: marketing forecast history for D200 products that were missing
from the `Marketing Forecast Data.xlsx` "2026 Data" grid before the 2026-09 snapshot.

Why: the monthly marketing loader snapshots the "2026 Data" grid, and a Smart View
grid never discovers new members. CH-1000 (units on its three back SKUs), LT-1500
and 9A698001 were only typed into the grid on 2026-10-06, so snapshots 2026-01..08
hold nothing for them and FVA could not grade their marketing forecast (the P10
rehearsal showed Midmark Chairs at 635% lag-1 WAPE on 3 units of 153592 chairs).

Source: each DPC cycle's S&OP load file
    X:\\S&OP\\2026\\Dental\\{cycle}\\2026 {cycle} Dent Plan File - VS.xlsx, sheet DA
which keeps the plan for all 12 months (closed months are not overwritten with
actuals). Snapshot month n <-> cycle (n-1)+(13-n): best match against products
that WERE on the grid for every snapshot 2026-03..09 (10/11 products; 2026-05
differs only in Oct-Dec, which no lag-1/lag-3 grade reads from that snapshot).

Rows mirror the 2026-09 snapshot's shape (FY26 / D200 / Location / Americas):
    ITEM_029-11723-00/-01/-02  units   (CH-1000 sku_list carries these)
    PROD_CH-1000               dollars (units live on the backs)
    PROD_LT-1500               units + dollars
    ITEM_9A698001              units
Budget columns are NULL (not in the load file; same as the Jan-2026 backfill).

Additive: these products have no rows in the backfilled snapshots, and 2026-09+
stays the latest snapshot, so vw_marketing_forecast_monthly_2026 is unchanged.

--preview-fva inserts inside a transaction, re-runs the FVA build for the graded
months, prints every FVA row that would change, and rolls everything back.

After a real load, re-grade:
    python -m scripts.analysis.build_fva_monthly --lags 1,3 --months 2026-05..2026-09 --rebuild

Reversal:
    DELETE FROM dbo.fact_marketing_forecast_raw WHERE source_file = 'Dent Plan File - VS (DPC backfill)';
    then re-run the FVA rebuild above.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
import uuid
from datetime import date
from pathlib import Path

import openpyxl

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from src.demand_forecast.config import load_sql_defaults  # noqa: E402
from src.demand_forecast.sql import connect  # noqa: E402

SQL_DEFAULTS = load_sql_defaults()

SOURCE_FILE = "Dent Plan File - VS (DPC backfill)"
SOURCE_SHEET = "DA"
DPC_ROOT = Path(r"X:\S&OP\2026\Dental")
PERIODS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
QTY_COLS = slice(7, 19)       # DA header row 4: '1'..'12' units
DOLLAR_COLS = slice(21, 33)   # DA header row 4: 1..12 dollar sales

# product_raw -> (label regex on DA column A, load units?, load dollars?)
PRODUCTS = {
    "ITEM_029-11723-00": (r"\(029-11723-00\)", True, False),
    "ITEM_029-11723-01": (r"\(029-11723-01\)", True, False),
    "ITEM_029-11723-02": (r"\(029-11723-02\)", True, False),
    "PROD_CH-1000": (r"\(CH-1000-001\)", False, True),
    "PROD_LT-1500": (r"\(LT-1500-XXX\)", True, True),
    "ITEM_9A698001": (r"^\s*9A698001\b", True, False),
}


def cycle_for(snapshot: date) -> str:
    n = snapshot.month
    return f"{n - 1}+{13 - n}"


def parse_snapshots(spec: str) -> list[date]:
    a, b = (s.strip() for s in spec.split(".."))
    start = date(int(a[:4]), int(a[5:7]), 1)
    end = date(int(b[:4]), int(b[5:7]), 1)
    out = []
    while start <= end:
        out.append(start)
        start = date(start.year + start.month // 12, start.month % 12 + 1, 1)
    return out


def _num(v) -> float:
    return float(v) if isinstance(v, (int, float)) else 0.0


def read_cycle(snapshot: date) -> tuple[Path, dict[str, dict]]:
    cyc = cycle_for(snapshot)
    path = DPC_ROOT / cyc / f"2026 {cyc} Dent Plan File - VS.xlsx"
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        rows = list(wb[SOURCE_SHEET].iter_rows(max_col=34, values_only=True))
    finally:
        wb.close()
    hdr = rows[3]
    if [str(x) for x in hdr[QTY_COLS]] != [str(m) for m in range(1, 13)] or \
            [str(x) for x in hdr[DOLLAR_COLS]] != [str(m) for m in range(1, 13)]:
        raise ValueError(f"{path.name}: DA row 4 is not the expected 1..12 units / 1..12 dollars header")
    found: dict[str, dict] = {}
    for product, (pattern, _, _) in PRODUCTS.items():
        hits = [(i + 1, r) for i, r in enumerate(rows)
                if r and isinstance(r[0], str) and re.search(pattern, r[0], re.I)]
        if len(hits) != 1:
            raise ValueError(f"{path.name}: {product} label /{pattern}/ matched {len(hits)} rows (need exactly 1)")
        excel_row, r = hits[0]
        found[product] = {"excel_row": excel_row, "label": r[0].strip(),
                          "qty": [_num(x) for x in r[QTY_COLS]],
                          "dollars": [_num(x) for x in r[DOLLAR_COLS]]}
    return path, found


def build_rows(snapshots: list[date], batch_id: str) -> list[tuple]:
    rows = []
    for snap in snapshots:
        path, found = read_cycle(snap)
        seq = 0  # PK is (source_file, sheet, snapshot, source_row_number); the Excel row is in the payload
        for product, (_, use_qty, use_dollars) in PRODUCTS.items():
            rec = found[product]
            for m, period in enumerate(PERIODS):
                payload = {"cycle_file": str(path), "excel_row": rec["excel_row"], "label": rec["label"],
                           "period": period}
                seq += 1
                rows.append((
                    SOURCE_FILE, SOURCE_SHEET, snap.isoformat(), seq,
                    "FY26", "D200", "Location", "Americas", product, period,
                    rec["dollars"][m] if use_dollars else 0.0,
                    rec["qty"][m] if use_qty else 0.0,
                    None, None,
                    json.dumps(payload), batch_id,
                ))
    return rows


INSERT_SQL = """
INSERT INTO dbo.fact_marketing_forecast_raw
(source_file,source_sheet,snapshot_month,source_row_number,fiscal_year_raw,bu_raw,location_raw,geography_raw,product_raw,period_raw,
 forecast_dollars_fcst_only,forecast_qty_fcst_only,budget_dollars,budget_qty,row_payload_json,load_batch_id)
VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
"""


def existing_conflicts(cur, snapshots: list[date]) -> int:
    """Rows for these products already in the target snapshots from any OTHER source."""
    ph = ",".join("?" for _ in snapshots)
    pp = ",".join("?" for _ in PRODUCTS)
    cur.execute(
        f"SELECT COUNT(*) FROM dbo.fact_marketing_forecast_raw WHERE snapshot_month IN ({ph}) "
        f"AND UPPER(TRIM(product_raw)) IN ({pp}) AND source_file <> ?",
        *[s.isoformat() for s in snapshots], *PRODUCTS, SOURCE_FILE)
    return int(cur.fetchone()[0])


def preview_fva(cur, months: list[date]) -> list[dict]:
    spec = importlib.util.spec_from_file_location("_fva", BASE / "scripts" / "analysis" / "build_fva_monthly.py")
    fva = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fva)
    canon = fva.load_canonical_case_map(cur)
    alias_map, uom_map, _ = fva.load_catalog_maps(cur)
    run_dates = fva.fetch_run_dates(cur)
    ph = ",".join("?" for _ in months)
    cur.execute(
        "SELECT target_month, product_code, bu_code, lag_months, forecaster, forecast_value, actual "
        f"FROM dbo.fact_forecast_fva_monthly WHERE lag_months IN (1, 3) AND target_month IN ({ph})",
        *months)
    old = {(r[0], r[1], r[2], int(r[3]), r[4]): (r[5], r[6]) for r in cur.fetchall()}
    new = {}
    for m in months:
        for lag in (1, 3):
            df, _ = fva.build_month_lag(cur, m, lag, run_dates, canon, alias_map, uom_map)
            for r in df.itertuples(index=False):
                new[(r.target_month, r.product_code, r.bu_code, int(r.lag_months), r.forecaster)] = (
                    r.forecast_value, r.actual)

    def norm(v):
        return None if v is None or v != v else round(float(v), 4)

    diffs = []
    for k in sorted(set(old) | set(new), key=str):
        o, n = old.get(k), new.get(k)
        if o is None or n is None or norm(o[0]) != norm(n[0]) or norm(o[1]) != norm(n[1]):
            diffs.append({"key": [str(x) for x in k], "old": o and [norm(x) for x in o],
                          "new": n and [norm(x) for x in n]})
    return diffs


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--server", default=SQL_DEFAULTS.server)
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument("--snapshots", default="2026-04..2026-08", help="snapshot range YYYY-MM..YYYY-MM")
    ap.add_argument("--dry-run", action="store_true", help="read the cycle files and print the values; no SQL")
    ap.add_argument("--preview-fva", default=None,
                    help="YYYY-MM..YYYY-MM: insert in a transaction, diff the FVA build for these months, roll back")
    args = ap.parse_args()

    snapshots = parse_snapshots(args.snapshots)
    batch_id = str(uuid.uuid4())
    rows = build_rows(snapshots, batch_id)
    if args.dry_run:
        for snap in snapshots:
            print(f"snapshot {snap:%Y-%m} <- cycle {cycle_for(snap)}")
            for product, (_, use_qty, use_dollars) in PRODUCTS.items():
                vals = [r for r in rows if r[2] == snap.isoformat() and r[8] == product]
                q = " ".join(f"{r[11]:g}" for r in vals) if use_qty else "-"
                d = f"${sum(r[10] for r in vals):,.0f}/yr" if use_dollars else ""
                print(f"  {product:<20} units {q}  {d}")
        print(f"rows_to_write: {len(rows)}")
        return 0

    conn = connect(args.server, args.database, args.driver)
    try:
        cur = conn.cursor()
        conflicts = existing_conflicts(cur, snapshots)
        if conflicts:
            raise RuntimeError(f"{conflicts} rows for these products already exist in the target snapshots "
                               "from another source; refusing to double-load")
        if args.preview_fva:
            cur.execute("DELETE FROM dbo.fact_marketing_forecast_raw WHERE source_file = ?", SOURCE_FILE)
            cur.fast_executemany = True
            cur.executemany(INSERT_SQL, rows)
            diffs = preview_fva(cur, parse_snapshots(args.preview_fva))
            conn.rollback()
            print(json.dumps({"rows_inserted_then_rolled_back": len(rows), "fva_row_changes": len(diffs),
                              "changes": diffs}, indent=1, default=str))
            return 0

        manifest = {"load_scope": "marketing_forecast_dpc_backfill", "snapshots": [s.isoformat() for s in snapshots],
                    "cycles": [cycle_for(s) for s in snapshots], "products": list(PRODUCTS), "row_count": len(rows)}
        cur.execute(
            "INSERT INTO dbo.etl_load_audit (load_batch_id,load_status,initiated_by,source_manifest,notes) "
            "VALUES (?,'RUNNING',SUSER_SNAME(),?,?)",
            batch_id, json.dumps(manifest), "marketing_forecast_dpc_backfill_loader")
        # Idempotent: re-running replaces the prior backfill set.
        cur.execute("DELETE FROM dbo.fact_marketing_forecast_raw WHERE source_file = ?", SOURCE_FILE)
        cur.fast_executemany = True
        cur.executemany(INSERT_SQL, rows)
        cur.execute(
            "UPDATE dbo.etl_load_audit SET load_finished_at_utc=SYSUTCDATETIME(),load_status='SUCCESS' "
            "WHERE load_batch_id=?", batch_id)
        conn.commit()
    except Exception as ex:
        conn.rollback()
        try:
            cur = conn.cursor()
            cur.execute(
                "UPDATE dbo.etl_load_audit SET load_finished_at_utc=SYSUTCDATETIME(),load_status='FAILED',"
                "error_message=? WHERE load_batch_id=?", str(ex), batch_id)
            conn.commit()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    print(json.dumps({"load_batch_id": batch_id, "rows_loaded": len(rows)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
