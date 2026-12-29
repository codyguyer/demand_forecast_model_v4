"""Unit tests for src/demand_forecast/scheduled_changes.py (fake DB, temp repo files)."""
import shutil
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from openpyxl import Workbook, load_workbook

from src.demand_forecast import scheduled_changes as sc

CONFIG = """changes:
  - id: test_cutover
    effective_on: 2026-12-01
    description: test
    transitions:
      - {legacy_product_code: Prod_224, legacy_bu_code: D100, new_product_code: Prod_228, new_bu_code: D100}
    archive:
      - {group_key: "224", bu_code: D100}
    watchlist_swaps:
      - {old_product_code: "224", bu_code: D100, new_product_code: "228"}
"""


class FakeDB:
    """Minimal in-memory stand-in for the three tables the applier touches."""

    def __init__(self, archive_rowcount=1, history_view=True):
        self.transitions = []          # [legacy, lbu, new, nbu, status, relationship, weight, start, notes]
        self.audit = []                # etl_load_audit rows: [batch, started, status, manifest, notes]
        self.history_view = history_view
        self.dim = {("224", "D100"): [True, "active"]}
        self.bu = {("224", "D100"): "active"}
        self.committed = 0
        self.rolled_back = 0
        self.archive_rowcount = archive_rowcount
        self._snapshot = None
        self.backend = "sqlserver"
        self.history_counts = {}       # (product, bu) -> rows in the history view (default 12)

    def begin(self):
        if self._snapshot is None:
            self._snapshot = ([list(t) for t in self.transitions], {k: list(v) for k, v in self.dim.items()},
                              dict(self.bu), [list(a) for a in self.audit])

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.committed += 1
        self._snapshot = None

    def rollback(self):
        self.rolled_back += 1
        if self._snapshot is not None:
            self.transitions, self.dim, self.bu, self.audit = self._snapshot
            self._snapshot = None

    def close(self):
        pass


class FakeCursor:
    def __init__(self, db):
        self.db = db
        self._rows = []
        self.rowcount = -1

    def execute(self, sql, *p):
        s = " ".join(sql.split()).upper()
        db = self.db
        if s.startswith("SELECT TRANSITION_STATUS"):
            key = tuple(p)
            self._rows = [tuple(t[4:9]) for t in db.transitions if tuple(t[:4]) == key]
        elif s.startswith("SELECT LOAD_BATCH_ID, LOAD_STARTED_AT_UTC, SOURCE_MANIFEST FROM DBO.ETL_LOAD_AUDIT"):
            self._rows = [(a[0], a[1], a[3]) for a in db.audit if a[2] == p[0] and a[4] == p[1]]
        elif s.startswith("INSERT INTO DBO.ETL_LOAD_AUDIT"):
            db.begin()
            db.audit.append([p[0], p[1], p[3], p[5], p[6]])
            self.rowcount = 1
        elif s.startswith("SELECT 1 FROM INFORMATION_SCHEMA.VIEWS"):
            self._rows = [(1,)] if db.history_view else []
        elif s.startswith("SELECT COUNT(*) FROM DBO.VW_FORECAST_UPLOAD_MONTHLY_HISTORY"):
            self._rows = [(db.history_counts.get((p[0], p[1]), 12),)]
        elif s.startswith("SELECT COUNT(*) FROM DBO.VW_FORECAST_UPLOAD_MONTHLY"):
            archived = db.dim.get((p[0], p[1]), [True, "active"])[1] == "archived"
            self._rows = [(0 if archived else 12,)]
        elif s.startswith("SELECT IS_ACTIVE"):
            v = db.dim.get((p[0], p[1]))
            self._rows = [tuple(v)] if v else []
        elif s.startswith("SELECT FORECAST_STATUS FROM DBO.DIM_PRODUCT_BU"):
            v = db.bu.get((p[0], p[1]))
            self._rows = [(v,)] if v else []
        elif s.startswith("INSERT INTO DBO.PRODUCT_TRANSITION_MAP"):
            db.begin()
            db.transitions.append([p[0], p[1], p[2], p[3], "blending", p[4], p[5], None, p[6]])
            self.rowcount = 1
        elif s.startswith("UPDATE DBO.DIM_PRODUCT SET"):
            db.begin()
            key = (p[2], p[3])
            if key in db.dim and db.archive_rowcount == 1:
                db.dim[key] = [False, "archived"]
                self.rowcount = 1
            else:
                self.rowcount = 0
        elif s.startswith("UPDATE DBO.DIM_PRODUCT_BU_ATTRIBUTES"):
            db.begin()
            key = (p[0], p[1])
            if key in db.bu:
                db.bu[key] = "archived"
                self.rowcount = 1
            else:
                self.rowcount = 0
        else:
            raise AssertionError(f"unexpected SQL: {sql}")

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self):
        pass


