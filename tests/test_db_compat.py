"""Unit tests for the backend-switchable DB compatibility layer (src/demand_forecast/sql/db.py).

These are pure-logic tests: no live database is required. They lock down the
mechanical SQL translation (?->%s, %->%%, dbo. strip, T-SQL datetime rewrites),
parameter normalization, and the backend-specific upsert SQL generation.
"""

from __future__ import annotations

import pytest

from src.demand_forecast.sql import db


# --------------------------------------------------------------------------- #
# translate_sql
# --------------------------------------------------------------------------- #
def test_qmark_to_pyformat_basic():
    assert db.translate_sql("SELECT * FROM t WHERE a=? AND b=?") == (
        "SELECT * FROM t WHERE a=%s AND b=%s"
    )


def test_qmark_inside_string_literal_is_preserved():
    # The literal ? inside the string must NOT become a placeholder.
    out = db.translate_sql("SELECT '?' AS q, col FROM t WHERE col=?")
    assert out == "SELECT '?' AS q, col FROM t WHERE col=%s"


def test_percent_is_escaped_for_like():
    out = db.translate_sql("SELECT * FROM t WHERE name LIKE '%abc%' AND id=?")
    # every literal % doubled, ? -> %s
    assert out == "SELECT * FROM t WHERE name LIKE '%%abc%%' AND id=%s"


def test_dbo_prefix_stripped():
    out = db.translate_sql("DELETE FROM dbo.fact_actuals_monthly WHERE month_start=?")
    assert out == "DELETE FROM fact_actuals_monthly WHERE month_start=%s"


def test_sysutcdatetime_rewrite():
    out = db.translate_sql("UPDATE dbo.t SET load_dtm=SYSUTCDATETIME() WHERE id=?")
    assert "SYSUTCDATETIME" not in out
    assert "(now() at time zone 'utc')" in out
    assert out.endswith("WHERE id=%s")


def test_getdate_rewrite():
    assert "now()" in db.translate_sql("SELECT GETDATE()")


def test_suser_sname_and_system_user_rewrite():
    out = db.translate_sql("INSERT INTO dbo.etl_load_audit (initiated_by) VALUES (SUSER_SNAME())")
    assert "SUSER_SNAME" not in out
    assert "current_user" in out
    assert db.translate_sql("SELECT SYSTEM_USER") == "SELECT current_user"


def test_escaped_quote_inside_literal():
    # Doubled '' is an escaped quote; the trailing ? is still a placeholder.
    out = db.translate_sql("SELECT 'O''Brien?' AS n FROM t WHERE id=?")
    assert out == "SELECT 'O''Brien?' AS n FROM t WHERE id=%s"


# --------------------------------------------------------------------------- #
# _normalize_params
# --------------------------------------------------------------------------- #
def test_normalize_params_variadic():
    assert db._normalize_params((1, 2, 3)) == (1, 2, 3)


def test_normalize_params_single_sequence():
    assert db._normalize_params(([1, 2, 3],)) == [1, 2, 3]
    assert db._normalize_params(((1, 2),)) == (1, 2)


def test_normalize_params_single_scalar():
    assert db._normalize_params(("x",)) == ("x",)
    import datetime as _dt

    d = _dt.date(2026, 1, 1)
    assert db._normalize_params((d,)) == (d,)


def test_normalize_params_empty():
    assert db._normalize_params(()) is None


# --------------------------------------------------------------------------- #
# Fake cursor to capture upsert / cursor-wrapper behavior
# --------------------------------------------------------------------------- #
class _FakeRaw:
    def __init__(self, rowcount=0):
        self.executed = []  # (sql, params)
        self.fast_executemany = False
        self.rowcount = rowcount

    def execute(self, sql, *params):
        self.executed.append((sql, params))

    def cursor(self):
        return self


def test_cursor_wrapper_translates_on_postgres():
    raw = _FakeRaw()
    cur = db._CursorWrapper(raw, "postgres")
    cur.execute("SELECT * FROM dbo.t WHERE a=?", 5)
    sql, params = raw.executed[-1]
    assert sql == "SELECT * FROM t WHERE a=%s"
    assert params == ([5],) or params == ((5,),)  # passed as single normalized seq


def test_cursor_wrapper_passthrough_on_sqlserver():
    raw = _FakeRaw()
    cur = db._CursorWrapper(raw, "sqlserver")
    cur.execute("SELECT * FROM dbo.t WHERE a=?", 5)
    sql, params = raw.executed[-1]
    assert sql == "SELECT * FROM dbo.t WHERE a=?"
    assert params == (5,)


def test_fast_executemany_absorbed_on_postgres():
    raw = _FakeRaw()
    cur = db._CursorWrapper(raw, "postgres")
    cur.fast_executemany = True  # must not raise / must not touch raw
    assert raw.fast_executemany is False


def test_fast_executemany_applied_on_sqlserver():
    raw = _FakeRaw()
    cur = db._CursorWrapper(raw, "sqlserver")
    cur.fast_executemany = True
    assert raw.fast_executemany is True


