"""scripts/sql/sync_product_catalog_to_sql.py: catalog sheet -> dim_product_bu_attributes."""
from __future__ import annotations

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pandas as pd

import scripts.sql.sync_product_catalog_to_sql as sync
from src.demand_forecast.scheduled_changes import ScheduledChangeError

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import ops_lib  # noqa: E402
import run_v4  # noqa: E402


def _cfg(**overrides):
    cfg = {"excluded": {"chrg-svc371"}, "preserve": {}, "max_changes": 25, "min_key_overlap": 0.9}
    cfg.update(overrides)
    return cfg


def _sheet_df(rows):
    cols = sync.REQUIRED_COLUMNS
    return pd.DataFrame([dict(zip(cols, r, strict=True)) for r in rows], columns=cols)


def _row(code, bu="D100", sku="", family="Fam", mgr="Pat", mode="quantity", status="active"):
    return (code, bu, family, mgr, mode, sku, status)


def _ods(*rows):
    # (product_code, bu_code, sku_list, product_family, marketing_manager, mode, status)
    return sync.normalize_ods(list(rows))


def _ods_row(code, bu="D100", sku="", family="Fam", mgr="Pat", mode="quantity", status="active"):
    return (code, bu, sku, family, mgr, mode, status)


class NormalizeSheetTests(unittest.TestCase):
    def test_division_folds_to_d200_and_excluded_codes_drop(self):
        sheet = sync.normalize_sheet(_sheet_df([_row("9A599001", "Division"), _row("CHRG-SVC371", "D300")]),
                                     {"chrg-svc371"})
        self.assertEqual(list(sheet), [("9a599001", "D200")])

    def test_refuses_missing_columns_even_forecast_status(self):
        raw = _sheet_df([_row("204")]).drop(columns=["forecast_status"])
        with self.assertRaisesRegex(sync.CatalogSyncError, "forecast_status"):
            sync.normalize_sheet(raw, set())

    def test_refuses_case_insensitive_duplicates(self):
        with self.assertRaisesRegex(sync.CatalogSyncError, "duplicate"):
            sync.normalize_sheet(_sheet_df([_row("Preva"), _row("PREVA")]), set())

    def test_refuses_blank_key_unknown_bu_bad_mode_bad_status(self):
        for rows, msg in (([_row("", "D100")], "blank"), ([_row("204", "D900")], "unknown BU"),
                          ([_row("204", mode="units")], "salesforce_feature_mode"),
                          ([_row("204", status="retired")], "forecast_status")):
            with self.subTest(msg=msg), self.assertRaisesRegex(sync.CatalogSyncError, msg):
                sync.normalize_sheet(_sheet_df(rows), set())

    def test_fully_blank_rows_are_ignored(self):
        sheet = sync.normalize_sheet(_sheet_df([_row("204"), ("", "", "", "", "quantity", "", "")]), set())
        self.assertEqual(len(sheet), 1)

    def test_ods_duplicates_ignoring_case_refuse(self):
        with self.assertRaisesRegex(sync.CatalogSyncError, "duplicate"):
            _ods(_ods_row("Preva"), _ods_row("PREVA"))


