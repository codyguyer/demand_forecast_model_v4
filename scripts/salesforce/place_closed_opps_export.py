"""Merge the monthly "Sales Ops_Closed Deals_<BU>" CSVs into v4's closed-opps history.

Salesforce emails the Closed Deals reports (Details Only .csv) at 06:00 on the 1st.
The full history is too large for a subscription email ("Report results too large",
2026-01, 2026-07, 2026-10; the limit is on file size), so since 2026-10-05 each BU's
report sends only closed opportunities whose Last Stage Change Date is in the LAST 60
DAYS. The daily 07:20 Salesforce job (Reporting/.../Pipeline YoY/
run_archive_open_pipe.ps1) saves them into the SharePoint Closed_Deals_Archive (kept
forever: it is also the ownership record below) and then runs this.

It works in two phases so a bad input never half-updates the folder.

PLAN (in memory, nothing written). For each BU:
  * The base is the BU's history file. A file this job did not write (its sha256 is
    not the one in the manifest) is a hand-saved full export: it must be complete and
    the right BU, and it replaces the job's own file as the base.
  * EVERY archived email sent after the base is replayed onto it, oldest first: after
    the last email merged into the job's file, or after the hand export was saved
    (send time from the attachment name vs the file's modified time). Replaying all of
    them, not just the newest, means months the job missed are not skipped: a 60-day
    pull no longer holds what closed three months ago.
  * Every opportunity belongs to the BU whose most recent evidence contains it: any
    valid archived email (by send time) or an adopted hand export (by save time). Rows
    for an opportunity that belongs to another BU are dropped: its record type changed,
    and keeping it would count the deal twice. Evidence comes from the whole archive,
    so a deal that has aged out of every newest 60-day pull keeps its owner, and this
    runs for every BU on every run, so a late email still moves deals between BUs.
  Then every resulting file is checked for integrity (full history, right BU, no
  opportunity in two BUs). One refusal stops the whole run. Freshness is left to the
  v4 gate: a BU whose email is late must not hold back the others.

APPLY, only if every BU planned cleanly: verified ``.part`` files are written first,
then each changed BU is swapped in as ``Closed Opportunities - <BU>.csv`` and the files
it replaces move to ``Closed Opportunities/_superseded/`` (never deleted). Any failure
rolls every BU back. A marker file guards the swap; if even the rollback fails it stays,
and the v4 gate blocks until a clean run. The manifest ``.closed_opps_filing.json``
records the last email merged and the sha256 of each file written.

The yearly full hand export (the only thing that drops opportunities deleted in
Salesforce) is simply saved into the folder; the next run adopts it and replays any
email sent after it.

    python -m scripts.salesforce.place_closed_opps_export --dry-run
    python -m scripts.salesforce.place_closed_opps_export
    python -m scripts.salesforce.place_closed_opps_export --dest "<scratch copy of Closed Opportunities>"

Exit 0 filed or nothing new, 1 refused (nothing was changed), 2 IO/arg error or a
filing that had to be rolled back. Prints ``[GATE] closed_opps_filing OK|NOTHING_NEW|REFUSED|ERROR``.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

BASE = Path(__file__).resolve().parents[2]
for _p in (BASE, BASE / "src"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from demand_forecast import closed_opps_freshness as cof  # noqa: E402
from demand_forecast import closed_opps_merge as merge  # noqa: E402
from scripts.salesforce import combine_closed_opportunities as combine  # noqa: E402

GATE = "closed_opps_filing"
MANIFEST = ".closed_opps_filing.json"
DEFAULT_ARCHIVE = (
    r"%USERPROFILE%\Midmark Corporation\S&OP Demand Planning - Documents"
    r"\General\Salesforce History\Closed_Deals_Archive"
)

#: combiner BU key -> (report prefix in the attachment name, filed name)
BUS = {
    "dental": ("Dental", "Closed Opportunities - Dental.csv"),
    "medical": ("Medical", "Closed Opportunities - Medical.csv"),
    "vet": ("AH", "Closed Opportunities - Vet.csv"),
}

#: "Sales Ops_Closed Deals_Medical-2026-11-01-06-00-11.csv"
ATTACHMENT_RE = re.compile(
    r"^Sales Ops_Closed Deals_(?P<prefix>Medical|Dental|AH)"
    r"-(?P<stamp>\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2})\.csv$",
    re.IGNORECASE,
)


def archived_pulls(names: list[str]) -> dict[str, list[str]]:
    """BU key -> its archived attachment names, oldest send first (the stamp sorts lexically)."""
    prefix_to_bu = {prefix.lower(): bu for bu, (prefix, _) in BUS.items()}
    out: dict[str, list[tuple[str, str]]] = {bu: [] for bu in BUS}
    for name in names:
        m = ATTACHMENT_RE.match(name)
        if m:
            out[prefix_to_bu[m.group("prefix").lower()]].append((m.group("stamp"), name))
    return {bu: [n for _, n in sorted(items)] for bu, items in out.items()}


def newest_per_bu(names: list[str]) -> dict[str, str]:
    """BU key -> newest attachment name."""
    return {bu: pulls[-1] for bu, pulls in archived_pulls(names).items() if pulls}


def sent_at(name: str) -> dt.datetime:
    """Send time from the attachment name (Salesforce stamps it in local time)."""
    return dt.datetime.strptime(ATTACHMENT_RE.match(name).group("stamp"), "%Y-%m-%d-%H-%M-%S")


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_manifest(dest: Path) -> dict[str, dict]:
    try:
        raw = json.loads((dest / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[str, dict] = {}
    for bu, entry in raw.items():
        if bu not in BUS:
            continue
        if isinstance(entry, str):
            # The 2026-10-05 first filing recorded only the source name; that file is ours.
            target = dest / BUS[bu][1]
            entry = {"source": entry, "sha256": sha256(target) if target.exists() else None}
        out[bu] = entry
    return out


def _current_files(dest: Path, bu: str) -> list[Path]:
    return [p for p in combine.discover_input_files(dest) if combine.infer_bu_from_name(p) == bu]


def _read_checked(path: Path) -> pd.DataFrame:
    df = combine.read_closed_file(path)
    df = df.rename(columns=lambda c: c.strip() if isinstance(c, str) else c)
    combine.validate_closed_frame(df, path)
    return df


class Pulls:
    """Archived pulls, read and checked once each."""

    def __init__(self, archive: Path) -> None:
        self.archive = archive
        self._cache: dict[str, tuple[pd.DataFrame | None, str | None]] = {}

    def get(self, bu: str, name: str) -> tuple[pd.DataFrame | None, str | None]:
        """(frame, None) when the pull reads and is this BU's report, else (None, problem)."""
        if name not in self._cache:
            try:
                df = _read_checked(self.archive / name)
                rtype, share = cof.dominant_record_type(df)
                expected = cof.EXPECTED_RECORD_TYPE[bu]
                if rtype != expected or share < cof.RECORD_TYPE_MIN_SHARE:
                    raise ValueError(f"record type is {rtype!r} ({share:.0%} of rows), expected {expected!r}; "
                                     f"another BU's report is named as {bu}")
                self._cache[name] = (df, None)
            except Exception as exc:
                self._cache[name] = (None, f"{name}: {exc}")
        return self._cache[name]


