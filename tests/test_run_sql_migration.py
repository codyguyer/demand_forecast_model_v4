from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import scripts.sql.run_sql_migration as runner


class _FakeCursor:
    def __init__(self) -> None:
        self.executed: list[str] = []
        self.messages: list[tuple[str, str]] = []
        self._raise_on_call: int | None = None
        self._call_count = 0

    def execute(self, sql: str, *params) -> None:
        self._call_count += 1
        if self._raise_on_call is not None and self._call_count == self._raise_on_call:
            raise RuntimeError("simulated batch failure")
        self.executed.append(sql)

    def close(self) -> None:
        return None


class _FakeConnection:
    def __init__(self) -> None:
        self.cursor_obj = _FakeCursor()
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def cursor(self) -> _FakeCursor:
        return self.cursor_obj

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closed = True


class TestRunSqlMigration(unittest.TestCase):
    def test_run_migration_with_missing_path_exits_with_code_2(self) -> None:
        missing_path = Path(tempfile.gettempdir()) / "definitely_not_here_xyz.sql"
        if missing_path.exists():
            missing_path.unlink()

        rc = runner.run_migration(
            migration_file=missing_path,
            server="srv",
            database="db",
            driver="ODBC Driver 17 for SQL Server",
            engine="auto",
        )

        self.assertEqual(rc, 2)

    def test_run_migration_with_sqlcmd_engine_explicit_but_missing_exits_with_code_3(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sql_path = Path(td) / "m.sql"
            sql_path.write_text("SELECT 1;\n", encoding="utf-8")

            with patch.object(runner.shutil, "which", return_value=None):
                rc = runner.run_migration(
                    migration_file=sql_path,
                    server="srv",
                    database="db",
                    driver="ODBC Driver 17 for SQL Server",
                    engine="sqlcmd",
                )

        self.assertEqual(rc, 3)

    def test_run_migration_with_auto_engine_and_sqlcmd_present_invokes_sqlcmd_with_expected_args(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sql_path = Path(td) / "m.sql"
            sql_path.write_text("PRINT 'hi';\n", encoding="utf-8")

            class _CompletedFake:
                def __init__(self) -> None:
                    self.returncode = 0

            with patch.object(runner.shutil, "which", return_value=r"C:\sqlcmd.exe"), \
                 patch.object(runner.subprocess, "run", return_value=_CompletedFake()) as mock_run:
                rc = runner.run_migration(
                    migration_file=sql_path,
                    server="srv-1",
                    database="db-1",
                    driver="ODBC Driver 17 for SQL Server",
                    engine="auto",
                )

        self.assertEqual(rc, 0)
        self.assertEqual(mock_run.call_count, 1)
        called_args, _ = mock_run.call_args
        cmd = called_args[0]
        self.assertEqual(cmd[0], r"C:\sqlcmd.exe")
        self.assertIn("-S", cmd)
        self.assertEqual(cmd[cmd.index("-S") + 1], "srv-1")
        self.assertIn("-d", cmd)
        self.assertEqual(cmd[cmd.index("-d") + 1], "db-1")
        self.assertIn("-E", cmd)
        self.assertIn("-b", cmd)
        self.assertIn("-i", cmd)
        self.assertEqual(cmd[cmd.index("-i") + 1], str(sql_path))

    def test_run_migration_when_subprocess_returns_nonzero_exits_with_code_1(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sql_path = Path(td) / "m.sql"
            sql_path.write_text("SELECT 1;\n", encoding="utf-8")

            class _CompletedFake:
                def __init__(self) -> None:
                    self.returncode = 17

            with patch.object(runner.shutil, "which", return_value=r"C:\sqlcmd.exe"), \
                 patch.object(runner.subprocess, "run", return_value=_CompletedFake()):
                rc = runner.run_migration(
                    migration_file=sql_path,
                    server="srv",
                    database="db",
                    driver="ODBC Driver 17 for SQL Server",
                    engine="auto",
                )

        self.assertEqual(rc, 1)

    def test_run_migration_with_auto_engine_and_no_sqlcmd_executes_each_batch_via_pyodbc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sql_path = Path(td) / "m.sql"
            sql_path.write_text(
                "SELECT 1;\nGO\nSELECT 2;\n",
                encoding="utf-8",
            )

            fake_conn = _FakeConnection()

            with patch.object(runner.shutil, "which", return_value=None), \
                 patch.object(runner, "connect", return_value=fake_conn) as mock_connect:
                rc = runner.run_migration(
                    migration_file=sql_path,
                    server="srv",
                    database="db",
                    driver="ODBC Driver 17 for SQL Server",
                    engine="auto",
                )

        self.assertEqual(rc, 0)
        self.assertEqual(mock_connect.call_count, 1)
        self.assertEqual(len(fake_conn.cursor_obj.executed), 2)
        self.assertIn("SELECT 1", fake_conn.cursor_obj.executed[0])
        self.assertIn("SELECT 2", fake_conn.cursor_obj.executed[1])

    def test_run_migration_with_pyodbc_engine_and_no_go_separator_executes_once_with_full_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sql_path = Path(td) / "m.sql"
            sql_text = "BEGIN TRAN;\nUPDATE t SET x = 1;\nCOMMIT TRAN;\n"
            sql_path.write_text(sql_text, encoding="utf-8")

            fake_conn = _FakeConnection()

            with patch.object(runner, "connect", return_value=fake_conn):
                rc = runner.run_migration(
                    migration_file=sql_path,
                    server="srv",
                    database="db",
                    driver="ODBC Driver 17 for SQL Server",
                    engine="pyodbc",
                )

        self.assertEqual(rc, 0)
        self.assertEqual(len(fake_conn.cursor_obj.executed), 1)
        executed = fake_conn.cursor_obj.executed[0]
        self.assertIn("BEGIN TRAN", executed)
        self.assertIn("UPDATE t SET x = 1", executed)
        self.assertIn("COMMIT TRAN", executed)

    def test_run_migration_when_pyodbc_batch_raises_propagates_and_main_exits_with_code_1(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sql_path = Path(td) / "m.sql"
            sql_path.write_text("SELECT 1;\nGO\nSELECT 2;\n", encoding="utf-8")

            fake_conn = _FakeConnection()
            fake_conn.cursor_obj._raise_on_call = 2  # second batch blows up

            # Inner: run_migration re-raises
            with patch.object(runner, "connect", return_value=fake_conn):
                with self.assertRaises(RuntimeError):
                    runner.run_migration(
                        migration_file=sql_path,
                        server="srv",
                        database="db",
                        driver="ODBC Driver 17 for SQL Server",
                        engine="pyodbc",
                    )

            # Outer: main() at the CLI boundary catches and returns 1
            fake_conn2 = _FakeConnection()
            fake_conn2.cursor_obj._raise_on_call = 1

            argv = [
                "run_sql_migration.py",
                str(sql_path),
                "--server", "srv",
                "--database", "db",
                "--driver", "ODBC Driver 17 for SQL Server",
                "--engine", "pyodbc",
            ]
            with patch.object(runner, "connect", return_value=fake_conn2), \
                 patch.object(runner.sys, "argv", argv):
                rc = runner.main()

            self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
