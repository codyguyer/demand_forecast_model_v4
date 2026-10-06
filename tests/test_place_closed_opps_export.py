from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path

import pandas as pd

import scripts.salesforce.combine_closed_opportunities as combine
from scripts.salesforce import place_closed_opps_export as place

RECORD = {"Dental": "Dental", "Medical": "Medical", "AH": "Animal Health"}
FILED = {"Dental": "Dental", "Medical": "Medical", "AH": "Vet"}
ARGS = ["--as-of", "2026-10-05", "--min-rows", "10"]
STAMP = "2026-10-05-13-00-11"
OCT_1 = dt.datetime(2026, 10, 1, 9, 0).timestamp()
LATER = dt.datetime(2026, 10, 5, 16, 0).timestamp()


def _frame(record_type: str, ids: list[str], close: str, last_change: str) -> pd.DataFrame:
    n = len(ids)
    return pd.DataFrame({
        "Opportunity ID": ids,
        "Opportunity Record Type": [record_type] * n,
        "Product Code": ["204"] * n,
        "Stage": ["8-PO In House"] * n,
        "Created Date": ["1/5/2020"] * n,
        "Close Date": [close] * n,
        "Last Stage Change Date": [last_change] * n,
    })


def _ids(tag: str, n: int) -> list[str]:
    return [f"0066g00000{tag}{i:03d}" for i in range(n)]


def _pull(folder: Path, prefix: str, record_type: str | None = None, stamp: str = STAMP,
          extra_ids: list[str] | None = None) -> Path:
    """Last 60 days: 5 history opportunities re-pulled + 3 newly closed (+ any extra)."""
    path = folder / f"Sales Ops_Closed Deals_{prefix}-{stamp}.csv"
    ids = _ids(prefix[0] + "H", 5) + _ids(prefix[0] + "N", 3) + (extra_ids or [])
    _frame(record_type or RECORD[prefix], [i + "AAA" for i in ids], "9/15/2026", "9/30/2026").to_csv(
        path, index=False)
    return path


def _history(dest: Path, prefix: str, name: str | None = None, last_change: str = "8/29/2026",
             saved: float = OCT_1, rows: int = 20) -> Path:
    df = _frame(RECORD[prefix], _ids(prefix[0] + "H", rows), "3/1/2024", last_change)
    path = dest / (name or f"Closed Opportunities - {FILED[prefix]}.csv")
    if path.suffix == ".xlsx":
        df.to_excel(path, index=False)
    else:
        df.to_csv(path, index=False)
    os.utime(path, (saved, saved))
    return path