@dataclass
class Base:
    path: Path
    frame: pd.DataFrame
    hand: bool                          # adopted on this run (not yet written by the job)
    cutoff: dt.datetime | None          # emails sent after this are not yet in the file
    hand_saved: dt.datetime | None = None  # save time of the full hand export under this history
    aside: list[Path] = field(default_factory=list)


@dataclass
class Plan:
    bu: str
    status: str = "CURRENT"            # CURRENT | FILED | REFUSED
    notes: list[str] = field(default_factory=list)
    frame: pd.DataFrame | None = None  # set when the BU must be (re)written
    aside: list[Path] = field(default_factory=list)
    source: str | None = None          # last email accounted for in this BU's file
    hand_saved: dt.datetime | None = None

    def refuse(self, why: str) -> "Plan":
        self.status, self.frame = "REFUSED", None
        self.notes.append(why)
        return self


def find_base(bu: str, dest: Path, entry: dict, min_rows: int, today: dt.date) -> Base | str:
    """The BU's history to build on, or the reason there is none."""
    target = dest / BUS[bu][1]
    current = _current_files(dest, bu)
    if not current:
        return (f"no history file for {bu} in {dest} to merge onto; save one full export by hand "
                f"(Export -> Details Only), then re-run")
    ours = target if target in current and entry.get("sha256") and sha256(target) == entry["sha256"] else None
    hand = [p for p in current if p != ours]
    if len(hand) > 1:
        return f"{len(hand)} hand-saved files for {bu} ({', '.join(p.name for p in hand)}); keep only the newest"
    path = hand[0] if hand else ours
    try:
        frame = _read_checked(path)
    except Exception as exc:
        return f"{path.name} cannot be read ({exc})"
    if not hand:
        source = entry.get("source")
        hand_saved = dt.datetime.fromisoformat(entry["hand_saved"]) if entry.get("hand_saved") else None
        marks = [t for t in (sent_at(source) if source and ATTACHMENT_RE.match(source) else None, hand_saved) if t]
        return Base(path, frame, hand=False, cutoff=max(marks) if marks else None, hand_saved=hand_saved)
    # Complete and the right BU; it need not be current (the emails on top make it so,
    # and v4's own gate judges freshness).
    check = cof.check_frame(cof.BuCheck(bu), frame, today, min_rows=min_rows, freshness=False)
    if not check.ok:
        return f"hand-saved {path.name} is not a full {bu} export, so nothing was changed: " + "; ".join(check.problems)
    saved = dt.datetime.fromtimestamp(path.stat().st_mtime)
    return Base(path, frame, hand=True, cutoff=saved, hand_saved=saved, aside=[p for p in current if p != target])