class PlanTests(unittest.TestCase):
    def _plan(self, sheet_rows, ods, cfg=None, forced=frozenset(), casing=None):
        sheet = sync.normalize_sheet(_sheet_df(sheet_rows), (cfg or _cfg())["excluded"])
        return sync.build_plan(sheet, ods, cfg or _cfg(), set(forced), casing)

    def test_no_changes_when_equal_ignoring_token_order_and_case(self):
        plan = self._plan([_row("204", sku="PROD_204|ITEM_A")], _ods(_ods_row("204", sku="item_a|PROD_204")))
        self.assertEqual(plan.n_changes, 0)

    def test_update_keeps_ods_casing(self):
        plan = self._plan([_row("preva", mgr="New")], _ods(_ods_row("PREVA", mgr="Old")))
        self.assertEqual(plan.updates, [{"code": "PREVA", "bu": "D100", "changes": {"marketing_manager": ("Old", "New")}}])

    def test_obsolete_sku_list_is_replaced(self):
        plan = self._plan([_row("7291", "D300", sku="PROD_7291")], _ods(_ods_row("7291", "D300", sku="OBSOLETE")))
        self.assertEqual(plan.updates[0]["changes"], {"sku_list": ("OBSOLETE", "PROD_7291")})

    def test_preserved_tokens_stay(self):
        cfg = _cfg(preserve={("chair mounted led light", "D200"): ["ITEM_153915-002"]})
        rows = [_row("Chair Mounted LED Light", "D200", sku="PROD_LT-1100")]
        kept = self._plan(rows, _ods(_ods_row("Chair Mounted LED Light", "D200", sku="PROD_LT-1100|ITEM_153915-002")), cfg)
        self.assertEqual(kept.n_changes, 0)
        missing = self._plan(rows, _ods(_ods_row("Chair Mounted LED Light", "D200", sku="PROD_LT-1100")), cfg)
        self.assertEqual(missing.updates[0]["changes"]["sku_list"][1], "PROD_LT-1100|ITEM_153915-002")

    def test_preserve_entry_without_sheet_pair_is_an_advisory(self):
        cfg = _cfg(preserve={("gone", "D200"): ["ITEM_X"]})
        plan = self._plan([_row("204")], _ods(_ods_row("204")), cfg)
        self.assertTrue(any("preserve_ods_tokens" in a for a in plan.advisories))

    def test_insert_uses_dim_product_casing_and_flags_missing_onboarding(self):
        plan = self._plan([_row("ab-1", "D200"), _row("new-2", "D300")], _ods(),
                          casing={("ab-1", "D200"): "AB-1"})
        self.assertEqual([(i["code"], i["bu"], i["bu_name"]) for i in plan.inserts],
                         [("AB-1", "D200", "Dental"), ("new-2", "D300", "Animal Health")])
        self.assertEqual(sum("not in dim_product" in a for a in plan.advisories), 1)

    def test_never_deletes_ods_only_pairs(self):
        plan = self._plan([_row("204")], _ods(_ods_row("204"), _ods_row("999")))
        self.assertEqual(plan.n_changes, 0)
        self.assertTrue(any("999/D100" in a for a in plan.advisories))

    def test_forced_archive_wins_over_sheet(self):
        plan = self._plan([_row("224", status="active")], _ods(_ods_row("224", status="active")),
                          forced={("224", "D100")})
        self.assertEqual(plan.updates[0]["changes"], {"forecast_status": ("active", "archived")})


class BrakeTests(unittest.TestCase):
    def test_size_and_overlap(self):
        ods = _ods(*[_ods_row(str(i)) for i in range(10)])
        sheet = sync.normalize_sheet(_sheet_df([_row(str(i), mgr="X") for i in range(10)]), set())
        plan = sync.build_plan(sheet, ods, _cfg(), set())
        self.assertEqual(plan.n_changes, 10)
        self.assertIn("exceeds", " ".join(sync.brake_reasons(plan, sheet, ods, _cfg(max_changes=5))))
        self.assertEqual(sync.brake_reasons(plan, sheet, ods, _cfg()), [])
        other = sync.normalize_sheet(_sheet_df([_row(f"x{i}") for i in range(10)]), set())
        self.assertIn("ODS pairs", " ".join(sync.brake_reasons(sync.Plan(), other, ods, _cfg())))


class PublisherTests(unittest.TestCase):
    def test_only_the_authorized_checkout_and_its_own_sheet(self):
        prod = Path(tempfile.mkdtemp()) / "demand_forecast_model_v4"
        copy = Path(tempfile.mkdtemp()) / "demand_forecast_model_v4"   # same name, other place
        for p in (prod, copy):
            p.mkdir()
        sheet = prod / "data" / "raw" / "product_catalog_master.xlsx"
        self.assertIsNone(sync.publisher_refusal(prod, sheet, str(prod)))
        self.assertIsNone(sync.publisher_refusal(prod, Path(str(sheet).upper()), str(prod)))
        self.assertIn("only", sync.publisher_refusal(copy, copy / "data" / "raw" / "product_catalog_master.xlsx", str(prod)))
        self.assertIn("published", sync.publisher_refusal(prod, prod / "outputs" / "old_catalog.xlsx", str(prod)))
        self.assertIn("no authorized_publisher", sync.publisher_refusal(prod, sheet, ""))

    def test_config_names_this_checkout(self):
        cfg = sync.load_config()
        self.assertEqual(len(cfg["preserve"]), 9)
        if not str(sync.BASE).lower().startswith("c:\\users\\cguyer\\"):
            self.skipTest("not Cody's prod checkout")
        if sync.BASE.name != "demand_forecast_model_v4":
            # v4_dev, worktrees and replicas must be refused; only the prod checkout is named.
            self.assertIsNotNone(sync.publisher_refusal(sync.BASE, sync.DEFAULT_SHEET, cfg["authorized_publisher"]))
            return
        self.assertIsNone(sync.publisher_refusal(sync.BASE, sync.DEFAULT_SHEET, cfg["authorized_publisher"]))


