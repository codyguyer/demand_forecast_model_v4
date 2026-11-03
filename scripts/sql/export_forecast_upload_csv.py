"""Export dbo.vw_forecast_upload_monthly for Excel: stable CSV + Stats_Model_Forecast.xlsx.

Two destinations, one query:

1. ``data/processed/forecast_upload_monthly.csv`` -- the stable-named CSV that
   Excel workbooks inside this repo refresh from (replacing the direct
   Excel -> Postgres connection that Excel could not hold).
2. ``Stats_Model_Forecast.xlsx`` in the S&OP Demand Planning SharePoint sync
   folder -- the workbook every planning file on the X: S&OP share links to
   (``[Stats_Model_Forecast.xlsx]Forecast_Data!$A:$A`` / ``$H:$H`` ...).
   Its location is machine-specific, so it is read from the git-ignored
   ``.local/forecast_publish.json`` (key ``stats_model_forecast_xlsx``; see
   ``config/forecast_publish.example.json``) or passed as ``--publish-xlsx``.
   When neither is set the workbook publish is skipped with a notice and the
   CSV is still written.

Both filenames are stable on purpose so workbook links never need rewiring;
each run overwrites the files in place (unique tmp file + atomic replace, never
a partial file). The workbook keeps sheet ``Forecast_Data``, the Excel Table
``vw_forecast_upload_monthly`` and the first 32 column positions the planning
links depend on; new view columns are appended after them. The column contract
is checked BEFORE either file is written, so drift leaves both untouched.

Run standalone:
    python -m scripts.sql.export_forecast_upload_csv
    python -m scripts.sql.export_forecast_upload_csv --no-publish-xlsx
    python -m scripts.sql.export_forecast_upload_csv --publish-xlsx <path-to-Stats_Model_Forecast.xlsx>

The full pipeline (scripts/run_full_pipeline_sql.py) runs this automatically
as a final stage after the stage-3 forecast load when the forecast target
table is 'prod'.

Spike-screen hold: when the pipeline's forecast_spike_screen flags a watch-list
product it records a hold in outputs/forecast_spike_screen/publish_hold.json.
While that hold is open this script publishes NOTHING (neither the CSV nor the
workbook) and exits 4, until it is run with ``--release-spike-hold <run_id>`` for
the held run after the review page has been checked. The release is recorded in
the hold file with who and when.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from src.demand_forecast import forecast_spike_screen as spike_screen  # noqa: E402
from src.demand_forecast.config import load_sql_defaults  # noqa: E402
from src.demand_forecast.sql import connect_sql  # noqa: E402

SPIKE_HOLD_FILE = BASE / "outputs" / "forecast_spike_screen" / "publish_hold.json"

SQL_DEFAULTS = load_sql_defaults()
DEFAULT_OUTPUT = BASE / "data" / "processed" / "forecast_upload_monthly.csv"

# Machine-specific publish target (git-ignored). Template: config/forecast_publish.example.json
PUBLISH_CONFIG_PATH = BASE / ".local" / "forecast_publish.json"
PUBLISH_CONFIG_KEY = "stats_model_forecast_xlsx"
# One rolling local copy of the workbook as it was before the last overwrite.
# SharePoint version history on the published file is the real safety net.
DEFAULT_BACKUP_PATH = BASE / "data" / "processed" / "Stats_Model_Forecast.prev.xlsx"

EXPORT_SQL = "SELECT * FROM dbo.vw_forecast_upload_monthly"

STATS_MODEL_SHEET = "Forecast_Data"
STATS_MODEL_TABLE = "vw_forecast_upload_monthly"
STATS_MODEL_TABLE_STYLE = "TableStyleMedium7"

# The S&OP planning workbooks address Stats_Model_Forecast.xlsx by sheet name and
# column LETTER (whole-column XLOOKUPs on A:A, H:H, AE:AE, AF:AF). These 32 columns
# must therefore stay in exactly this order at the front of the sheet. Columns the
# view adds later are appended after AF and are safe.
PLANNING_LINK_COLUMNS: tuple[str, ...] = (
    "product_bu_forecast_month_version",
    "product_code",
    "bu_code",
    "forecast_month",
    "model_type",
    "model_label",
    "model_group",
    "forecast_value",
    "lower_ci",
    "upper_ci",
    "p_order",
    "d_order",
    "q_order",
    "sp_order",
    "sd_order",
    "sq_order",
    "regressor_names",
    "regressor_details",
    "model_status",
    "model_status_reason",
    "run_id",
    "training_start",
    "training_end",
    "horizon_months_ahead",
    "recommended_model",
    "source_file",
    "source_row_number",
    "load_batch_id",
    "load_dtm",
    "forecast_version",
    "transition_label",
    "forecast_confidence_note",
)

REPLACE_ATTEMPTS = 3
REPLACE_RETRY_SECONDS = 2.0

DATE_ONLY_FORMAT = "yyyy-mm-dd"
DATETIME_FORMAT = "yyyy-mm-dd hh:mm:ss"

_YEAR_FOLDER_RE = re.compile(r"^20\d{2}$")


# --------------------------------------------------------------------------- shared
def _is_date_only(series: pd.Series) -> bool:
    times = series.dropna()
    return times.empty or bool((times.dt.normalize() == times).all())


def _date_only(df: pd.DataFrame) -> pd.DataFrame:
    """Render midnight-only datetime columns as YYYY-MM-DD for the CSV."""
    for col in df.columns:
        if pd.api.types.is_datetime64_any_dtype(df[col]) and _is_date_only(df[col]):
            df[col] = df[col].dt.strftime("%Y-%m-%d")
    return df


def _staging_path(target: Path) -> Path:
    """Unique sibling tmp file (``<name>.<pid>-<uuid>.tmp``).

    Unique per invocation so a pipeline run and a standalone retry can never share
    (or delete) each other's staged file; the ``.tmp`` suffix keeps OneDrive from
    syncing it.
    """
    return target.with_name(f"{target.name}.{os.getpid()}-{uuid.uuid4().hex[:12]}.tmp")


def _replace_atomic(
    tmp_path: Path,
    target: Path,
    *,
    attempts: int = REPLACE_ATTEMPTS,
    retry_seconds: float = REPLACE_RETRY_SECONDS,
) -> None:
    """os.replace with a short retry for transient Excel / OneDrive locks.

    On failure the tmp file is removed and the existing target is left untouched.
    """
    try:
        for attempt in range(1, attempts + 1):
            try:
                os.replace(tmp_path, target)
                return
            except PermissionError as exc:
                if attempt < attempts:
                    print(
                        f"{target.name} is locked (attempt {attempt}/{attempts}); "
                        f"retrying in {retry_seconds:g}s ..."
                    )
                    time.sleep(retry_seconds)
                    continue
                raise PermissionError(
                    f"Could not overwrite {target} -- close it in Excel and re-run."
                ) from exc
    finally:
        tmp_path.unlink(missing_ok=True)


NEWER_RUNS_SQL = """
SELECT run_id, MIN(load_dtm) AS first_loaded
FROM dbo.fact_forecast_monthly
GROUP BY run_id
HAVING MIN(load_dtm) > (SELECT MIN(load_dtm) FROM dbo.fact_forecast_monthly WHERE run_id = ?)
ORDER BY first_loaded
"""


def runs_loaded_after(run_id: str, *, server: str, database: str, driver: str) -> list[str]:
    """Prod runs whose load started after ``run_id``'s. A /forecast-spike-fix reload
    patches rows under the SAME run_id, so it never counts as a newer run."""
    conn = connect_sql(server, database, driver)
    try:
        df = pd.read_sql_query(NEWER_RUNS_SQL, conn, params=[run_id])
    finally:
        conn.close()
    return [str(r) for r in df["run_id"]]


def fetch_upload_view(*, server: str, database: str, driver: str) -> pd.DataFrame:
    conn = connect_sql(server, database, driver)
    try:
        return pd.read_sql_query(EXPORT_SQL, conn)
    finally:
        conn.close()


# --------------------------------------------------------------------------- CSV
def write_upload_csv(df: pd.DataFrame, output_path: Path) -> Path:
    csv_df = _date_only(df.copy())
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = _staging_path(output_path)
    try:
        # utf-8-sig so Excel detects the encoding when opening the CSV directly.
        csv_df.to_csv(tmp_path, index=False, encoding="utf-8-sig")
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    _replace_atomic(tmp_path, output_path)
    return output_path


# --------------------------------------------------------------------------- XLSX
def _excel_value(value):
    """Coerce a pandas/numpy scalar into something openpyxl writes faithfully."""
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(value, pd.Timestamp):
        return value.to_pydatetime()
    if isinstance(value, np.datetime64):
        return pd.Timestamp(value).to_pydatetime()
    if hasattr(value, "item") and not isinstance(value, (str, bytes)):
        try:
            return value.item()
        except (ValueError, AttributeError):
            return value
    return value


def assert_planning_link_columns(columns) -> None:
    """Fail loudly if the sheet layout would break the planning links.

    - the first 32 columns must be PLANNING_LINK_COLUMNS in order (column letters)
    - every header must be non-blank and unique case-insensitively (Excel Table rule)
    """
    got_all = [str(c) if c is not None else "" for c in columns]
    got = got_all[: len(PLANNING_LINK_COLUMNS)]
    if tuple(got) != PLANNING_LINK_COLUMNS:
        padded = got + [None] * (len(PLANNING_LINK_COLUMNS) - len(got))
        mismatches = [
            f"  col {i + 1}: expected {exp!r}, got {act!r}"
            for i, (exp, act) in enumerate(zip(PLANNING_LINK_COLUMNS, padded, strict=True))
            if exp != act
        ]
        raise RuntimeError(
            "vw_forecast_upload_monthly column order no longer matches the planning-link "
            "contract (first 32 columns). Refusing to overwrite Stats_Model_Forecast.xlsx "
            "because the S&OP planning files address it by column letter.\n"
            + "\n".join(mismatches)
        )
    blanks = [i + 1 for i, name in enumerate(got_all) if not name.strip()]
    if blanks:
        raise RuntimeError(
            f"vw_forecast_upload_monthly has blank column header(s) at position(s) {blanks}; "
            "an Excel Table cannot carry them. Refusing to overwrite Stats_Model_Forecast.xlsx."
        )
    seen: dict[str, str] = {}
    dupes = []
    for name in got_all:
        key = name.strip().casefold()
        if key in seen:
            dupes.append((seen[key], name))
        else:
            seen[key] = name
    if dupes:
        raise RuntimeError(
            "vw_forecast_upload_monthly has case-insensitively duplicated column headers "
            f"{dupes}; an Excel Table requires unique headings. Refusing to overwrite "
            "Stats_Model_Forecast.xlsx."
        )


def _stage_backup(xlsx_path: Path, backup_path: Path) -> None:
    """Copy the current published workbook to the rolling backup, atomically."""
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_backup = _staging_path(backup_path)
    try:
        shutil.copy2(xlsx_path, tmp_backup)
        os.replace(tmp_backup, backup_path)
    finally:
        tmp_backup.unlink(missing_ok=True)


def warn_if_publish_year_mismatch(xlsx_path: Path, today: datetime | None = None) -> str | None:
    """Return (and print) a prominent warning when the path's year folder is not this year.

    The S&OP library keeps one ``<year>/Support Files`` folder per year and the config
    path is explicit on purpose; this makes a forgotten January rollover loud.
    """
    today = today or datetime.now()
    # nearest ancestor whose whole name is a year, e.g. <lib>6\Support Files\<file>
    year_folder = next((part for part in reversed(xlsx_path.parent.parts) if _YEAR_FOLDER_RE.match(part)), None)
    if year_folder is None or int(year_folder) == today.year:
        return None
    msg = (
        f"[WARN] Stats_Model_Forecast.xlsx publish path is in a {year_folder} folder but "
        f"today is {today.year}: {xlsx_path}. Update '{PUBLISH_CONFIG_KEY}' in "
        f"{PUBLISH_CONFIG_PATH} if the planning files moved to the new year's Support Files."
    )
    print(msg)
    return msg


def write_stats_model_workbook(
    df: pd.DataFrame,
    xlsx_path: Path,
    *,
    sheet_name: str = STATS_MODEL_SHEET,
    table_name: str = STATS_MODEL_TABLE,
    table_style: str = STATS_MODEL_TABLE_STYLE,
    backup_path: Path | None = DEFAULT_BACKUP_PATH,
) -> Path:
    """Rewrite Stats_Model_Forecast.xlsx in place from the upload-view frame.

    Layout contract (what the planning workbooks link to): one sheet ``sheet_name``,
    header in row 1, data from row 2, an Excel Table ``table_name`` over the whole
    range, and the first 32 columns in PLANNING_LINK_COLUMNS order.

    Order of operations: validate -> build + serialize to a unique tmp -> stage the
    rolling backup atomically -> atomic replace. A validation, serialization or
    backup-copy failure leaves both the published workbook and the previous backup
    untouched; a failure of the final replace (Excel lock) leaves the published
    workbook untouched but the backup already holds a fresh copy of it. Two
    concurrent publishes are not serialized (no shared lock), so only the last
    writer's "previous version" is guaranteed to be in the backup.
    """
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.table import Table, TableStyleInfo

    assert_planning_link_columns(df.columns)
    if not xlsx_path.parent.is_dir():
        raise FileNotFoundError(
            f"Publish folder does not exist: {xlsx_path.parent} -- is the S&OP Demand "
            "Planning SharePoint library synced on this machine? (Refusing to create it.)"
        )

    columns = [str(c) for c in df.columns]
    date_formats: dict[int, str] = {}
    for idx, col in enumerate(df.columns, start=1):
        if pd.api.types.is_datetime64_any_dtype(df[col]):
            date_formats[idx] = DATE_ONLY_FORMAT if _is_date_only(df[col]) else DATETIME_FORMAT

    wb = Workbook()
    ws = wb.active
    ws.title = sheet_name
    ws.append(columns)
    for c, name in enumerate(columns, start=1):
        if name.startswith("="):
            ws.cell(row=1, column=c).data_type = "s"
    for r, row in enumerate(df.itertuples(index=False, name=None), start=2):
        values = [_excel_value(v) for v in row]
        ws.append(values)
        # openpyxl treats a string starting with "=" as a formula; the view is data only.
        for c, v in enumerate(values, start=1):
            if isinstance(v, str) and v.startswith("="):
                ws.cell(row=r, column=c).data_type = "s"

    n_rows = len(df)
    for col_idx, fmt in date_formats.items():
        for r in range(2, n_rows + 2):
            ws.cell(row=r, column=col_idx).number_format = fmt

    ref = f"A1:{get_column_letter(len(columns))}{n_rows + 1}"
    table = Table(displayName=table_name, ref=ref)
    table.tableStyleInfo = TableStyleInfo(
        name=table_style,
        showFirstColumn=False,
        showLastColumn=False,
        showRowStripes=True,
        showColumnStripes=False,
    )
    ws.add_table(table)

    tmp_path = _staging_path(xlsx_path)  # OneDrive does not sync *.tmp
    try:
        wb.save(tmp_path)
        if backup_path is not None and xlsx_path.exists():
            _stage_backup(xlsx_path, backup_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    _replace_atomic(tmp_path, xlsx_path)
    return xlsx_path


def resolve_publish_xlsx_path(
    cli_value: str | None,
    *,
    disabled: bool = False,
    config_path: Path = PUBLISH_CONFIG_PATH,
) -> Path | None:
    """CLI value wins; else .local/forecast_publish.json; else None (skip)."""
    if disabled:
        return None
    if cli_value:
        return Path(cli_value).expanduser().resolve()
    if config_path.is_file():
        with open(config_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        value = cfg.get(PUBLISH_CONFIG_KEY) if isinstance(cfg, dict) else None
        if value:
            return Path(str(value)).expanduser().resolve()
    return None


# --------------------------------------------------------------------------- driver
def export_forecast_upload_csv(
    *,
    server: str,
    database: str,
    driver: str,
    output_path: Path,
    min_rows: int = 1,
    publish_xlsx_path: Path | None = None,
) -> int:
    df = fetch_upload_view(server=server, database=database, driver=driver)

    if len(df) < min_rows:
        raise RuntimeError(
            f"vw_forecast_upload_monthly returned {len(df)} row(s); expected at least "
            f"{min_rows}. Refusing to overwrite {output_path.name} with an empty export."
        )
    if publish_xlsx_path is not None:
        # Validate the planning-link contract before EITHER file is written.
        assert_planning_link_columns(df.columns)
        warn_if_publish_year_mismatch(publish_xlsx_path)

    write_upload_csv(df, output_path)
    print(f"Exported {len(df)} rows x {len(df.columns)} cols -> {output_path}")

    if publish_xlsx_path is None:
        print(
            "Stats_Model_Forecast.xlsx publish skipped: no --publish-xlsx and no "
            f"{PUBLISH_CONFIG_PATH} (key '{PUBLISH_CONFIG_KEY}')."
        )
    else:
        write_stats_model_workbook(df, publish_xlsx_path)
        print(
            f"Published {len(df)} rows x {len(df.columns)} cols -> {publish_xlsx_path} "
            f"(sheet {STATS_MODEL_SHEET!r}, table {STATS_MODEL_TABLE!r})"
        )
        record_published_runs(df, server=server, database=database, driver=driver,
                              publish_xlsx_path=publish_xlsx_path)
    return len(df)


def record_published_runs(df: pd.DataFrame, *, server: str, database: str, driver: str,
                          publish_xlsx_path: Path) -> None:
    """Mark every run whose rows the planning workbook now carries as published
    (fact_pipeline_stage_run 'published_export'). Next cycle's publish stabilizer
    anchors only on a published run, so a held-and-never-released run cannot
    become an anchor. Best effort: a failure here leaves next cycle publishing raw
    for those SKUs (safe), so it warns instead of failing the publish."""
    if "run_id" not in df.columns:
        print("[WARN] upload view has no run_id column; published runs not recorded.")
        return
    # the view also carries last month's 'prior' rows (Previous Month Forecast); only the
    # runs behind the 'current' rows were published by THIS export
    current = df
    if "forecast_version" in df.columns:
        current = df[df["forecast_version"].astype(str).str.strip().str.lower() == "current"]
    run_ids = sorted({str(r).strip() for r in current["run_id"].dropna() if str(r).strip()})
    try:
        from scripts.forecast.run_publish_stabilizer import record_published_export

        conn = connect_sql(server, database, driver)
        try:
            record_published_export(conn, run_ids, {"workbook": str(publish_xlsx_path)})
        finally:
            conn.close()
        print(f"Recorded published run(s): {', '.join(run_ids)}")
    except Exception as exc:  # noqa: BLE001 - publish already succeeded; do not undo it
        print(f"[WARN] could not record published runs {run_ids}: {exc}. Next cycle's publish "
              "stabilizer will treat them as untrusted anchors (publishes raw).")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Export dbo.vw_forecast_upload_monthly to the stable CSV and publish "
            "Stats_Model_Forecast.xlsx for the S&OP planning files."
        )
    )
    parser.add_argument("--server", default=SQL_DEFAULTS.server)
    parser.add_argument("--database", default=SQL_DEFAULTS.database)
    parser.add_argument("--driver", default=SQL_DEFAULTS.driver)
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    parser.add_argument(
        "--min-rows",
        type=int,
        default=1,
        help="Fail (and keep the existing files) if the view returns fewer rows than this.",
    )
    parser.add_argument(
        "--publish-xlsx",
        default=None,
        help=(
            "Path of the Stats_Model_Forecast.xlsx to rewrite. Defaults to the "
            f"'{PUBLISH_CONFIG_KEY}' value in .local/forecast_publish.json; when neither "
            "is set the workbook publish is skipped."
        ),
    )
    parser.add_argument(
        "--no-publish-xlsx",
        action="store_true",
        help="Write the CSV only; never touch Stats_Model_Forecast.xlsx.",
    )
    parser.add_argument(
        "--release-spike-hold",
        default=None,
        metavar="RUN_ID",
        help=(
            "Release the forecast_spike_screen hold for this run after reviewing its review page, "
            "then publish. Required while a hold is open."
        ),
    )
    parser.add_argument(
        "--hold-file",
        default=str(SPIKE_HOLD_FILE),
        help=argparse.SUPPRESS,
    )
    return parser.parse_args()


EXIT_PUBLISH_HELD = 4


def main() -> int:
    args = _parse_args()
    hold_file = Path(args.hold_file)
    try:
        held = spike_screen.check_publish_allowed(hold_file, args.release_spike_hold)
    except spike_screen.PublishHeldError as exc:
        print(str(exc))
        print("Nothing was published.")
        return EXIT_PUBLISH_HELD
    if held:
        # The export publishes whatever the upload view holds NOW. If another run was
        # loaded after the reviewed one, that is not what Cody reviewed: refuse.
        newer = runs_loaded_after(held["run_id"], server=args.server, database=args.database, driver=args.driver)
        if newer:
            print(
                f"PUBLISH HELD: run(s) {', '.join(newer)} were loaded after the reviewed run "
                f"{held['run_id']}, so the forecast to publish is not the one reviewed. Screen the "
                "newest run (python -m scripts.preflight.check_forecast_spikes --run-id <it>) and "
                "review it instead."
            )
            print("Nothing was published.")
            return EXIT_PUBLISH_HELD
        print(f"Releasing the reviewed spike-screen hold for {held['run_id']}; publishing.")
    elif args.release_spike_hold:
        print(f"No open spike-screen hold (asked to release {args.release_spike_hold}); publishing.")
    export_forecast_upload_csv(
        server=args.server,
        database=args.database,
        driver=args.driver,
        output_path=Path(args.output).resolve(),
        min_rows=args.min_rows,
        publish_xlsx_path=resolve_publish_xlsx_path(
            args.publish_xlsx, disabled=args.no_publish_xlsx
        ),
    )
    if held:
        # Only now: a publish that failed above leaves the hold open.
        released = spike_screen.mark_released(hold_file, held["run_id"])
        if released:
            print(
                f"Spike-screen hold for {released['run_id']} released by {released['released_by']} "
                f"at {released['released_at']}."
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