def owners(bases: dict[str, Base], archive_names: dict[str, list[str]], pulls: Pulls) -> dict[str, str]:
    """Opportunity ID -> BU of the most recent evidence containing it."""
    evidence: list[tuple[dt.datetime, str, pd.Series]] = []
    for bu, base in bases.items():
        if base.hand_saved:
            # The full hand export under this history, as of its save time. After adoption
            # the job's file still holds its opportunities (less any moved out since, which
            # later evidence accounts for), so it keeps standing as evidence on later runs.
            evidence.append((base.hand_saved, bu, base.frame[merge.ID_COLUMN]))
    for bu, names in archive_names.items():
        for name in names:
            df, _ = pulls.get(bu, name)
            if df is not None:
                evidence.append((sent_at(name), bu, df[merge.ID_COLUMN]))
    owner: dict[str, str] = {}
    for _, bu, ids in sorted(evidence, key=lambda e: e[0]):
        for oid in merge.normalize_ids(ids):
            owner[oid] = bu
    return owner


def plan_bu(bu: str, base: Base, names: list[str], pulls: Pulls, owner: dict[str, str], entry: dict) -> Plan:
    plan = Plan(bu, aside=list(base.aside), source=entry.get("source"), hand_saved=base.hand_saved)
    pending = [n for n in names if base.cutoff is None or sent_at(n) > base.cutoff]
    if base.hand:
        plan.notes.append(f"adopted hand-saved {base.path.name} (saved {base.cutoff:%Y-%m-%d %H:%M})")
        if names and not pending:
            plan.notes.append(f"{names[-1]} was sent before it and is not applied")
        if names:
            plan.source = names[-1]
    rewrite = base.hand

    frame = base.frame
    for name in pending:
        pull, problem = pulls.get(bu, name)
        if pull is None:
            return plan.refuse(problem)
        result = merge.merge_by_id(frame, pull)
        if not result.ok:
            return plan.refuse(f"{name} onto {base.path.name}: " + "; ".join(result.problems))
        frame = result.merged
        plan.notes.append(f"{name} merged: {result.summary()}")
        plan.source = name
        rewrite = True
    if not pending:
        frame = merge.normalize_dates(frame)
        frame[merge.ID_COLUMN] = merge.normalize_ids(frame[merge.ID_COLUMN])

    moved = frame[merge.ID_COLUMN].map(lambda oid: owner.get(oid, bu) != bu)
    if moved.any():
        n = frame.loc[moved, merge.ID_COLUMN].nunique()
        frame = frame[~moved].reset_index(drop=True)
        plan.notes.append(f"{n} opportunit{'y' if n == 1 else 'ies'} now in another BU removed")
        rewrite = True

    if rewrite:
        plan.frame, plan.status = frame, "FILED"
    else:
        plan.notes.append(f"{plan.source} already merged" if plan.source else "no Closed Deals email yet")
    return plan