class TestPlaceClosedOpps(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.archive = root / "archive"
        self.dest = root / "Closed Opportunities"
        self.archive.mkdir()
        self.dest.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _main(self, *extra: str, as_of: str = "2026-10-05") -> int:
        return place.main(["--archive-dir", str(self.archive), "--dest", str(self.dest),
                           "--as-of", as_of, "--min-rows", "10", *extra])

    def _bu_files(self, word: str) -> list[str]:
        return [p.name for p in combine.discover_input_files(self.dest) if word in p.name]

    def _ids_in(self, word: str) -> set[str]:
        return set(combine.read_closed_file(self.dest / f"Closed Opportunities - {word}.csv")["Opportunity ID"])

    def _standard(self, history_suffix: str = ".csv") -> None:
        for prefix in RECORD:
            _history(self.dest, prefix, f"Closed Opportunities - {FILED[prefix]}{history_suffix}")
            _pull(self.archive, prefix)

    def _snapshot(self) -> dict[str, bytes]:
        return {p.name: p.read_bytes() for p in self.dest.iterdir() if p.is_file()}

    def test_newest_per_bu_picks_latest_send(self) -> None:
        names = [
            "Sales Ops_Closed Deals_AH-2026-09-01-06-00-11.csv",
            "Sales Ops_Closed Deals_AH-2026-10-01-06-00-11.csv",
            "Sales Ops_Closed Deals_AH-2026-08-01-06-00-11.xlsx",      # capped formatted attachment
            "Sales Ops_Closed Deals_AH_copy-2026-10-05-13-00-11.csv",  # Save-As copy
            "Sales Ops_Open Pipe_AH-2026-10-01-07-00-07.csv",
        ]
        self.assertEqual(place.newest_per_bu(names), {"vet": names[1]})

    def test_merges_onto_hand_export_and_moves_it_aside(self) -> None:
        self._standard(".xlsx")
        self.assertEqual(self._main(), 0)
        for word in ("Dental", "Medical", "Vet"):
            self.assertEqual(self._bu_files(word), [f"Closed Opportunities - {word}.csv"])
        df = combine.read_closed_file(self.dest / "Closed Opportunities - Vet.csv")
        self.assertEqual(len(df), 23)                 # 20 history (5 replaced) + 3 new
        self.assertEqual(df["Opportunity ID"].str.len().max(), 15)
        self.assertEqual(len(list((self.dest / "_superseded").rglob("*.xlsx"))), 3)

    def test_second_run_is_a_no_op(self) -> None:
        self._standard()
        self.assertEqual(self._main(), 0)
        before = self._snapshot()
        self.assertEqual(self._main(), 0)
        self.assertEqual(self._snapshot(), before)

    def test_dry_run_writes_nothing(self) -> None:
        self._standard()
        before = self._snapshot()
        self.assertEqual(self._main("--dry-run"), 0)
        self.assertEqual(self._snapshot(), before)

    def test_deal_moved_between_bus_is_counted_once(self) -> None:
        self._standard()
        moved = _ids("MH", 20)[10]                    # a Medical history deal not in Medical's pull
        _pull(self.archive, "AH", extra_ids=[moved])  # ... now Animal Health in Salesforce
        self.assertEqual(self._main(), 0)
        self.assertNotIn(moved, self._ids_in("Medical"))
        self.assertIn(moved, self._ids_in("Vet"))

    def test_refused_pull_in_one_bu_changes_nothing_anywhere(self) -> None:
        # Codex review 2026-10-05 #1: AH's pull carries a moved Medical deal but fails its
        # own checks, so Medical must not drop the deal on the strength of it.
        self._standard()
        moved = _ids("MH", 20)[10]
        path = _pull(self.archive, "AH", extra_ids=[moved])
        pd.read_csv(path, dtype=str).assign(Extra="x").to_csv(path, index=False)
        before = self._snapshot()
        self.assertEqual(self._main(), 1)
        self.assertEqual(self._snapshot(), before)

    def test_late_bu_still_moves_a_deal_out_of_a_bu_filed_earlier(self) -> None:
        # Codex #5: Medical and Dental filed first; AH's email arrives a day later.
        for prefix in RECORD:
            _history(self.dest, prefix)
        _pull(self.archive, "Medical")
        _pull(self.archive, "Dental")
        self.assertEqual(self._main(), 0)
        moved = _ids("MH", 20)[10]
        _pull(self.archive, "AH", stamp="2026-10-06-06-00-11", extra_ids=[moved])
        self.assertEqual(self._main(as_of="2026-10-06"), 0)
        self.assertNotIn(moved, self._ids_in("Medical"))
        self.assertIn(moved, self._ids_in("Vet"))

    def test_hand_export_saved_after_the_email_wins_even_under_the_filed_name(self) -> None:
        # Codex #2/#3: precedence is send time vs save time, not file name or stage dates.
        self._standard()
        self.assertEqual(self._main(), 0)
        hand = _history(self.dest, "Medical", "Closed Opportunities - Medical.csv",
                        last_change="9/30/2026", saved=LATER)
        self.assertEqual(self._main(), 0)
        ids = self._ids_in("Medical")
        self.assertEqual(len(ids), 20)                # the hand export, no email applied on top
        self.assertNotIn(_ids("MN", 3)[0], ids)
        self.assertEqual(self._bu_files("Medical"), [hand.name])

    def test_email_sent_after_a_hand_export_is_applied_to_it(self) -> None:
        self._standard()
        self.assertEqual(self._main(), 0)
        _history(self.dest, "Dental", "Closed Opportunities - Dental.xlsx", last_change="9/30/2026")
        self.assertEqual(self._main(), 0)              # hand saved Oct 1, email sent Oct 5
        self.assertEqual(self._bu_files("Dental"), ["Closed Opportunities - Dental.csv"])
        self.assertIn(_ids("DN", 3)[0], self._ids_in("Dental"))

    def test_invalid_hand_export_is_refused_and_nothing_moves(self) -> None:
        # Codex #6: a partial hand export must not displace a good history.
        self._standard()
        self.assertEqual(self._main(), 0)
        _history(self.dest, "AH", "Closed Opportunities - Vet.xlsx", rows=5, saved=LATER)
        before = self._snapshot()
        self.assertEqual(self._main(), 1)
        self.assertEqual(self._snapshot(), before)

    def test_wrong_bu_report_is_refused_and_nothing_changes(self) -> None:
        self._standard()
        _pull(self.archive, "AH", record_type="Medical")
        before = self._snapshot()
        self.assertEqual(self._main(), 1)
        self.assertEqual(self._snapshot(), before)

    def test_unowned_file_in_folder_is_refused(self) -> None:
        # Codex #4: the combiner would load it, so the gate must not ignore it.
        self._standard()
        _pull(self.dest, "AH")                         # raw email dropped into the inputs folder
        self.assertEqual(self._main(), 1)

    def test_no_history_to_merge_onto_is_refused(self) -> None:
        for prefix in RECORD:
            _pull(self.archive, prefix)
        self.assertEqual(self._main(), 1)
        self.assertEqual(self._bu_files("Dental"), [])

    def test_legacy_manifest_marks_the_filed_file_as_ours(self) -> None:
        self._standard()
        self.assertEqual(self._main(), 0)
        legacy = {bu: entry["source"] for bu, entry in place._load_manifest(self.dest).items()}
        (self.dest / place.MANIFEST).write_text(json.dumps(legacy), encoding="utf-8")
        data = {k: v for k, v in self._snapshot().items() if k != place.MANIFEST}
        self.assertEqual(self._main(), 0)
        self.assertEqual({k: v for k, v in self._snapshot().items() if k != place.MANIFEST}, data)

    def test_missed_months_are_replayed_in_send_order(self) -> None:
        # Codex re-review #3: November's pull is archived but never filed; February's
        # 60-day pull no longer holds it. Both must land.
        self._standard()
        self.assertEqual(self._main(), 0)
        nov = self.archive / "Sales Ops_Closed Deals_Dental-2026-11-01-06-00-11.csv"
        _frame("Dental", ["0066g00000DNOV0AAA"], "10/20/2026", "10/20/2026").to_csv(nov, index=False)
        feb = self.archive / "Sales Ops_Closed Deals_Dental-2027-02-01-06-00-11.csv"
        _frame("Dental", ["0066g00000DFEB0AAA"], "1/20/2027", "1/20/2027").to_csv(feb, index=False)
        self.assertEqual(self._main(as_of="2027-02-01"), 0)
        ids = self._ids_in("Dental")
        self.assertIn("0066g00000DNOV0", ids)
        self.assertIn("0066g00000DFEB0", ids)

    def test_ownership_survives_the_deal_ageing_out_of_newer_pulls(self) -> None:
        # Codex re-review #2: X moves Medical -> Vet in October; by December Vet's newest
        # pull no longer contains X while an older Medical pull still does.
        self._standard()
        moved = _ids("MH", 5)[0]                       # in Medical's Oct-5 13:00 pull
        _pull(self.archive, "AH", stamp="2026-10-06-06-00-11", extra_ids=[moved])
        self.assertEqual(self._main(as_of="2026-10-06"), 0)
        dec = self.archive / "Sales Ops_Closed Deals_AH-2026-12-01-06-00-11.csv"
        _frame("Animal Health", ["0066g00000ADEC0AAA"], "11/20/2026", "11/20/2026").to_csv(dec, index=False)
        self.assertEqual(self._main(as_of="2026-12-01"), 0)
        self.assertIn(moved, self._ids_in("Vet"))
        self.assertNotIn(moved, self._ids_in("Medical"))

    def test_a_failed_swap_rolls_every_bu_back(self) -> None:
        # Codex re-review #1: one BU's swap fails after another BU's succeeded.
        self._standard()
        moved = _ids("MH", 20)[10]
        _pull(self.archive, "AH", extra_ids=[moved])
        before = self._snapshot()
        real_replace = place.os.replace

        def flaky(src, dst):
            if str(dst).endswith("Vet.csv"):
                raise PermissionError("locked by Excel")
            return real_replace(src, dst)

        place.os.replace = flaky
        try:
            self.assertEqual(self._main(), 2)
        finally:
            place.os.replace = real_replace
        self.assertEqual(self._snapshot(), before)
        self.assertFalse(list(self.dest.glob("*.part")))

    def _gate(self, day: dt.date) -> list:
        return place.cof.check_folder(self.dest, day, reader=combine.read_closed_file,
                                      validator=combine.validate_closed_frame,
                                      discover=combine.discover_input_files,
                                      infer_bu=combine.infer_bu_from_name, min_rows=10)

    def test_failed_rollback_blocks_v4_and_the_next_run_restores_first(self) -> None:
        # Codex re-review 2 #2: the rollback itself breaks part-way. The marker must block
        # v4, and the next run must restore the verified originals before planning, never
        # adopting a half-restored file as a "hand export".
        self._standard()
        self.assertEqual(self._main(), 0)               # job-written history
        before = self._snapshot()
        _pull(self.archive, "Medical", stamp="2026-10-06-06-00-11", extra_ids=["0066g00000MX001"])
        _pull(self.archive, "AH", stamp="2026-10-06-06-00-12", extra_ids=["0066g00000AX001"])
        real_replace, real_copy2 = place.os.replace, place.shutil.copy2
        state = {"broken": False}

        def flaky_replace(src, dst):
            if str(dst).endswith("Vet.csv"):
                state["broken"] = True
                raise PermissionError("locked by Excel")
            return real_replace(src, dst)

        def flaky_copy2(src, dst, *a, **k):
            if state["broken"]:
                with open(src, "rb") as fin, open(dst, "wb") as fout:
                    fout.write(fin.read()[:200])    # a truncated restore, then the error
                raise OSError("disk hiccup")
            return real_copy2(src, dst, *a, **k)

        place.os.replace, place.shutil.copy2 = flaky_replace, flaky_copy2
        try:
            self.assertEqual(self._main(as_of="2026-10-06"), 2)
        finally:
            place.os.replace, place.shutil.copy2 = real_replace, real_copy2
        marker = self.dest / place.cof.INCOMPLETE_MARKER
        self.assertTrue(marker.exists())
        self.assertTrue(all("interrupted" in c.problems[-1] for c in self._gate(dt.date(2026, 10, 6))))
        self.assertEqual(self._main("--dry-run", as_of="2026-10-06"), 2)   # dry run will not restore

        archive_moved = self.archive.with_name("archive_later")
        self.archive.rename(archive_moved)
        self.archive.mkdir()                             # restore only: no emails to apply
        self.assertEqual(self._main(as_of="2026-10-06"), 0)
        self.assertFalse(marker.exists())
        self.assertEqual({k: v for k, v in self._snapshot().items()}, before)
        self.archive.rmdir()
        archive_moved.rename(self.archive)
        self.assertEqual(self._main(as_of="2026-10-06"), 0)  # then the emails file normally
        self.assertIn("0066g00000MX001", self._ids_in("Medical"))
        self.assertIn("0066g00000AX001", self._ids_in("Vet"))

    def test_manifest_write_failure_rolls_every_bu_back(self) -> None:
        # Codex re-review 2 #4.
        self._standard()
        self.assertEqual(self._main(), 0)
        before = self._snapshot()
        _pull(self.archive, "Dental", stamp="2026-10-06-06-00-11", extra_ids=["0066g00000DX001"])
        real_write = place._write_atomic
        calls = {"manifest": 0}

        def flaky_write(path, text):
            if path.name == place.MANIFEST:
                calls["manifest"] += 1
                if calls["manifest"] == 1:              # the filing's write; the restore succeeds
                    raise PermissionError("manifest locked")
            return real_write(path, text)

        place._write_atomic = flaky_write
        try:
            self.assertEqual(self._main(as_of="2026-10-06"), 2)
        finally:
            place._write_atomic = real_write
        self.assertEqual(self._snapshot(), before)
        self.assertFalse((self.dest / place.cof.INCOMPLETE_MARKER).exists())

    def test_hand_export_keeps_its_ownership_after_adoption(self) -> None:
        # Codex re-review 2 #1: a Medical email (13:00) holds X; a 16:00 full Vet hand
        # export holds X after its transfer. X must stay in Vet on every later run.
        self._standard()
        self.assertEqual(self._main(), 0)
        x = _ids("MH", 5)[0]                             # in Medical's 13:00 pull
        vet = _frame("Animal Health", _ids("AH", 20) + [x], "3/1/2024", "9/30/2026")
        hand = self.dest / "Closed Opportunities - Vet.xlsx"
        vet.to_excel(hand, index=False)
        os.utime(hand, (LATER, LATER))
        self.assertEqual(self._main(), 0)                # adopt
        self.assertIn(x, self._ids_in("Vet"))
        self.assertNotIn(x, self._ids_in("Medical"))
        _pull(self.archive, "Dental", stamp="2026-10-07-06-00-11")
        self.assertEqual(self._main(as_of="2026-10-07"), 0)   # a later, unrelated run
        self.assertIn(x, self._ids_in("Vet"))
        self.assertNotIn(x, self._ids_in("Medical"))

    def test_email_sent_before_an_adopted_hand_export_is_never_replayed(self) -> None:
        # Codex re-review 2 #3: 13:00 email, 16:00 hand export (X deleted in Salesforce),
        # then a 14:00 email reaches the archive late. It predates the hand export.
        self._standard()
        self.assertEqual(self._main(), 0)
        hand = _history(self.dest, "Medical", "Closed Opportunities - Medical.xlsx",
                        last_change="9/30/2026", saved=LATER)
        self.assertEqual(self._main(), 0)                # adopt
        late = self.archive / "Sales Ops_Closed Deals_Medical-2026-10-05-14-00-11.csv"
        _frame("Medical", ["0066g00000MDEL0AAA"], "9/1/2026", "9/1/2026").to_csv(late, index=False)
        self.assertEqual(self._main(), 0)
        self.assertNotIn("0066g00000MDEL0", self._ids_in("Medical"))
        self.assertFalse(hand.exists())                  # adopted and moved aside


    def test_partially_restored_hand_export_is_repaired_before_it_can_be_adopted(self) -> None:
        # Codex re-review 3 #1: adopting a hand .xlsx fails; restoring the moved-aside
        # original breaks part-way and leaves a truncated copy. The retry must restore it
        # byte-for-byte (by sha256) before planning, never adopt the truncated file.
        self._standard(".xlsx")
        hand = self.dest / "Closed Opportunities - Medical.xlsx"
        original = hand.read_bytes()
        real_write, real_copy2 = place._write_atomic, place.shutil.copy2
        state = {"broken": False}

        def flaky_write(path, text):
            # Fails after every swap and every move-aside, when the manifest is published.
            if path.name == place.MANIFEST and not state["broken"]:
                state["broken"] = True
                raise PermissionError("manifest locked")
            return real_write(path, text)

        def flaky_copy2(src, dst, *a, **k):
            if state["broken"] and str(dst).endswith("Medical.xlsx"):
                with open(src, "rb") as fin, open(dst, "wb") as fout:
                    fout.write(fin.read()[:500])
                raise OSError("disk hiccup")
            return real_copy2(src, dst, *a, **k)

        place._write_atomic, place.shutil.copy2 = flaky_write, flaky_copy2
        try:
            self.assertEqual(self._main(), 2)
        finally:
            place._write_atomic, place.shutil.copy2 = real_write, real_copy2
        self.assertTrue((self.dest / place.cof.INCOMPLETE_MARKER).exists())
        self.assertNotEqual(hand.read_bytes(), original)     # the damage the retry must repair

        archive_later = self.archive.with_name("archive_later")
        self.archive.rename(archive_later)
        self.archive.mkdir()                                 # restore only
        place.main(["--archive-dir", str(self.archive), "--dest", str(self.dest), *ARGS, "--dry-run"])
        self.assertEqual(self._main(), 0)                    # restores, then adopts the intact export
        self.assertFalse((self.dest / place.cof.INCOMPLETE_MARKER).exists())
        self.assertEqual(len(self._ids_in("Medical")), 20)  # the full hand export, not a truncated copy
        stashed = sorted((self.dest / "_superseded").rglob(hand.name))
        self.assertEqual(stashed[-1].read_bytes(), original)
        self.archive.rmdir()
        archive_later.rename(self.archive)
        self.assertEqual(self._main(), 0)                    # then adopted normally
        self.assertEqual(len(self._ids_in("Medical")), 23)

if __name__ == "__main__":
    unittest.main()
