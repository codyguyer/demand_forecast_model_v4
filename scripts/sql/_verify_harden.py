"""One-shot verification that the harden migration hides parse-failure run_ids."""
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from src.demand_forecast.config import load_sql_defaults
from scripts.sql.load_budget_only_to_sql import connect

PARSE_FAILURE_SQL = """
SELECT run_id, COUNT(*) AS rows_in_fact
FROM dbo.fact_forecast_monthly
WHERE TRY_CONVERT(
        date,
        STUFF(
            STUFF(
                SUBSTRING(run_id, CASE WHEN run_id LIKE N'RUN[_]%' THEN 5 ELSE 1 END, 8),
                5, 0, N'-'
            ),
            8, 0, N'-'
        )
    ) IS NULL
GROUP BY run_id
ORDER BY run_id
"""


def main() -> int:
    cfg = load_sql_defaults()
    conn = connect(cfg.server, cfg.database, cfg.driver)
    cur = conn.cursor()

    print("=== Run ids whose date substring FAILS to parse (should be HIDDEN by view) ===")
    cur.execute(PARSE_FAILURE_SQL)
    hidden = [(r[0], r[1]) for r in cur.fetchall()]
    print(f"  found {len(hidden)} parse-failure run_id(s):")
    for run_id, rows in hidden:
        print(f"    {run_id:<35s} rows={rows}")

    print()
    print("=== Confirm those run_ids are HIDDEN from the view ===")
    if hidden:
        placeholders = ",".join("?" * len(hidden))
        cur.execute(
            f"SELECT DISTINCT run_id FROM dbo.vw_forecast_upload_monthly WHERE run_id IN ({placeholders})",
            *[r[0] for r in hidden],
        )
        leaked = cur.fetchall()
        if leaked:
            print(f"  *** LEAK: {len(leaked)} parse-failure run_id(s) still visible: {[r[0] for r in leaked]} ***")
        else:
            print(f"  OK: all {len(hidden)} parse-failure run_id(s) are hidden from the view")

    print()
    print("=== Sanity: distinct run_ids in fact vs view ===")
    cur.execute("SELECT COUNT(DISTINCT run_id) FROM dbo.fact_forecast_monthly")
    fact_count = cur.fetchone()[0]
    cur.execute("SELECT COUNT(DISTINCT run_id) FROM dbo.vw_forecast_upload_monthly")
    view_count = cur.fetchone()[0]
    print(f"  fact distinct run_ids: {fact_count}")
    print(f"  view distinct run_ids: {view_count}")
    print(f"  hidden by harden:      {fact_count - view_count}")

    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
