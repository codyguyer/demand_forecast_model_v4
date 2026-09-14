from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from scripts.sql.load_budget_only_to_sql import connect  # noqa: E402
from src.demand_forecast.config import load_sql_defaults  # noqa: E402

SQL_DEFAULTS = load_sql_defaults()

_GO_RE = re.compile(r"^\s*GO\s*$", re.IGNORECASE | re.MULTILINE)


def _split_batches(sql_text: str) -> list[str]:
    parts = _GO_RE.split(sql_text)
    return [p.strip() for p in parts if p.strip()]


def _run_via_sqlcmd(sqlcmd_path: str, server: str, database: str, sql_file: Path) -> int:
    cmd = [
        sqlcmd_path,
        "-S", server,
        "-d", database,
        "-E",
        "-b",
        "-i", str(sql_file),
    ]
    completed = subprocess.run(cmd)
    return 0 if completed.returncode == 0 else 1


def _run_via_pyodbc(sql_file: Path, server: str, database: str, driver: str) -> int:
    sql_text = sql_file.read_text(encoding="utf-8")
    batches = _split_batches(sql_text)

    conn = connect(server, database, driver)
    try:
        cursor = conn.cursor()
        for batch in batches:
            cursor.execute(batch)
        # Postgres connections are transactional by default: without an explicit
        # commit, successful DDL rolls back on close while this command still
        # returns 0.
        conn.commit()
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return 0


def run_migration(
    migration_file,
    server: str,
    database: str,
    driver: str,
    engine: str = "auto",
) -> int:
    path = Path(migration_file)
    if not path.exists():
        return 2

    sqlcmd_path = shutil.which("sqlcmd")
    if engine == "sqlcmd" and sqlcmd_path is None:
        return 3

    if engine == "sqlcmd" or (engine == "auto" and sqlcmd_path is not None):
        return _run_via_sqlcmd(sqlcmd_path, server, database, path)

    # pyodbc path: engine == "pyodbc" or (engine == "auto" and sqlcmd missing)
    return _run_via_pyodbc(path, server, database, driver)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Execute a .sql migration file against SQL Server (sqlcmd or pyodbc fallback).",
    )
    parser.add_argument("migration_file", help="Path to the .sql migration file.")
    parser.add_argument("--server", default=SQL_DEFAULTS.server)
    parser.add_argument("--database", default=SQL_DEFAULTS.database)
    parser.add_argument("--driver", default=SQL_DEFAULTS.driver)
    parser.add_argument(
        "--engine",
        choices=("auto", "sqlcmd", "pyodbc"),
        default="auto",
    )
    return parser.parse_args(argv)


def main() -> int:
    args = parse_args(sys.argv[1:])
    try:
        return run_migration(
            migration_file=args.migration_file,
            server=args.server,
            database=args.database,
            driver=args.driver,
            engine=args.engine,
        )
    except Exception as exc:
        print(f"[run_sql_migration] ERROR: {exc!r}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
