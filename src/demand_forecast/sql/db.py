"""Backend-switchable database access layer (SQL Server <-> PostgreSQL).

This module is the single connection entry point for the forecast workflow. A
``backend`` config flag selects either:

* ``sqlserver`` -- legacy ``pyodbc`` + Windows-auth path (unchanged behavior), or
* ``postgres``  -- ``psycopg2`` against the Azure ``sbfb_data`` mirror.

The design goal is *low churn*: existing call sites keep writing ``?``-style SQL
and ``cur.execute(sql, a, b, c)`` calls. When the backend is Postgres, a thin
cursor wrapper rewrites the mechanical differences at execute() time:

* ``?``         -> ``%s`` placeholders (skipping ``?`` inside string literals)
* literal ``%`` -> ``%%`` (psycopg2 does %-formatting on the whole statement)
* ``dbo.``      -> stripped (the connection's ``search_path`` points at the schema)
* ``SYSUTCDATETIME()`` / ``GETUTCDATE()`` -> ``(now() at time zone 'utc')``
* ``GETDATE()`` -> ``now()``
* variadic params (``execute(sql, a, b, c)``) -> a single sequence
* ``executemany`` -> ``psycopg2.extras.execute_batch`` (batched)
* the pyodbc-only ``cur.fast_executemany`` attribute -> absorbed as a no-op

Structural T-SQL that cannot be auto-translated (upserts, ``MERGE``, DDL) is
expressed through the :func:`upsert` and :func:`ensure_table` helpers, which emit
backend-appropriate SQL.

Credentials policy: the Postgres password is read from the ``PGPASSWORD``
environment variable (never the OneDrive-synced JSON). All other connection
params may live in ``.local/sql_connection.json`` or be overridden by env vars.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

VALID_BACKENDS = ("sqlserver", "postgres")

_DEFAULT_SQLSERVER = {
    "server": "",
    "database": "Forecast_Database",
    "driver": "ODBC Driver 17 for SQL Server",
}
_DEFAULT_POSTGRES = {
    "host": "",
    "port": "5432",
    "dbname": "ODS",
    "user": "cguyer",
    "schema": "sbfb_data",
    "sslmode": "require",
}

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


# --------------------------------------------------------------------------- #
# Config resolution
# --------------------------------------------------------------------------- #
def _find_local_config(explicit: Optional[Path]) -> Optional[Path]:
    """Locate ``.local/sql_connection.json``.

    Order: explicit path -> ``DEMAND_FORECAST_SQL_LOCAL`` env -> walk upward from
    this module's directory and from the current working directory.
    """
    if explicit is not None:
        return explicit if explicit.exists() else None

    env_path = os.getenv("DEMAND_FORECAST_SQL_LOCAL")
    if env_path:
        p = Path(env_path)
        if p.exists():
            return p

    seeds = [Path(__file__).resolve(), Path.cwd().resolve() / "_"]
    for seed in seeds:
        for parent in seed.parents:
            candidate = parent / ".local" / "sql_connection.json"
            if candidate.exists():
                return candidate
    return None


def load_db_config(local_path: Optional[Path] = None) -> Dict[str, Any]:
    """Resolve the full DB config (backend + both connection blocks).

    Env vars win over the JSON file. The Postgres password is env-only
    (``PGPASSWORD``); if absent it is left blank so connect() can raise a clear
    error rather than silently using a stale value.
    """
    raw: Dict[str, Any] = {}
    cfg_path = _find_local_config(local_path)
    if cfg_path is not None:
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            raw = {}

    # backend
    backend = (
        os.getenv("DEMAND_FORECAST_DB_BACKEND")
        or os.getenv("DB_BACKEND")
        or str(raw.get("backend") or "sqlserver")
    ).strip().lower()
    if backend not in VALID_BACKENDS:
        raise ValueError(f"Invalid db backend {backend!r}; expected one of {VALID_BACKENDS}.")

    # sqlserver block
    ss = dict(_DEFAULT_SQLSERVER)
    for k in ss:
        if raw.get(k):
            ss[k] = str(raw[k]).strip()
    ss["server"] = (os.getenv("DEMAND_FORECAST_SQL_SERVER") or ss["server"]).strip()
    ss["database"] = (os.getenv("DEMAND_FORECAST_SQL_DATABASE") or ss["database"]).strip()
    ss["driver"] = (os.getenv("DEMAND_FORECAST_SQL_DRIVER") or ss["driver"]).strip()

    # postgres block (json nested under "postgres")
    pg_raw = raw.get("postgres") if isinstance(raw.get("postgres"), dict) else {}
    pg = dict(_DEFAULT_POSTGRES)
    for k in pg:
        if pg_raw.get(k):
            pg[k] = str(pg_raw[k]).strip()
    # env overrides (standard PG* names)
    pg["host"] = (os.getenv("PGHOST") or pg["host"]).strip()
    pg["port"] = str(os.getenv("PGPORT") or pg["port"]).strip()
    pg["dbname"] = (os.getenv("PGDATABASE") or pg["dbname"]).strip()
    pg["user"] = (os.getenv("PGUSER") or pg["user"]).strip()
    pg["sslmode"] = (os.getenv("PGSSLMODE") or pg["sslmode"]).strip()
    pg["schema"] = (
        os.getenv("TARGET_SCHEMA") or os.getenv("PGSCHEMA") or pg["schema"]
    ).strip()
    # password: env only
    pg["password"] = os.getenv("PGPASSWORD", "")

    return {"backend": backend, "sqlserver": ss, "postgres": pg, "config_path": str(cfg_path or "")}


def get_backend(local_path: Optional[Path] = None) -> str:
    return load_db_config(local_path)["backend"]


# --------------------------------------------------------------------------- #
# SQL translation (Postgres only)
# --------------------------------------------------------------------------- #
def _qmark_to_pyformat(sql: str) -> str:
    """Convert ``?`` placeholders to ``%s``, skipping ``?`` inside '...' string literals."""
    out: List[str] = []
    in_str = False
    i = 0
    n = len(sql)
    while i < n:
        c = sql[i]
        if c == "'":
            out.append(c)
            # doubled '' is an escaped quote inside a string literal
            if in_str and i + 1 < n and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_str = not in_str
            i += 1
            continue
        if c == "?" and not in_str:
            out.append("%s")
            i += 1
            continue
        out.append(c)
        i += 1
    return "".join(out)


def translate_sql(sql: str) -> str:
    """Rewrite T-SQL constructs to Postgres-compatible SQL for psycopg2."""
    s = sql
    s = re.sub(r"SYSUTCDATETIME\s*\(\s*\)", "(now() at time zone 'utc')", s, flags=re.IGNORECASE)
    s = re.sub(r"GETUTCDATE\s*\(\s*\)", "(now() at time zone 'utc')", s, flags=re.IGNORECASE)
    s = re.sub(r"GETDATE\s*\(\s*\)", "now()", s, flags=re.IGNORECASE)
    s = re.sub(r"SUSER_SNAME\s*\(\s*\)", "current_user", s, flags=re.IGNORECASE)
    s = re.sub(r"\bSYSTEM_USER\b", "current_user", s, flags=re.IGNORECASE)
    s = re.sub(r"\bdbo\.", "", s, flags=re.IGNORECASE)
    # escape literal % for psycopg2, then convert ? placeholders to %s
    s = s.replace("%", "%%")
    s = _qmark_to_pyformat(s)
    return s


def _normalize_params(params: Tuple[Any, ...]) -> Optional[Sequence[Any]]:
    """Normalize pyodbc-style call signatures into a single param sequence.

    Accepts ``execute(sql)``, ``execute(sql, seq)``, and the variadic
    ``execute(sql, a, b, c)`` form. A lone scalar becomes a 1-tuple.
    """
    if len(params) == 0:
        return None
    if len(params) == 1:
        only = params[0]
        if isinstance(only, (list, tuple)):
            return only
        return (only,)
    return params


# --------------------------------------------------------------------------- #
# Connection / cursor wrappers
# --------------------------------------------------------------------------- #
class _CursorWrapper:
    """Wraps a DB-API cursor, applying Postgres translation when needed."""

    def __init__(self, raw, backend: str):
        self._raw = raw
        self.backend = backend

    # -- execution -------------------------------------------------------- #
    def execute(self, sql: str, *params):
        if self.backend == "postgres":
            args = _normalize_params(params)
            return self._raw.execute(translate_sql(sql), args)
        return self._raw.execute(sql, *params)

    def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]):
        if self.backend == "postgres":
            from psycopg2.extras import execute_batch

            rows = list(seq_of_params)
            return execute_batch(self._raw, translate_sql(sql), rows, page_size=1000)
        return self._raw.executemany(sql, seq_of_params)

    # -- fast_executemany: pyodbc-only; absorb on postgres ---------------- #
    @property
    def fast_executemany(self) -> bool:
        return getattr(self._raw, "fast_executemany", False)

    @fast_executemany.setter
    def fast_executemany(self, value: bool) -> None:
        if self.backend != "postgres":
            self._raw.fast_executemany = value
        # else: no-op (psycopg2 batches via execute_batch)

    # -- passthrough for fetch*, rowcount, description, close, etc. ------- #
    def __getattr__(self, name):
        return getattr(self._raw, name)

    def __iter__(self):
        return iter(self._raw)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self._raw.close()
        return False


class _ConnectionWrapper:
    """Wraps a DB-API connection so .cursor() yields a translating cursor."""

    def __init__(self, raw, backend: str):
        self._raw = raw
        self.backend = backend

    def cursor(self, *args, **kwargs):
        return _CursorWrapper(self._raw.cursor(*args, **kwargs), self.backend)

    def commit(self):
        return self._raw.commit()

    def rollback(self):
        return self._raw.rollback()

    def close(self):
        return self._raw.close()

    def __getattr__(self, name):
        return getattr(self._raw, name)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        # Mirror DB-API context semantics: commit on success, rollback on error.
        # Do NOT close (matches pyodbc/psycopg2 with-block behavior).
        if exc_type is None:
            try:
                self._raw.commit()
            except Exception:
                pass
        else:
            try:
                self._raw.rollback()
            except Exception:
                pass
        return False


# --------------------------------------------------------------------------- #
# connect()
# --------------------------------------------------------------------------- #
def _connect_sqlserver(server: str, database: str, driver: str, autocommit: bool):
    import pyodbc

    if not server:
        raise ValueError("SQL server is required (set .local/sql_connection.json or --server).")
    conn_str = (
        f"Driver={{{driver}}};"
        f"Server={server};"
        f"Database={database};"
        "Trusted_Connection=yes;TrustServerCertificate=yes;"
    )
    return pyodbc.connect(conn_str, autocommit=autocommit)


def _connect_postgres(pg: Dict[str, str], autocommit: bool):
    import psycopg2

    if not pg.get("host"):
        raise ValueError("Postgres host is required (set PGHOST or .local postgres.host).")
    if not pg.get("password"):
        raise ValueError("Postgres password missing: set the PGPASSWORD environment variable.")
    schema = pg.get("schema") or "sbfb_data"
    if not _IDENT_RE.match(schema):
        raise ValueError(f"Unsafe Postgres schema identifier: {schema!r}")

    conn = psycopg2.connect(
        host=pg["host"],
        port=int(pg["port"]),
        dbname=pg["dbname"],
        user=pg["user"],
        password=pg["password"],
        sslmode=pg.get("sslmode", "require"),
        # TCP keepalives keep long-lived SSL connections from stalling on idle drops.
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=5,
        connect_timeout=30,
    )
    conn.autocommit = autocommit
    cur = conn.cursor()
    cur.execute(f"SET search_path TO {schema}")
    cur.close()
    if not autocommit:
        conn.commit()
    return conn


def connect(
    server: Optional[str] = None,
    database: Optional[str] = None,
    driver: Optional[str] = None,
    *,
    local_path: Optional[Path] = None,
    autocommit: bool = False,
    backend: Optional[str] = None,
) -> _ConnectionWrapper:
    """Open a backend-appropriate connection, wrapped for transparent translation.

    The positional ``server``/``database``/``driver`` args are honored only for
    the ``sqlserver`` backend (legacy call sites). For ``postgres`` they are
    ignored in favor of the resolved Postgres config.
    """
    cfg = load_db_config(local_path)
    chosen = (backend or cfg["backend"]).strip().lower()
    if chosen not in VALID_BACKENDS:
        raise ValueError(f"Invalid db backend {chosen!r}.")

    if chosen == "postgres":
        raw = _connect_postgres(cfg["postgres"], autocommit=autocommit)
    else:
        ss = cfg["sqlserver"]
        raw = _connect_sqlserver(
            server or ss["server"],
            database or ss["database"],
            driver or ss["driver"],
            autocommit=autocommit,
        )
    return _ConnectionWrapper(raw, chosen)


# --------------------------------------------------------------------------- #
# Structural helpers: upsert / ensure_table
# --------------------------------------------------------------------------- #
def _check_idents(names: Sequence[str]) -> None:
    for nm in names:
        if not _IDENT_RE.match(nm):
            raise ValueError(f"Unsafe SQL identifier: {nm!r}")


def upsert(
    cur: _CursorWrapper,
    table: str,
    key_cols: Sequence[str],
    value_cols: Sequence[str],
    rows: Iterable[Sequence[Any]],
) -> None:
    """Backend-agnostic upsert keyed on ``key_cols`` via update-then-insert.

    ``rows`` are sequences ordered as ``(*key_cols, *value_cols)``. Both backends
    use a per-row ``UPDATE ... WHERE keys``; if no row matched, ``INSERT``. This
    deliberately does NOT use Postgres ``ON CONFLICT`` because many loaders dedupe
    on business keys that have no unique constraint (mirroring how the SQL Server
    loaders behave), so a constraint-free upsert is the faithful, universal form.
    """
    _check_idents([table, *key_cols, *value_cols])
    all_cols = list(key_cols) + list(value_cols)
    row_list = [tuple(r) for r in rows]
    if not row_list:
        return

    backend = getattr(cur, "backend", "sqlserver")
    n_keys = len(key_cols)

    if backend == "postgres":
        # Build native PG SQL directly (search_path is set; no dbo. prefix).
        set_clause = ", ".join(f"{c} = %s" for c in value_cols)
        where_clause = " AND ".join(f"{c} = %s" for c in key_cols)
        upd = f"UPDATE {table} SET {set_clause} WHERE {where_clause}"
        cols = ", ".join(all_cols)
        marks = ", ".join("%s" for _ in all_cols)
        ins = f"INSERT INTO {table} ({cols}) VALUES ({marks})"
        raw = cur._raw
        for r in row_list:
            keys = r[:n_keys]
            vals = r[n_keys:]
            raw.execute(upd, list(vals) + list(keys))
            if raw.rowcount == 0:
                raw.execute(ins, list(r))
        return

    # sqlserver: per-row update-then-insert in one batch (schema-qualified)
    qualified = f"dbo.{table}"
    set_clause = ", ".join(f"{c}=?" for c in value_cols)
    where_clause = " AND ".join(f"{c}=?" for c in key_cols)
    insert_cols = ", ".join(all_cols)
    insert_marks = ", ".join("?" for _ in all_cols)
    sql = (
        f"UPDATE {qualified} SET {set_clause} WHERE {where_clause};\n"
        f"IF @@ROWCOUNT=0 INSERT INTO {qualified} ({insert_cols}) VALUES ({insert_marks});"
    )
    for r in row_list:
        keys = r[:n_keys]
        vals = r[n_keys:]
        # UPDATE: SET (values) then WHERE (keys); INSERT: (keys + values)
        params = list(vals) + list(keys) + list(keys) + list(vals)
        cur.execute(sql, *params)


def ensure_table(cur: _CursorWrapper, sqlserver_ddl: str) -> None:
    """Run create-if-missing DDL on SQL Server; no-op on Postgres.

    The Postgres ``sbfb_data`` schema is provisioned by the migrator, so loaders
    can assume tables already exist there.
    """
    backend = getattr(cur, "backend", "sqlserver")
    if backend == "postgres":
        return
    cur.execute(sqlserver_ddl)