def make_repo(root: Path, catalog_dup=False):
    (root / "config").mkdir(parents=True)
    (root / "data" / "raw").mkdir(parents=True)
    (root / "config" / "scheduled_changes.yaml").write_text(CONFIG, encoding="utf-8")
    (root / "config" / "product_transitions.csv").write_bytes(
        b"legacy_product_code,legacy_bu_code,new_product_code,new_bu_code,relationship_type,blend_weight,"
        b"blend_start_date,notes\r\nITEM_G3,D200,ITEM_G3-050,D200,replacement,1,,Air/Vac\r\n")
    (root / "config" / "forecast_watchlist.yaml").write_bytes(
        b"defaults:\r\n  horizon_months: 12\r\nproducts:\r\n"
        b'  - {product_code: "224", bu_code: D100, family: "Medical Tables", rank: 2}\r\n'
        b'  - {product_code: "626", bu_code: D100, family: "Medical Tables", rank: 1}\r\n')
    wb = Workbook()
    ws = wb.active
    ws.append(["group_key", "business_unit_code", "product_family", "marketing_manager",
               "salesforce_feature_mode", "sku_list", "is_active", "forecast_status"])
    ws.append(["224", "D100", "Medical Tables", "x", "quantity", "Prod_224", True, "active"])
    ws.append(["228", "D100", "Medical Tables", "x", "quantity", "Prod_228", True, "active"])
    if catalog_dup:
        ws.append(["224", "D100", "Medical Tables", "x", "quantity", "Prod_224", True, "active"])
    wb.save(root / "data" / "raw" / "product_catalog_master.xlsx")


class ScheduledChangeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        make_repo(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_mode(self, db, mode, today, file_base=None):
        return sc.run_scheduled_changes(self.tmp, lambda: db, today=today, mode=mode, file_base=file_base)

    def test_today_eastern_uses_new_york_date(self):
        # 2026-12-01 03:00 UTC is still Nov 30 in New York.
        self.assertEqual(sc.today_eastern(datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc)), date(2026, 11, 30))

    def test_not_due_is_a_no_op(self):
        db = FakeDB()
        rep = self.run_mode(db, "apply", date(2026, 11, 30))[0]
        self.assertFalse(rep.due)
        self.assertEqual(db.transitions, [])
        self.assertEqual(db.committed, 0)
        self.assertFalse((self.tmp / sc.RECEIPT_DIR / "test_cutover.applied.json").exists())

    def test_check_reports_due_unapplied(self):
        db = FakeDB()
        reps = self.run_mode(db, "check", date(2026, 12, 1))
        self.assertTrue(sc.unapplied_due(reps))
        self.assertEqual(db.committed, 0)

    def test_apply_writes_db_files_and_receipt_once(self):
        db = FakeDB()
        rep = self.run_mode(db, "apply", date(2026, 12, 1))[0]
        self.assertTrue(rep.applied)
        self.assertEqual([t[:5] for t in db.transitions], [["PROD_224", "D100", "PROD_228", "D100", "blending"]])
        self.assertIn("[scheduled:test_cutover]", db.transitions[0][8])
        self.assertEqual(db.dim[("224", "D100")], [False, "archived"])
        self.assertEqual(db.bu[("224", "D100")], "archived")
        self.assertEqual(db.committed, 1)
        ws = load_workbook(self.tmp / sc.CATALOG_PATH).active
        self.assertEqual([ws.cell(2, 7).value, ws.cell(2, 8).value], [False, "archived"])
        self.assertEqual(ws.cell(3, 8).value, "active")  # 228 untouched
        csv_bytes = (self.tmp / sc.TRANSITIONS_CSV).read_bytes()
        self.assertIn(b"Prod_224,D100,Prod_228,D100,replacement,1,,", csv_bytes)
        self.assertNotIn(b"\n\n", csv_bytes.replace(b"\r\n", b"\n"))
        wl = (self.tmp / sc.WATCHLIST_YAML).read_bytes()
        self.assertIn(b'product_code: "228", bu_code: D100, reference_codes: ["224"], family:', wl)
        self.assertNotIn(b'product_code: "224"', wl)
        self.assertEqual(wl.count(b"\r\n"), 5)  # CRLF kept
        self.assertTrue((self.tmp / sc.RECEIPT_DIR / "test_cutover.applied.json").exists())
        # second run: nothing new
        rep2 = self.run_mode(db, "apply", date(2026, 12, 2))[0]
        self.assertTrue(rep2.db_applied_before and rep2.files_applied_before)
        self.assertEqual(len(db.transitions), 1)
        self.assertEqual(db.committed, 1)
        self.assertEqual((self.tmp / sc.TRANSITIONS_CSV).read_bytes(), csv_bytes)

    def test_rowcount_mismatch_rolls_back_and_writes_nothing(self):
        db = FakeDB(archive_rowcount=0)
        with self.assertRaises(sc.ScheduledChangeError):
            self.run_mode(db, "apply", date(2026, 12, 1))
        self.assertEqual(db.transitions, [])
        self.assertEqual(db.committed, 0)
        self.assertGreaterEqual(db.rolled_back, 1)
        self.assertEqual(load_workbook(self.tmp / sc.CATALOG_PATH).active.cell(2, 8).value, "active")
        self.assertFalse((self.tmp / sc.RECEIPT_DIR / "test_cutover.applied.json").exists())

    def test_rehearse_rolls_back_and_needs_scratch_copy(self):
        db = FakeDB()
        with self.assertRaises(ValueError):
            self.run_mode(db, "rehearse", date(2026, 12, 1), file_base=self.tmp)
        scratch = Path(tempfile.mkdtemp())
        try:
            for rel in (sc.CATALOG_PATH, sc.TRANSITIONS_CSV, sc.WATCHLIST_YAML):
                (scratch / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(self.tmp / rel, scratch / rel)
            rep = self.run_mode(db, "rehearse", date(2026, 12, 1), file_base=scratch)[0]
            self.assertFalse(rep.applied)
            self.assertEqual(db.transitions, [])            # rolled back
            self.assertEqual(db.dim[("224", "D100")], [True, "active"])
            self.assertEqual(db.committed, 0)
            self.assertEqual(load_workbook(self.tmp / sc.CATALOG_PATH).active.cell(2, 8).value, "active")
            self.assertEqual(load_workbook(scratch / sc.CATALOG_PATH).active.cell(2, 8).value, "archived")
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    def test_duplicate_catalog_rows_refuse(self):
        shutil.rmtree(self.tmp)
        self.tmp.mkdir()
        make_repo(self.tmp, catalog_dup=True)
        db = FakeDB()
        with self.assertRaises(sc.ScheduledChangeError):
            self.run_mode(db, "apply", date(2026, 12, 1))

    def _seed(self, db, status, weight=1.0, notes=""):
        db.transitions.append(["PROD_224", "D100", "PROD_228", "D100", status, "replacement", weight, None, notes])

    def test_held_existing_transition_blocks_archive(self):
        db = FakeDB()
        self._seed(db, "manual_hold")
        with self.assertRaises(sc.ScheduledChangeError):
            self.run_mode(db, "apply", date(2026, 12, 1))
        self.assertEqual(db.dim[("224", "D100")], [True, "active"])
        rep = self.run_mode(db, "check", date(2026, 12, 1))[0]
        self.assertTrue(any("BLOCKED" in a for a in rep.actions))
        self.assertTrue(sc.unapplied_due([rep]))

    def test_mismatched_weight_blocks(self):
        db = FakeDB()
        self._seed(db, "blending", weight=0.5)
        with self.assertRaises(sc.ScheduledChangeError):
            self.run_mode(db, "apply", date(2026, 12, 1))
        self.assertEqual(db.dim[("224", "D100")], [True, "active"])

    def test_preexisting_matching_blending_row_is_accepted(self):
        db = FakeDB()
        self._seed(db, "blending")
        rep = self.run_mode(db, "apply", date(2026, 12, 1))[0]
        self.assertTrue(rep.applied)
        self.assertEqual(len(db.transitions), 1)

    def test_nothing_due_touches_no_db_and_no_files(self):
        def boom():
            raise AssertionError("connection opened before the change is due")
        (self.tmp / sc.CATALOG_PATH).unlink()   # a broken catalog must not matter in November
        reps = sc.run_scheduled_changes(self.tmp, boom, today=date(2026, 11, 1), mode="apply")
        self.assertEqual([r.due for r in reps], [False])
        self.assertEqual(sc.catalog_reload_guard(object(), self.tmp, today=date(2026, 11, 1)), set())
        self.assertEqual(sc.applied_signature(boom, self.tmp, today=date(2026, 11, 1)), [])

    def test_marker_alone_does_not_make_graduated_legal(self):
        db = FakeDB()
        self._seed(db, "graduated", notes="[scheduled:test_cutover] forged")
        with self.assertRaises(sc.ScheduledChangeError):
            self.run_mode(db, "apply", date(2026, 12, 1))
        self.assertTrue(db.dim.get(("224", "D100"), [True])[0])   # 224 NOT archived

    def test_applied_graduated_row_still_reconciles_archive_drift(self):
        db = FakeDB()
        self.run_mode(db, "apply", date(2026, 12, 1))
        db.transitions[0][4] = "graduated"
        db.transitions[0][8] = ""      # notes wiped by a CSV reload
        db.dim[("224", "D100")] = [True, "active"]
        db.bu[("224", "D100")] = "active"   # drift
        self.run_mode(db, "apply", date(2026, 12, 2))
        self.assertEqual(db.dim[("224", "D100")][0], False)

    def test_graduated_is_ok_only_once_applied(self):
        # applied (record exists) + graduated + notes wiped by a CSV reload -> still applied
        ours = FakeDB()
        self.run_mode(ours, "apply", date(2026, 12, 1))
        ours.transitions[0][4] = "graduated"
        ours.transitions[0][8] = "csv reload wiped the notes"
        self.assertTrue(sc.db_state(ours, sc.load_changes(self.tmp / sc.DEFAULT_CONFIG)[0])["applied"])
        theirs = FakeDB()
        self._seed(theirs, "graduated", notes="loaded from csv")
        st = sc.db_state(theirs, sc.load_changes(self.tmp / sc.DEFAULT_CONFIG)[0])
        self.assertFalse(st["applied"])
        self.assertTrue(st["blocked"])

    def test_missing_history_view_refuses_to_archive(self):
        db = FakeDB(history_view=False)
        with self.assertRaises(sc.ScheduledChangeError):
            self.run_mode(db, "apply", date(2026, 12, 1))
        self.assertEqual(db.transitions, [])
        self.assertEqual(db.dim[("224", "D100")], [True, "active"])

    def test_ambiguous_watchlist_refuses(self):
        wl = self.tmp / sc.WATCHLIST_YAML
        extra = b'  - {product_code: "228", bu_code: D100, family: "Medical Tables", rank: 9}' + bytes([13, 10])
        wl.write_bytes(wl.read_bytes() + extra)
        db = FakeDB()
        with self.assertRaises(sc.ScheduledChangeError):
            self.run_mode(db, "apply", date(2026, 12, 1))

    def test_watchlist_state_requires_reference(self):
        entries = [{"product_code": "228", "bu_code": "D100"}]
        swap = sc.WatchlistSwap("224", "D100", "228")
        self.assertFalse(sc.watchlist_swap_ok(entries, swap))
        entries[0]["reference_codes"] = ["224"]
        self.assertTrue(sc.watchlist_swap_ok(entries, swap))
        self.assertFalse(sc.watchlist_swap_ok(entries + [{"product_code": "224", "bu_code": "D100"}], swap))

    def test_reload_guard_uses_durable_state(self):
        db = FakeDB()
        self.assertEqual(sc.catalog_reload_guard(db, self.tmp, today=date(2026, 11, 30)), set())  # not due
        with self.assertRaises(sc.ScheduledChangeError):                                        # due, unapplied
            sc.catalog_reload_guard(db, self.tmp, today=date(2026, 12, 1))
        self.run_mode(db, "apply", date(2026, 12, 1))
        self.assertEqual(sc.catalog_reload_guard(db, self.tmp, today=date(2026, 12, 2)), {("224", "D100")})

    def test_reload_guard_refuses_when_held_row_blocked_the_change(self):
        db = FakeDB()
        self._seed(db, "manual_hold")
        with self.assertRaises(sc.ScheduledChangeError):
            self.run_mode(db, "apply", date(2026, 12, 1))
        with self.assertRaises(sc.ScheduledChangeError):
            sc.catalog_reload_guard(db, self.tmp, today=date(2026, 12, 1))

    def test_applied_signature_and_record(self):
        db = FakeDB()
        self.assertEqual(sc.applied_signature(db, self.tmp, today=date(2026, 12, 2)), [])
        self.run_mode(db, "apply", date(2026, 12, 1))
        sig = sc.applied_signature(db, self.tmp, today=date(2026, 12, 2))
        self.assertEqual([r["change_id"] for r in sig], ["test_cutover"])
        self.assertEqual(sig[0]["spec_hash"], sc.spec_hash(sc.load_changes(self.tmp / sc.DEFAULT_CONFIG)[0]))
        self.assertEqual(len(db.audit), 1)
        self.run_mode(db, "apply", date(2026, 12, 2))           # reconcile again: no new record
        self.assertEqual(sc.applied_signature(db, self.tmp, today=date(2026, 12, 2)), sig)
        self.assertEqual(len(db.audit), 1)

    def test_receipt_written_once(self):
        db = FakeDB()
        self.run_mode(db, "apply", date(2026, 12, 1))
        self.run_mode(db, "apply", date(2026, 12, 2))
        receipts = list((self.tmp / sc.RECEIPT_DIR).glob("test_cutover.applied*.json"))
        self.assertEqual(len(receipts), 1)

    def test_csv_notes_carry_marker(self):
        self.run_mode(FakeDB(), "apply", date(2026, 12, 1))
        self.assertIn(b"[scheduled:test_cutover]", (self.tmp / sc.TRANSITIONS_CSV).read_bytes())

    def test_concurrent_apply_is_refused(self):
        lock = self.tmp / sc.LOCK_FILE
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text("other")
        with self.assertRaises(sc.ScheduledChangeError):
            self.run_mode(FakeDB(), "apply", date(2026, 12, 1))
        self.assertTrue(lock.exists())  # the other holder's lock is left alone

    def test_snapshot_taken_once(self):
        db = FakeDB()
        self.run_mode(db, "apply", date(2026, 12, 1))
        snap = self.tmp / sc.SNAPSHOT_DIR / "test_cutover" / sc.CATALOG_PATH
        self.assertEqual(load_workbook(snap).active.cell(2, 8).value, "active")  # the TRUE original

    def _scratch_copy(self):
        scratch = Path(tempfile.mkdtemp())
        for rel in (sc.CATALOG_PATH, sc.TRANSITIONS_CSV, sc.WATCHLIST_YAML):
            (scratch / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(self.tmp / rel, scratch / rel)
        return scratch

    def test_rehearse_refuses_zero_history_without_flag(self):
        db = FakeDB()
        db.history_counts[("224", "D100")] = 0
        scratch = self._scratch_copy()
        try:
            with self.assertRaises(sc.ScheduledChangeError):
                self.run_mode(db, "rehearse", date(2026, 12, 1), file_base=scratch)
            self.assertEqual(db.committed, 0)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    def test_no_history_flag_lets_never_forecast_product_rehearse(self):
        cfg = self.tmp / sc.DEFAULT_CONFIG
        cfg.write_text(CONFIG.replace('- {group_key: "224", bu_code: D100}',
                                      '- {group_key: "224", bu_code: D100, no_history: true}'), encoding="utf-8")
        change = sc.load_changes(cfg)[0]
        self.assertEqual(change.archive, (("224", "D100"),))
        self.assertEqual(change.archive_no_history, (("224", "D100"),))
        db = FakeDB()
        db.history_counts[("224", "D100")] = 0
        scratch = self._scratch_copy()
        try:
            rep = self.run_mode(db, "rehearse", date(2026, 12, 1), file_base=scratch)[0]
            self.assertTrue(any("in history view = 0" in a for a in rep.actions))
            self.assertEqual(db.dim[("224", "D100")], [True, "active"])   # rolled back
            self.assertEqual(db.committed, 0)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    def test_spec_hash_unchanged_when_no_history_unused(self):
        import hashlib
        import json
        change = sc.load_changes(self.tmp / sc.DEFAULT_CONFIG)[0]
        # the payload exactly as it was before the no_history flag existed (applied changes keep their hash)
        legacy = json.dumps({"id": change.change_id, "effective_on": change.effective_on.isoformat(),
                             "transitions": [list(t.key) + [t.relationship_type, float(t.blend_weight)]
                                             for t in change.transitions],
                             "archive": [[sc.normalize_code(g), sc.normalize_code(b)] for g, b in change.archive],
                             "watchlist": [[w.old_product_code, w.bu_code, w.new_product_code]
                                           for w in change.watchlist_swaps]}, sort_keys=True)
        self.assertEqual(sc.spec_hash(change), hashlib.sha256(legacy.encode()).hexdigest()[:16])
        flagged = sc.ScheduledChange(change.change_id, change.effective_on, "", change.transitions,
                                     change.archive, change.watchlist_swaps, change.archive)
        self.assertNotEqual(sc.spec_hash(flagged), sc.spec_hash(change))

    def test_no_history_must_be_boolean(self):
        bad = self.tmp / "bad_flag.yaml"
        bad.write_text('changes:\n  - {id: a, effective_on: 2026-12-01, archive: '
                       '[{group_key: "224", bu_code: D100, no_history: "yes"}]}\n', encoding="utf-8")
        with self.assertRaises(ValueError):
            sc.load_changes(bad)

    def test_config_validation(self):
        bad = self.tmp / "bad.yaml"
        bad.write_text("changes:\n  - {id: a, effective_on: 2026-12-01, transitions: "
                       "[{legacy_product_code: A, legacy_bu_code: D100, new_product_code: B, new_bu_code: D100, "
                       "blend_weight: 2}]}\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            sc.load_changes(bad)


if __name__ == "__main__":
    unittest.main()