# --------------------------------------------------------------------------- #
# upsert SQL generation
# --------------------------------------------------------------------------- #
def test_upsert_sqlserver_emits_update_then_insert():
    raw = _FakeRaw()
    cur = db._CursorWrapper(raw, "sqlserver")
    db.upsert(
        cur,
        "fact_actuals_monthly",
        key_cols=["product_code", "bu_code", "month_start"],
        value_cols=["actuals", "bookings"],
        rows=[("224", "D100", "2026-01-01", 10.0, 5.0)],
    )
    sql, params = raw.executed[-1]
    assert "UPDATE dbo.fact_actuals_monthly SET actuals=?, bookings=?" in sql
    assert "WHERE product_code=? AND bu_code=? AND month_start=?" in sql
    assert "IF @@ROWCOUNT=0 INSERT INTO dbo.fact_actuals_monthly" in sql
    # params order: values, keys (WHERE), keys (INSERT), values (INSERT)
    assert params == (10.0, 5.0, "224", "D100", "2026-01-01", "224", "D100", "2026-01-01", 10.0, 5.0)


def test_upsert_postgres_update_then_insert_when_absent():
    # rowcount=0 -> UPDATE matches nothing -> INSERT fires (no ON CONFLICT, no constraint needed)
    raw = _FakeRaw(rowcount=0)
    cur = db._CursorWrapper(raw, "postgres")
    db.upsert(
        cur,
        "fact_actuals_monthly",
        key_cols=["product_code", "bu_code", "month_start"],
        value_cols=["actuals", "bookings"],
        rows=[("224", "D100", "2026-01-01", 10.0, 5.0)],
    )
    assert len(raw.executed) == 2
    upd_sql, upd_params = raw.executed[0]
    ins_sql, ins_params = raw.executed[1]
    assert upd_sql == (
        "UPDATE fact_actuals_monthly SET actuals = %s, bookings = %s "
        "WHERE product_code = %s AND bu_code = %s AND month_start = %s"
    )
    # UPDATE params = values then keys
    assert upd_params == ([10.0, 5.0, "224", "D100", "2026-01-01"],)
    assert ins_sql == (
        "INSERT INTO fact_actuals_monthly (product_code, bu_code, month_start, actuals, bookings) "
        "VALUES (%s, %s, %s, %s, %s)"
    )
    assert ins_params == (["224", "D100", "2026-01-01", 10.0, 5.0],)


def test_upsert_postgres_update_only_when_present():
    # rowcount=1 -> UPDATE matched -> no INSERT
    raw = _FakeRaw(rowcount=1)
    cur = db._CursorWrapper(raw, "postgres")
    db.upsert(
        cur,
        "fact_actuals_monthly",
        key_cols=["product_code", "bu_code", "month_start"],
        value_cols=["actuals", "bookings"],
        rows=[("224", "D100", "2026-01-01", 10.0, 5.0)],
    )
    assert len(raw.executed) == 1  # update only
    assert raw.executed[0][0].startswith("UPDATE fact_actuals_monthly SET")


def test_upsert_empty_rows_noop():
    raw = _FakeRaw()
    cur = db._CursorWrapper(raw, "sqlserver")
    db.upsert(cur, "t", ["k"], ["v"], rows=[])
    assert raw.executed == []


def test_upsert_rejects_bad_identifier():
    raw = _FakeRaw()
    cur = db._CursorWrapper(raw, "sqlserver")
    with pytest.raises(ValueError):
        db.upsert(cur, "t; DROP TABLE x", ["k"], ["v"], rows=[("a", "b")])


# --------------------------------------------------------------------------- #
# ensure_table
# --------------------------------------------------------------------------- #
def test_ensure_table_noop_on_postgres():
    raw = _FakeRaw()
    cur = db._CursorWrapper(raw, "postgres")
    db.ensure_table(cur, "CREATE TABLE dbo.t (id INT)")
    assert raw.executed == []


def test_ensure_table_runs_on_sqlserver():
    raw = _FakeRaw()
    cur = db._CursorWrapper(raw, "sqlserver")
    db.ensure_table(cur, "CREATE TABLE dbo.t (id INT)")
    assert raw.executed[-1][0] == "CREATE TABLE dbo.t (id INT)"


# --------------------------------------------------------------------------- #
# config resolution
# --------------------------------------------------------------------------- #
def test_load_db_config_backend_env_override(monkeypatch, tmp_path):
    cfg_file = tmp_path / "sql_connection.json"
    cfg_file.write_text('{"server": "(localdb)\\\\X", "backend": "sqlserver"}', encoding="utf-8")
    monkeypatch.setenv("DEMAND_FORECAST_DB_BACKEND", "postgres")
    monkeypatch.setenv("PGPASSWORD", "secret")
    cfg = db.load_db_config(cfg_file)
    assert cfg["backend"] == "postgres"
    assert cfg["postgres"]["password"] == "secret"


def test_load_db_config_invalid_backend(monkeypatch, tmp_path):
    cfg_file = tmp_path / "sql_connection.json"
    cfg_file.write_text('{"backend": "oracle"}', encoding="utf-8")
    monkeypatch.delenv("DEMAND_FORECAST_DB_BACKEND", raising=False)
    monkeypatch.delenv("DB_BACKEND", raising=False)
    with pytest.raises(ValueError):
        db.load_db_config(cfg_file)


def test_postgres_password_is_env_only(monkeypatch, tmp_path):
    # A password placed in the JSON must be ignored (env-only policy).
    cfg_file = tmp_path / "sql_connection.json"
    cfg_file.write_text(
        '{"backend": "postgres", "postgres": {"host": "h", "password": "FROMFILE"}}',
        encoding="utf-8",
    )
    monkeypatch.delenv("PGPASSWORD", raising=False)
    cfg = db.load_db_config(cfg_file)
    assert cfg["postgres"]["password"] == ""