def folder_problems(plans: dict[str, Plan], bases: dict[str, Base], dest: Path, today: dt.date,
                    min_rows: int) -> list[str]:
    """Integrity problems with the folder as it WOULD be after applying the plans.

    Freshness is the v4 gate's call, and a BU whose email has not arrived yet must not
    hold back the others (the daily archive --check watches lateness).
    """
    problems: list[str] = []
    ids: dict[str, set[str]] = {}
    for bu, plan in plans.items():
        frame = plan.frame if plan.frame is not None else bases[bu].frame
        check = cof.check_frame(cof.BuCheck(bu), frame, today, min_rows=min_rows, freshness=False)
        problems += [f"{bu}: {p}" for p in check.problems]
        ids[bu] = set(merge.normalize_ids(frame[merge.ID_COLUMN]))
    names = sorted(ids)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            shared = ids[a] & ids[b]
            if shared:
                problems.append(f"{len(shared)} opportunities would be in both {a} and {b} "
                                f"(e.g. {', '.join(sorted(shared)[:3])})")
    unknown = [p.name for p in combine.discover_input_files(dest) if combine.infer_bu_from_name(p) not in BUS]
    if unknown:
        problems.append(f"files the combiner would load but no BU owns: {', '.join(unknown)}; move them out")
    return problems


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def recover(dest: Path) -> list[str]:
    """Undo an interrupted filing from its journal (the marker file); [] = folder restored.

    Every original was copied to the stash, with its sha256, BEFORE any swap, so this
    restores and verifies them whether the filing failed, was killed, or its own
    rollback broke part-way. The marker is removed only once everything verifies.
    """
    marker = dest / cof.INCOMPLETE_MARKER
    try:
        journal = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"{marker.name} cannot be read ({exc}); restore the folder from _superseded by hand"]
    problems: list[str] = []
    for item in journal.get("moves", []):
        original, stashed = Path(item["original"]), Path(item["saved"])
        try:
            if not original.exists() or sha256(original) != item["sha256"]:
                shutil.copy2(stashed, original)
            if sha256(original) != item["sha256"]:
                problems.append(f"{original.name} does not match its stashed original after restoring")
        except OSError as exc:
            problems.append(f"could not restore {original.name} ({exc})")
    for item in journal.get("targets", []):
        target = Path(item["target"])
        try:
            if item.get("saved"):
                if not target.exists() or sha256(target) != item["sha256"]:
                    shutil.copy2(item["saved"], target)
                if sha256(target) != item["sha256"]:
                    problems.append(f"{target.name} does not match its stashed original after restoring")
            else:
                target.unlink(missing_ok=True)
        except OSError as exc:
            problems.append(f"could not restore {target.name} ({exc})")
    try:
        if "manifest" not in journal:
            pass                            # not journaled: leave it alone
        elif journal["manifest"] is None:
            (dest / MANIFEST).unlink(missing_ok=True)
        else:
            _write_atomic(dest / MANIFEST, journal["manifest"])
    except OSError as exc:
        problems.append(f"could not restore {MANIFEST} ({exc})")
    for part in dest.glob("*.part"):
        part.unlink(missing_ok=True)
    if not problems:
        marker.unlink(missing_ok=True)
    return problems