class CheckModeTests(unittest.TestCase):
    def test_check_never_writes(self):
        conn = _Conn([_ods_row("7291", "D300", sku="OBSOLETE")])
        sheet = Path(tempfile.mkdtemp()) / "c.xlsx"
        _sheet_df([_row("7291", "D300", sku="PROD_7291")]).to_excel(sheet, sheet_name=sync.SHEET_NAME, index=False)
        with patch("src.demand_forecast.sql.connect", return_value=conn), \
                patch("src.demand_forecast.scheduled_changes.catalog_reload_guard", return_value=set()), \
                patch.object(sync, "_target_identity", return_value={}), \
                redirect_stdout(io.StringIO()) as out:
            rc = sync.main(["--catalog-file", str(sheet)])
        self.assertEqual(rc, 0)
        self.assertIn("CHANGES check only: updates=1", out.getvalue())
        verbs = {verb for verb, _, _ in conn.log}
        self.assertEqual(verbs, {"SELECT"})
        self.assertEqual(conn.commits, 0)

    def test_apply_refused_outside_the_authorized_checkout(self):
        sheet = Path(tempfile.mkdtemp()) / "c.xlsx"
        _sheet_df([_row("7291", "D300")]).to_excel(sheet, sheet_name=sync.SHEET_NAME, index=False)
        with patch("src.demand_forecast.sql.connect") as connect, redirect_stderr(io.StringIO()) as err:
            rc = sync.main(["--apply", "--catalog-file", str(sheet)])
        self.assertEqual(rc, 2)
        self.assertIn("REFUSED", err.getvalue())
        connect.assert_not_called()


class _Cur:
    def __init__(self, conn):
        self.conn, self.rowcount = conn, 1

    def execute(self, sql, *params):
        self.conn.log.append((sql.split()[0].upper(), sql, params))
        if self.conn.fail_on and self.conn.fail_on in sql:
            raise RuntimeError("boom")
        if sql.startswith("SELECT product_code, bu_code, sku_list"):
            self._rows = self.conn.ods_rows
        elif sql.startswith("SELECT product_code, business_unit_code"):
            self._rows = []
        self.rowcount = self.conn.update_rowcount if sql.startswith("UPDATE dbo.dim_product_bu_attributes") else 1

    def fetchall(self):
        return self._rows


