import csv, subprocess, sys, os, tempfile, shutil, json, pathlib

def run_loader(rows):
    tmpdir = tempfile.mkdtemp()
    try:
        inp = os.path.join(tmpdir, "Forecast Upload Template.csv")
        with open(inp, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=[
                "cycle_code","plan_month_key","market_code","bu_code","product_nk","forecast_type","qty","dollars_usd","is_override","note_text"
            ])
            w.writeheader()
            for r in rows:
                w.writerow(r)
        outdir = os.path.join(tmpdir, "out")
        subprocess.check_call([sys.executable, os.path.join(os.path.dirname(__file__), "..","loader_skeleton.py"),
                               "--input", inp, "--outdir", outdir])
        # read rejections
        with open(os.path.join(outdir,"rejections.csv"), newline="", encoding="utf-8") as f:
            rej = list(csv.DictReader(f))
        with open(os.path.join(outdir,"clean_forecast.csv"), newline="", encoding="utf-8") as f:
            clean = list(csv.DictReader(f))
        return rej, clean
    finally:
        shutil.rmtree(tmpdir)

def test_requires_qty_or_dollars():
    rej, clean = run_loader([{
        "cycle_code":"2025-09","plan_month_key":"202509","market_code":"","bu_code":"","product_nk":"P1",
        "forecast_type":"units","qty":"","dollars_usd":"","is_override":"","note_text":""
    }])
    assert len(rej) == 1 and "qty" in rej[0]["reason"].lower()

def test_valid_row_passes():
    rej, clean = run_loader([{
        "cycle_code":"2025-09","plan_month_key":"202510","market_code":"NA","bu_code":"MED","product_nk":"P2",
        "forecast_type":"dollars","qty":"","dollars_usd":"1000","is_override":"yes","note_text":"ok"
    }])
    assert len(rej) == 0 and len(clean) == 1