def apply(plans: dict[str, Plan], dest: Path, manifest: dict[str, dict]) -> list[str]:
    """Write every planned file and the manifest, all or nothing; returns errors ([] = applied)."""
    writes = {bu: plan for bu, plan in plans.items() if plan.frame is not None}
    parts: dict[str, Path] = {}
    try:
        for bu, plan in writes.items():
            part = dest / (BUS[bu][1] + ".part")
            parts[bu] = part
            plan.frame.to_csv(part, index=False, encoding="utf-8-sig")
            copied = combine._read_csv(part)
            combine.validate_closed_frame(copied, part)
            if len(copied) != len(plan.frame):
                raise OSError(f"{part.name}: re-read {len(copied):,} rows, wrote {len(plan.frame):,}")
    except Exception as exc:
        for part in parts.values():
            part.unlink(missing_ok=True)
        return [f"could not write a verified file, nothing changed ({exc})"]

    # Journal first: every original stashed and fingerprinted before anything is swapped.
    stash = dest / "_superseded" / dt.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    marker = dest / cof.INCOMPLETE_MARKER
    try:
        stash.mkdir(parents=True, exist_ok=True)
        targets, moves = [], []
        for bu, plan in writes.items():
            target = dest / BUS[bu][1]
            item = {"target": str(target), "saved": None, "sha256": None}
            if target.exists():
                saved = stash / target.name
                shutil.copy2(target, saved)
                item.update(saved=str(saved), sha256=sha256(target))
                if sha256(saved) != item["sha256"]:
                    raise OSError(f"stash copy of {target.name} does not match")
            targets.append(item)
            for path in plan.aside:
                if path.exists():
                    saved = stash / path.name
                    shutil.copy2(path, saved)
                    digest = sha256(path)
                    if sha256(saved) != digest:
                        raise OSError(f"stash copy of {path.name} does not match")
                    moves.append({"original": str(path), "saved": str(saved), "sha256": digest})
        old_manifest = (dest / MANIFEST).read_text(encoding="utf-8") if (dest / MANIFEST).exists() else None
        _write_atomic(marker, json.dumps({"started": dt.datetime.now().isoformat(), "targets": targets,
                                          "moves": moves, "manifest": old_manifest}, indent=2))
    except Exception as exc:
        for part in parts.values():
            part.unlink(missing_ok=True)
        marker.unlink(missing_ok=True)
        return [f"could not prepare the filing, nothing changed ({exc})"]

    try:
        for bu in writes:
            os.replace(parts[bu], dest / BUS[bu][1])
            del parts[bu]                   # only once it is in place
        for item in moves:
            Path(item["original"]).unlink()     # already copied + fingerprinted into the stash
        for bu, plan in writes.items():
            entry = {"source": plan.source, "sha256": sha256(dest / BUS[bu][1]),
                     "written": dt.datetime.now().isoformat(timespec="seconds")}
            if plan.hand_saved:
                entry["hand_saved"] = plan.hand_saved.isoformat(timespec="seconds")
            manifest[bu] = entry
        _write_atomic(dest / MANIFEST, json.dumps(manifest, indent=2))
    except Exception as exc:
        errors = [f"filing failed part-way ({exc}); rolling every BU back"]
        problems = recover(dest)
        if problems:
            errors += [f"ROLLBACK INCOMPLETE: {p}" for p in problems]
            errors.append(f"{marker.name} left in place so v4 blocks; the next run retries the restore")
        else:
            errors.append("rolled back: the folder is as it was before this run")
        return errors
    marker.unlink(missing_ok=True)
    return []


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--archive-dir", default=DEFAULT_ARCHIVE)
    ap.add_argument("--dest", type=Path, default=combine.DEFAULT_INPUT_DIR)
    ap.add_argument("--as-of", help="YYYY-MM-DD to judge row floors against (default today)")
    ap.add_argument("--min-rows", type=int, default=cof.DEFAULT_MIN_ROWS)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    archive = Path(os.path.expandvars(args.archive_dir))
    dest = args.dest.resolve()
    today = dt.date.fromisoformat(args.as_of) if args.as_of else dt.date.today()
    print(f"archive : {archive}")
    print(f"dest    : {dest}")
    if not archive.is_dir() or not dest.is_dir():
        print(f"[GATE] {GATE} ERROR folder not found: {archive if not archive.is_dir() else dest}")
        return 2

    names = archived_pulls([p.name for p in archive.iterdir() if p.is_file()])
    pulls = Pulls(archive)
    if (dest / cof.INCOMPLETE_MARKER).exists():
        # An earlier filing was interrupted: put the folder back exactly as it was first.
        if args.dry_run:
            print(f"[GATE] {GATE} ERROR  ({cof.INCOMPLETE_MARKER} present: an interrupted filing needs a "
                  f"real run to restore the folder; a dry run changes nothing)")
            return 2
        problems = recover(dest)
        for p in problems:
            print(f"  ERROR    recovery: {p}")
        if problems:
            print(f"[GATE] {GATE} ERROR  (an interrupted filing could not be restored; v4 stays blocked)")
            return 2
        print(f"  restored the folder from an interrupted filing ({cof.INCOMPLETE_MARKER} cleared)")
    manifest = _load_manifest(dest)

    plans: dict[str, Plan] = {}
    bases: dict[str, Base] = {}
    for bu in BUS:
        try:
            found = find_base(bu, dest, manifest.get(bu, {}), args.min_rows, today)
        except Exception as exc:
            found = f"could not read the history ({exc!r})"
        if isinstance(found, str):
            plans[bu] = Plan(bu).refuse(found)
        else:
            bases[bu] = found
    if not plans:
        owner = owners(bases, names, pulls)
        for bu in BUS:
            try:
                plans[bu] = plan_bu(bu, bases[bu], names[bu], pulls, owner, manifest.get(bu, {}))
            except Exception as exc:
                plans[bu] = Plan(bu).refuse(f"could not plan ({exc!r})")
    refused = any(p.status == "REFUSED" for p in plans.values())
    problems = [] if refused else folder_problems(plans, bases, dest, today, args.min_rows)

    for bu in BUS:
        plan = plans.get(bu, Plan(bu, notes=["not planned (another BU was refused first)"]))
        print(f"  {plan.status:8s} {bu:8s} " + "; ".join(plan.notes))
    for problem in problems:
        print(f"  REFUSED  folder   {problem}")

    if refused or problems:
        print(f"[GATE] {GATE} REFUSED  (nothing was changed; see the reason above)")
        return 1
    if not any(p.frame is not None for p in plans.values()):
        print(f"[GATE] {GATE} NOTHING_NEW")
        return 0
    if args.dry_run:
        print(f"[GATE] {GATE} OK  [dry run, nothing written]")
        return 0

    errors = apply(plans, dest, manifest)
    for e in errors:
        print(f"  ERROR    {e}")
    after = cof.check_folder(dest, today, reader=combine.read_closed_file, validator=combine.validate_closed_frame,
                             discover=combine.discover_input_files, infer_bu=combine.infer_bu_from_name,
                             min_rows=args.min_rows, freshness=False)
    for c in after:
        for p in c.problems:
            print(f"  ERROR    {c.bu}: after filing, {p}")
    if errors or any(not c.ok for c in after):
        print(f"[GATE] {GATE} ERROR")
        return 2
    print(f"[GATE] {GATE} OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
