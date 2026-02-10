#!/usr/bin/env python3
import argparse, sys, csv, re, json
from pathlib import Path

ALLOWED_TYPES = {"units","dollars"}
TRUE_SET = {"true","1","yes","y"}
FALSE_SET = {"false","0","no","n"}

def parse_bool(x):
    if x is None: return False
    s = str(x).strip().lower()
    if s in TRUE_SET: return True
    if s in FALSE_SET: return False
    return False

def to_number(x):
    if x is None or str(x).strip() == "": return None
    s = str(x).replace(",","").strip()
    try:
        return float(s)
    except:
        return None

def valid_month_key(x):
    try:
        v = int(str(x))
        y = v // 100; m = v % 100
        if 2000 <= y <= 2099 and 1 <= m <= 12:
            return v
    except: pass
    return None

def main():
    ap = argparse.ArgumentParser(description="Forecast loader (validation + last-wins dedupe)")
    ap.add_argument("--input", required=True, help="Forecast Upload Template.csv")
    ap.add_argument("--outdir", default="./out", help="Output folder")
    args = ap.parse_args()

    inp = Path(args.input)
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    clean_path = outdir / "clean_forecast.csv"
    rej_path = outdir / "rejections.csv"

    required_cols = ["cycle_code","plan_month_key","product_nk"]
    expected_cols = ["cycle_code","plan_month_key","market_code","bu_code","product_nk","forecast_type","qty","dollars_usd","is_override","note_text"]

    buffer_rows = []  # (dup_key, buffered_row)
    rejections = []

    with inp.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for col in expected_cols:
            if col not in reader.fieldnames:
                raise SystemExit(f"Missing required column: {col}")
        rownum = 1
        for row in reader:
            rownum += 1
            reason = None

            # Required checks
            for col in required_cols:
                if not str(row.get(col,"")).strip():
                    reason = f"Missing required field: {col}"
                    break

            # plan_month_key
            pmk = valid_month_key(row.get("plan_month_key"))
            if not reason and pmk is None:
                reason = "Invalid plan_month_key (expected YYYYMM in 2000-2099)"

            # forecast_type
            ftype = str(row.get("forecast_type","")).strip().lower()
            if not reason and ftype and ftype not in ALLOWED_TYPES:
                reason = "forecast_type must be 'units' or 'dollars'"

            # qty/dollars
            qty = to_number(row.get("qty"))
            dol = to_number(row.get("dollars_usd"))
            if not reason and (qty is None and dol is None):
                reason = "Must provide qty or dollars_usd"
            if not reason and ftype == "units" and qty is None:
                reason = "qty required when forecast_type=units"
            if not reason and ftype == "dollars" and dol is None:
                reason = "dollars_usd required when forecast_type=dollars"

            # negatives rejected for forecast
            if not reason and ((qty is not None and qty < 0) or (dol is not None and dol < 0)):
                reason = "Negative values not allowed in forecast"

            # boolean normalize
            is_override = parse_bool(row.get("is_override"))

            if reason:
                rejections.append({"row_number": rownum, "reason": reason, "raw_row": json.dumps(row, ensure_ascii=False)})
                continue

            # buffer for last-wins
            dup_key = (row.get("product_nk","").strip(),
                       row.get("bu_code","").strip(),
                       row.get("market_code","").strip(),
                       pmk,
                       ftype)
            buffered = {
                "cycle_code": row.get("cycle_code","").strip(),
                "plan_month_key": pmk,
                "market_code": row.get("market_code","").strip(),
                "bu_code": row.get("bu_code","").strip(),
                "product_nk": row.get("product_nk","").strip(),
                "forecast_type": ftype,
                "qty": "" if qty is None else qty,
                "dollars_usd": "" if dol is None else dol,
                "is_override": 1 if is_override else 0,
                "note_text": row.get("note_text","").strip()[:2000]
            }
            buffer_rows.append((dup_key, buffered))

    # Deduplicate (last-wins)
    dedup = {}
    order = []
    for k, rec in buffer_rows:
        dedup[k] = rec
        order.append(k)
    seen = set()
    final_rows = []
    for k in order:
        if k in seen:
            continue
        seen.add(k)
        final_rows.append(dedup[k])

    # Write outputs
    with clean_path.open("w", newline="", encoding="utf-8") as fc:
        cw = csv.DictWriter(fc, fieldnames=expected_cols)
        cw.writeheader()
        cw.writerows(final_rows)

    with rej_path.open("w", newline="", encoding="utf-8") as fr:
        rw = csv.DictWriter(fr, fieldnames=["row_number","reason","raw_row"])
        rw.writeheader()
        rw.writerows(rejections)

    print(f"Wrote clean file: {clean_path}")
    print(f"Wrote rejections: {rej_path}")

if __name__ == "__main__":
    main()
