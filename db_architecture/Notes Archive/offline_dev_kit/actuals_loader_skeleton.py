#!/usr/bin/env python3
import argparse, csv, json
from pathlib import Path

def to_number(x):
    if x is None or str(x).strip()=="": return None
    try: return float(str(x).replace(",","").strip())
    except: return None

def valid_month_key(x):
    try:
        v = int(str(x))
        y = v // 100; m = v % 100
        if 2000 <= y <= 2099 and 1 <= m <= 12:
            return v
    except: pass
    return None

def main():
    ap = argparse.ArgumentParser(description="Actuals loader (validation + last-wins dedupe; negatives allowed)")
    ap.add_argument("--input", required=True)
    ap.add_argument("--outdir", default="./out_actuals")
    args = ap.parse_args()

    inp = Path(args.input)
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    clean_path = outdir / "clean_actuals.csv"
    rej_path = outdir / "rejections_actuals.csv"

    expected = ["month_key","market_code","bu_code","product_nk","qty","dollars_usd"]

    buffer_rows = []
    rejections = []

    with inp.open(newline="", encoding="utf-8") as f:
        rdr = csv.DictReader(f)
        for c in expected:
            if c not in rdr.fieldnames:
                raise SystemExit(f"Missing required column: {c}")

        rown=1
        for row in rdr:
            rown+=1
            reason=None

            mk = valid_month_key(row.get("month_key"))
            if mk is None:
                reason="Invalid month_key"

            qty = to_number(row.get("qty"))
            usd = to_number(row.get("dollars_usd"))

            if not reason and (qty is None and usd is None):
                reason="Must provide qty or dollars_usd (or both)"

            if reason:
                rejections.append({"row_number":rown,"reason":reason,"raw_row":json.dumps(row, ensure_ascii=False)})
                continue

            key = (row.get("product_nk","").strip(), row.get("bu_code","").strip(), row.get("market_code","").strip(), mk)
            buffered = {
                "month_key": mk,
                "market_code": row.get("market_code","").strip(),
                "bu_code": row.get("bu_code","").strip(),
                "product_nk": row.get("product_nk","").strip(),
                "qty": "" if qty is None else qty,
                "dollars_usd": "" if usd is None else usd
            }
            buffer_rows.append((key, buffered))

    # Deduplicate (last-wins)
    dedup = {}
    order = []
    for k, rec in buffer_rows:
        dedup[k] = rec
        order.append(k)
    final_rows = []
    seen_keys = set()
    for k in order:
        if k in seen_keys: 
            continue
        seen_keys.add(k)
        final_rows.append(dedup[k])

    with clean_path.open("w", newline="", encoding="utf-8") as fc:
        cw = csv.DictWriter(fc, fieldnames=expected)
        cw.writeheader()
        cw.writerows(final_rows)

    with rej_path.open("w", newline="", encoding="utf-8") as fr:
        rw = csv.DictWriter(fr, fieldnames=["row_number","reason","raw_row"])
        rw.writeheader()
        rw.writerows(rejections)

    print(f"Wrote clean file: {clean_path}")
    print(f"Wrote rejections: {rej_path}")

if __name__=="__main__":
    main()
