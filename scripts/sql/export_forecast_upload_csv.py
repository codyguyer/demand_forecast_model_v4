"""Export dbo.vw_forecast_upload_monthly to a stable-named CSV for Excel.

Excel workbooks point at data/processed/forecast_upload_monthly.csv and
refresh from it, replacing the direct-to-Postgres connection that Excel
could not hold. The filename is stable on purpose so workbook links never
need rewiring; each run overwrites the file in place.

Run standalone:
    python -m scripts.sql.export_forecast_upload_csv

The full pipeline (scripts/run_full_pipeline_sql.py) runs this automatically
as a final stage after the stage-3 forecast load when the forecast target
table is 'prod'.
"""

import argparse
import os
import sys
from pathlib import Path

import pandas as pd

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.sql import connect_sql


SQL_DEFAULTS = load_sql_defaults()
DEFAULT_OUTPUT = BASE / "data" / "processed" / "forecast_upload_monthly.csv"

EXPORT_SQL = "SELECT * FROM dbo.vw_forecast_upload_monthly"


def _date_only(df: pd.DataFrame) -> pd.DataFrame:
    """Render midnight-only datetime columns as YYYY-MM-DD for Excel."""
    for col in df.columns:
        if pd.api.types.is_datetime64_any_dtype(df[col]):
            series = df[col]
            times = series.dropna()
            if times.empty or (times.dt.normalize() == times).all():
                df[col] = series.dt.strftime("%Y-%m-%d")
    return df


def export_forecast_upload_csv(
    *,
    server: str,
    database: str,
    driver: str,
    output_path: Path,
    min_rows: int = 1,
) -> int:
    conn = connect_sql(server, database, driver)
    try:
        df = pd.read_sql_query(EXPORT_SQL, conn)
    finally:
        conn.close()

    if len(df) < min_rows:
        raise RuntimeError(
            f"vw_forecast_upload_monthly returned {len(df)} row(s); expected at least "
            f"{min_rows}. Refusing to overwrite {output_path.name} with an empty export."
        )

    df = _date_only(df)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_suffix(output_path.suffix + ".tmp")
    # utf-8-sig so Excel detects the encoding when opening the CSV directly.
    df.to_csv(tmp_path, index=False, encoding="utf-8-sig")
    try:
        os.replace(tmp_path, output_path)
    except PermissionError as exc:
        tmp_path.unlink(missing_ok=True)
        raise PermissionError(
            f"Could not overwrite {output_path} -- close it in Excel and re-run."
        ) from exc

    print(f"Exported {len(df)} rows x {len(df.columns)} cols -> {output_path}")
    return len(df)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Export dbo.vw_forecast_upload_monthly to a CSV for Excel refresh."
    )
    parser.add_argument("--server", default=SQL_DEFAULTS.server)
    parser.add_argument("--database", default=SQL_DEFAULTS.database)
    parser.add_argument("--driver", default=SQL_DEFAULTS.driver)
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    parser.add_argument(
        "--min-rows",
        type=int,
        default=1,
        help="Fail (and keep the existing CSV) if the view returns fewer rows than this.",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    export_forecast_upload_csv(
        server=args.server,
        database=args.database,
        driver=args.driver,
        output_path=Path(args.output).resolve(),
        min_rows=args.min_rows,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
