import json
import subprocess
import sys
import uuid
from pathlib import Path

import pyodbc
import pytest

from src.demand_forecast.sql import connect_sql, record_stage_run


REPO_ROOT = Path(__file__).resolve().parents[1]
SQL_CFG_PATH = REPO_ROOT / ".local" / "sql_connection.json"


def _sql_cfg():
    if not SQL_CFG_PATH.exists():
        pytest.skip("No .local/sql_connection.json found for SQL integration tests.")
    return json.loads(SQL_CFG_PATH.read_text(encoding="utf-8"))


def _conn():
    cfg = _sql_cfg()
    return connect_sql(cfg["server"], cfg["database"], cfg["driver"])


def _latest_stats_file() -> Path:
    files = sorted((REPO_ROOT / "data" / "processed").glob("stats_model_forecasts_*.xlsx"))
    if not files:
        pytest.skip("No stats_model_forecasts_*.xlsx found for SQL loader test.")
    return files[-1]


def _delete_run(cur, run_id: str):
    cur.execute("DELETE FROM dbo.fact_forecast_monthly WHERE run_id = ?", run_id)
    cur.execute("DELETE FROM dbo.fact_pipeline_stage_run WHERE run_id = ?", run_id)
    cur.execute("DELETE FROM dbo.dim_forecast_run WHERE run_id = ?", run_id)


def test_stage_run_upsert_idempotent():
    run_id = f"TEST_STAGE_{uuid.uuid4().hex[:10].upper()}"
    conn = _conn()
    try:
        record_stage_run(conn, run_id, "run_forecasts", "RUNNING", subset_key_count=2)
        record_stage_run(conn, run_id, "run_forecasts", "SUCCESS", subset_key_count=2)

        cur = conn.cursor()
        cur.execute(
            """
            SELECT COUNT(*), MAX(stage_status), MAX(CAST(is_subset_run AS INT)), MAX(subset_key_count)
            FROM dbo.fact_pipeline_stage_run
            WHERE run_id = ? AND stage_name = 'run_forecasts'
            """,
            run_id,
        )
        count, status, is_subset, subset_count = cur.fetchone()
        assert int(count) == 1
        assert status == "SUCCESS"
        assert int(is_subset) == 1
        assert int(subset_count) == 2
    finally:
        cur = conn.cursor()
        _delete_run(cur, run_id)
        conn.commit()
        conn.close()


def test_forecast_loader_idempotent_same_run_id():
    run_id = f"TEST_IDEMP_{uuid.uuid4().hex[:10].upper()}"
    stats_file = _latest_stats_file()
    cmd = [
        sys.executable,
        "-m",
        "scripts.sql.load_forecast_only_to_sql",
        "--run-id",
        run_id,
        "--forecast-file",
        str(stats_file),
    ]
    subprocess.run(cmd, cwd=REPO_ROOT, check=True)

    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM dbo.fact_forecast_monthly WHERE run_id = ?", run_id)
        first_count = int(cur.fetchone()[0])
        assert first_count > 0
    finally:
        conn.close()

    subprocess.run(cmd, cwd=REPO_ROOT, check=True)

    conn2 = _conn()
    try:
        cur2 = conn2.cursor()
        cur2.execute("SELECT COUNT(*) FROM dbo.fact_forecast_monthly WHERE run_id = ?", run_id)
        second_count = int(cur2.fetchone()[0])
        assert second_count == first_count
    finally:
        cur2 = conn2.cursor()
        _delete_run(cur2, run_id)
        conn2.commit()
        conn2.close()


def test_new_run_id_does_not_modify_prior_run():
    stats_file = _latest_stats_file()
    run_id_a = f"TEST_A_{uuid.uuid4().hex[:8].upper()}"
    run_id_b = f"TEST_B_{uuid.uuid4().hex[:8].upper()}"

    cmd_a = [
        sys.executable,
        "-m",
        "scripts.sql.load_forecast_only_to_sql",
        "--run-id",
        run_id_a,
        "--forecast-file",
        str(stats_file),
    ]
    cmd_b = [
        sys.executable,
        "-m",
        "scripts.sql.load_forecast_only_to_sql",
        "--run-id",
        run_id_b,
        "--forecast-file",
        str(stats_file),
    ]
    subprocess.run(cmd_a, cwd=REPO_ROOT, check=True)

    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM dbo.fact_forecast_monthly WHERE run_id = ?", run_id_a)
        count_a_before = int(cur.fetchone()[0])
        assert count_a_before > 0
    finally:
        conn.close()

    subprocess.run(cmd_b, cwd=REPO_ROOT, check=True)

    conn2 = _conn()
    try:
        cur2 = conn2.cursor()
        cur2.execute("SELECT COUNT(*) FROM dbo.fact_forecast_monthly WHERE run_id = ?", run_id_a)
        count_a_after = int(cur2.fetchone()[0])
        assert count_a_after == count_a_before
    finally:
        cur2 = conn2.cursor()
        _delete_run(cur2, run_id_a)
        _delete_run(cur2, run_id_b)
        conn2.commit()
        conn2.close()


def test_forecast_loader_rollback_preserves_existing_rows(monkeypatch):
    run_id = f"TEST_ROLLBACK_{uuid.uuid4().hex[:8].upper()}"
    stats_file = _latest_stats_file()

    import scripts.sql.load_forecast_only_to_sql as mod

    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO dbo.fact_forecast_monthly
            (product_code,bu_code,forecast_month,model_type,forecast_value,run_id,source_file,source_row_number)
            VALUES ('ROLLBACK_PROD','D100','2026-01-01','SARIMA',1.0,?, 'rollback_seed.xlsx', 1)
            """,
            run_id,
        )
        conn.commit()
    finally:
        conn.close()

    def _boom(*args, **kwargs):
        raise RuntimeError("forced insert failure")

    monkeypatch.setattr(mod, "many", _boom)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "load_forecast_only_to_sql.py",
            "--run-id",
            run_id,
            "--forecast-file",
            str(stats_file),
        ],
    )
    with pytest.raises(RuntimeError):
        mod.main()

    conn2 = _conn()
    try:
        cur2 = conn2.cursor()
        cur2.execute(
            """
            SELECT COUNT(*)
            FROM dbo.fact_forecast_monthly
            WHERE run_id = ? AND product_code = 'ROLLBACK_PROD' AND bu_code = 'D100'
            """,
            run_id,
        )
        remaining = int(cur2.fetchone()[0])
        assert remaining == 1
    finally:
        cur2 = conn2.cursor()
        _delete_run(cur2, run_id)
        conn2.commit()
        conn2.close()