class _Conn:
    backend = "postgres"

    def __init__(self, ods_rows, fail_on=None, update_rowcount=1):
        self.ods_rows, self.fail_on, self.update_rowcount = ods_rows, fail_on, update_rowcount
        self.log, self.commits, self.rollbacks = [], 0, 0

    def cursor(self):
        return _Cur(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        pass


class ApplyTests(unittest.TestCase):
    def setUp(self):
        out = Path(tempfile.mkdtemp())
        for target, value in ((sync, "OUT_DIR"),):
            p = patch.object(target, value, out)
            p.start()
            self.addCleanup(p.stop)
        self.out = out
        g = patch("src.demand_forecast.scheduled_changes.catalog_reload_guard", return_value=set())
        self.guard = g.start()
        self.addCleanup(g.stop)
        self.sheet = sync.normalize_sheet(_sheet_df([_row("7291", "D300", sku="PROD_7291")]), set())

    def _apply(self, conn, allow_large=False):
        return sync.apply_sync(conn, self.sheet, _cfg(), {"load_scope": "t"}, allow_large)

    def test_success_locks_writes_audits_and_snapshots(self):
        conn = _Conn([_ods_row("7291", "D300", sku="OBSOLETE")])
        batch, plan = self._apply(conn)
        sqls = [s for _, s, _ in conn.log]
        self.assertIn("pg_advisory_xact_lock(2281229)", " ".join(sqls))
        self.assertTrue(sqls[0].startswith("INSERT INTO dbo.etl_load_audit"))
        self.assertTrue(any(s.startswith("UPDATE dbo.dim_product_bu_attributes") for s in sqls))
        self.assertIn("'SUCCESS'", sqls[-1])
        self.assertEqual(conn.commits, 2)          # RUNNING first, then the data + SUCCESS together
        self.assertEqual(len(list(self.out.glob("*_before.json"))), 1)
        self.assertEqual(plan.n_changes, 1)

    def test_lock_comes_before_the_fresh_read(self):
        conn = _Conn([_ods_row("7291", "D300", sku="PROD_7291")])
        self._apply(conn)
        sqls = [s for _, s, _ in conn.log]
        lock = next(i for i, s in enumerate(sqls) if "pg_advisory_xact_lock" in s)
        read = next(i for i, s in enumerate(sqls) if s.startswith("SELECT product_code, bu_code, sku_list"))
        self.assertLess(lock, read)

    def test_failure_rolls_back_and_records_failed(self):
        conn = _Conn([_ods_row("7291", "D300", sku="OBSOLETE")], fail_on="UPDATE dbo.dim_product_bu_attributes")
        with self.assertRaises(RuntimeError):
            self._apply(conn)
        self.assertEqual(conn.rollbacks, 1)
        self.assertIn("'FAILED'", conn.log[-1][1])

    def test_update_touching_other_than_one_row_fails(self):
        conn = _Conn([_ods_row("7291", "D300", sku="OBSOLETE")], update_rowcount=0)
        with self.assertRaisesRegex(sync.CatalogSyncError, "expected 1"):
            self._apply(conn)
        self.assertIn("'FAILED'", conn.log[-1][1])

    def test_due_unapplied_scheduled_change_refuses(self):
        self.guard.side_effect = ScheduledChangeError("due but not applied")
        conn = _Conn([_ods_row("7291", "D300", sku="OBSOLETE")])
        with self.assertRaises(ScheduledChangeError):
            self._apply(conn)
        self.assertFalse(any(s.startswith("UPDATE dbo.dim_product_bu_attributes") for _, s, _ in conn.log))
        self.assertIn("'FAILED'", conn.log[-1][1])

    def test_brake_refuses_unless_allow_large(self):
        conn = _Conn([_ods_row("7291", "D300", sku="OBSOLETE")])
        with patch.object(sync, "brake_reasons", return_value=["too big"]):
            with self.assertRaisesRegex(sync.CatalogSyncError, "brake"):
                self._apply(conn)
            batch, plan = self._apply(_Conn([_ods_row("7291", "D300", sku="OBSOLETE")]), allow_large=True)
        self.assertEqual(plan.n_changes, 1)


class RunV4InputsTests(unittest.TestCase):
    def _stages(self, *argv):
        seen = []

        def fake(cmd, workflow, dry_run):
            seen.append(workflow)
            return ops_lib.ProcResult(returncode=0, seconds=0.0, log_path=Path("x.log"), tail="")
        with patch.object(run_v4, "_run_stage", side_effect=fake), patch.object(ops_lib, "assert_no_excel"):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                run_v4.main(["--mode", "inputs", "--skip-essbase", "--skip-salesforce", *argv])
        return seen

    def test_catalog_sync_runs_before_actuals_and_can_be_skipped(self):
        seen = self._stages()
        self.assertLess(seen.index("v4_inputs_catalog_sync"), seen.index("v4_inputs_actuals"))
        self.assertNotIn("v4_inputs_catalog_sync", self._stages("--skip-catalog-sync"))

    def test_full_mode_forwards_skip_catalog_sync(self):
        cmds = []

        def fake(cmd, workflow, dry_run):
            cmds.append(cmd)
            return None
        with patch.object(run_v4, "_run_stage", side_effect=fake):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                run_v4.main(["--mode", "full", "--dry-run", "--skip-catalog-sync"])
        self.assertIn("--skip-catalog-sync", cmds[0])


if __name__ == "__main__":
    unittest.main()
