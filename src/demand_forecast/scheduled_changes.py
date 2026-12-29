"""Dated catalog changes that switch on by themselves in the first production run on/after a date.

Built for the 228/229 cutover (Cody, 2026-10-06, "Option B"): 224/225 keep their own forecast while
they can still be ordered (through 2026-11-30); from the first prod run on/after 2026-12-01 the
transitions 224->228 / 225->229 are wired and 224/225 are archived, with nothing for a person to do.

Design rules (Codex review 2026-10-06, see docs/plans/2026-12_228_229_cutover.md):
* Scoped writes only: the exact transition rows and the exact dim rows, never the whole-table loaders.
* All DB changes for one entry commit in ONE transaction, guarded by exact row counts.
* "Applied" is read from the DB itself every run (durable); the local receipt is just a log.
* Only a production-target pipeline run may apply. Tests, dry runs and replays never do.
* A due change that cannot be applied stops the production run (fail closed).
* ``rehearse`` runs the real statements and ROLLS BACK, and edits copies of the files.
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import shutil
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import yaml

from .data_prep import normalize_code

EASTERN = ZoneInfo("America/New_York")
DEFAULT_CONFIG = Path("config") / "scheduled_changes.yaml"
CATALOG_PATH = Path("data") / "raw" / "product_catalog_master.xlsx"
TRANSITIONS_CSV = Path("config") / "product_transitions.csv"
WATCHLIST_YAML = Path("config") / "forecast_watchlist.yaml"
RECEIPT_DIR = Path("outputs") / "scheduled_changes"
SNAPSHOT_DIR = Path("outputs") / "manual_change_snapshots" / "scheduled_changes"
LOCK_FILE = RECEIPT_DIR / ".apply.lock"
LOCK_STALE_SECONDS = 4 * 3600
ADVISORY_LOCK_KEY = 2281229  # pg_advisory_xact_lock key shared by every applier process


class ScheduledChangeError(RuntimeError):
    """A due scheduled change could not be applied or verified."""


@dataclass(frozen=True)
class Transition:
    legacy_product_code: str
    legacy_bu_code: str
    new_product_code: str
    new_bu_code: str
    relationship_type: str = "replacement"
    blend_weight: float = 1.0
    notes: str = ""

    @property
    def key(self) -> Tuple[str, str, str, str]:
        return (normalize_code(self.legacy_product_code), normalize_code(self.legacy_bu_code),
                normalize_code(self.new_product_code), normalize_code(self.new_bu_code))


@dataclass(frozen=True)
class WatchlistSwap:
    old_product_code: str
    bu_code: str
    new_product_code: str


@dataclass(frozen=True)
class ScheduledChange:
    change_id: str
    effective_on: date
    description: str
    transitions: Tuple[Transition, ...] = ()
    archive: Tuple[Tuple[str, str], ...] = ()          # (group_key, bu_code)
    watchlist_swaps: Tuple[WatchlistSwap, ...] = ()
    # archive keys flagged ``no_history: true``: products that never had a published forecast, so the
    # rehearsal accepts 0 rows for them in the history view (they still must leave the upload view).
    archive_no_history: Tuple[Tuple[str, str], ...] = ()

    def is_due(self, today: date) -> bool:
        return today >= self.effective_on


@dataclass
class ChangeReport:
    change_id: str
    effective_on: str
    due: bool
    db_applied_before: bool
    files_applied_before: bool
    actions: List[str] = field(default_factory=list)
    applied: bool = False
    rehearsal: bool = False

    def as_dict(self) -> dict:
        return dict(self.__dict__)


# --------------------------------------------------------------------------- config
def today_eastern(now: Optional[datetime] = None) -> date:
    now = now or datetime.now(timezone.utc)
    return now.astimezone(EASTERN).date()


def load_changes(path: Path) -> List[ScheduledChange]:
    if not path.exists():
        return []
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    out: List[ScheduledChange] = []
    seen = set()
    for item in raw.get("changes") or []:
        cid = str(item["id"]).strip()
        if not cid or cid in seen:
            raise ValueError(f"scheduled change id missing or duplicated: {cid!r}")
        seen.add(cid)
        eff = item["effective_on"]
        eff = eff if isinstance(eff, date) else date.fromisoformat(str(eff))
        trans = tuple(Transition(**t) for t in item.get("transitions") or [])
        for t in trans:
            if t.relationship_type not in {"replacement", "partial_overlap", "related"}:
                raise ValueError(f"{cid}: bad relationship_type {t.relationship_type!r}")
            if not (0 < float(t.blend_weight) <= 1):
                raise ValueError(f"{cid}: blend_weight must be in (0, 1]")
        archive_items = item.get("archive") or []
        archive = tuple((str(a["group_key"]).strip(), str(a["bu_code"]).strip()) for a in archive_items)
        for a in archive_items:
            if not isinstance(a.get("no_history", False), bool):
                raise ValueError(f"{cid}: archive no_history must be true or false, got {a.get('no_history')!r}")
        no_history = tuple((str(a["group_key"]).strip(), str(a["bu_code"]).strip())
                           for a in archive_items if a.get("no_history") is True)
        swaps = tuple(WatchlistSwap(str(s["old_product_code"]), str(s["bu_code"]), str(s["new_product_code"]))
                      for s in item.get("watchlist_swaps") or [])
        out.append(ScheduledChange(cid, eff, str(item.get("description") or ""), trans, archive, swaps,
                                   no_history))
    return out


# --------------------------------------------------------------------------- DB state
def _fetch(cur, sql: str, *params) -> list:
    cur.execute(sql, *params)
    return list(cur.fetchall())


HISTORY_VIEW = "vw_forecast_upload_monthly_history"
_TRANSITION_SELECT = (
    "SELECT transition_status, relationship_type, blend_weight, blend_start_date, notes "
    "FROM dbo.product_transition_map WHERE upper(legacy_product_code)=? AND upper(legacy_bu_code)=? "
    "AND upper(new_product_code)=? AND upper(new_bu_code)=?"
)


APPLY_STATUS = "SCHEDULED_CHANGE"   # etl_load_audit.load_status of the immutable application record


def marker(change: ScheduledChange) -> str:
    return f"[scheduled:{change.change_id}]"


def spec_hash(change: ScheduledChange) -> str:
    """Stable hash of what the change does (ids, transitions, archive, watch-list swaps)."""
    import hashlib
    spec = {"id": change.change_id, "effective_on": change.effective_on.isoformat(),
            "transitions": [list(t.key) + [t.relationship_type, float(t.blend_weight)]
                            for t in change.transitions],
            "archive": [[normalize_code(g), normalize_code(b)] for g, b in change.archive],
            "watchlist": [[s.old_product_code, s.bu_code, s.new_product_code]
                          for s in change.watchlist_swaps]}
    if change.archive_no_history:
        # only when used, so the hash of every change without the flag (incl. applied ones) is unchanged
        spec["archive_no_history"] = [[normalize_code(g), normalize_code(b)] for g, b in change.archive_no_history]
    payload = json.dumps(spec, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def application_record(cur, change: ScheduledChange) -> Optional[dict]:
    """The immutable DB record written in the same transaction that applied ``change`` (or None)."""
    rows = _fetch(cur, "SELECT load_batch_id, load_started_at_utc, source_manifest FROM dbo.etl_load_audit "
                       "WHERE load_status=? AND notes=? ORDER BY load_started_at_utc", APPLY_STATUS,
                  f"scheduled:{change.change_id}")
    if not rows:
        return None
    batch, started, manifest = rows[0]
    try:
        man = json.loads(manifest or "{}")
    except ValueError:
        man = {}
    return {"load_batch_id": str(batch), "applied_at_utc": str(started), "spec_hash": man.get("spec_hash")}


def classify_transition_row(change: ScheduledChange, t: Transition, row, applied: bool = False) -> str:
    """'ok' | 'held' | 'mismatch' for one existing product_transition_map row.

    Once this change is APPLIED (its etl_load_audit record exists; notes can be overwritten by a
    CSV reload, so they are not relied on) the row may later be 'graduated' by the pipeline's own
    cutover logic, which is legitimate. A row that was already there and is
    held/graduated, or whose relationship/weight/start date differs, must stop the change:
    archiving the legacy product next to it would leave the new product unblended.
    """
    status, rel, weight, start, notes = (row + (None,) * 5)[:5]
    status = str(status or "").strip().lower()
    try:
        weight_ok = abs(float(weight) - float(t.blend_weight)) < 1e-9
    except (TypeError, ValueError):
        weight_ok = False
    if str(rel or "").strip().lower() != t.relationship_type or not weight_ok or start not in (None, ""):
        return "mismatch"
    if status == "blending" or (status == "graduated" and applied):
        return "ok"
    return "held"


def history_view_exists(conn) -> bool:
    cur = conn.cursor()
    try:
        cur.execute("SELECT 1 FROM information_schema.views WHERE lower(table_name) = ?", HISTORY_VIEW)
        return cur.fetchone() is not None
    finally:
        cur.close()


def db_state(conn, change: ScheduledChange) -> Dict[str, object]:
    """Read-only: which parts of ``change`` are already true in the DB."""
    cur = conn.cursor()
    record = application_record(cur, change)
    present: Dict[tuple, List[str]] = {}
    for t in change.transitions:
        rows = _fetch(cur, _TRANSITION_SELECT, *t.key)
        present[t.key] = [classify_transition_row(change, t, tuple(r), applied=record is not None) for r in rows]
    archived = {}
    for gk, bu in change.archive:
        dp = _fetch(cur, "SELECT is_active, forecast_status FROM dbo.dim_product "
                         "WHERE product_code=? AND business_unit_code=?", gk, bu)
        ba = _fetch(cur, "SELECT forecast_status FROM dbo.dim_product_bu_attributes "
                         "WHERE product_code=? AND bu_code=?", gk, bu)
        archived[(gk, bu)] = {
            "dim_product_rows": len(dp),
            "dim_product_archived": bool(dp) and all((not bool(r[0])) and str(r[1]).lower() == "archived" for r in dp),
            "bu_attr_rows": len(ba),
            "bu_attr_archived": bool(ba) and all(str(r[0]).lower() == "archived" for r in ba),
        }
    cur.close()
    transitions_ok = all(v == ["ok"] for v in present.values())
    archive_ok = all(a["dim_product_archived"] and a["bu_attr_archived"] for a in archived.values())
    return {"transitions": present, "archive": archived, "record": record,
            "applied": transitions_ok and archive_ok and record is not None,
            "blocked": [k for k, v in present.items() if any(x in ("held", "mismatch") for x in v) or len(v) > 1]}


def apply_db(conn, change: ScheduledChange, *, rehearse: bool = False) -> List[str]:
    """Apply the DB part of ``change`` in ONE transaction (commit, or roll back when rehearsing)."""
    actions: List[str] = []
    cur = conn.cursor()
    try:
        if getattr(conn, "backend", "") == "postgres":
            cur.execute(f"SELECT pg_advisory_xact_lock({ADVISORY_LOCK_KEY})")
        if change.archive and not history_view_exists(conn):
            raise ScheduledChangeError(
                f"{change.change_id}: {HISTORY_VIEW} is missing; archiving would erase the archived products' "
                "historical forecasts from the accuracy reports. Apply migration 20261007_forecast_upload_history_view.sql.")
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        already = application_record(cur, change) is not None   # read under the xact lock
        for t in change.transitions:
            existing = [tuple(r) for r in _fetch(cur, _TRANSITION_SELECT, *t.key)]
            if len(existing) > 1:
                raise ScheduledChangeError(f"{change.change_id}: duplicate transition rows for {t.key}")
            if existing:
                verdict = classify_transition_row(change, t, existing[0], applied=already)
                if verdict != "ok":
                    raise ScheduledChangeError(
                        f"{change.change_id}: transition {t.key} already exists but is {verdict} "
                        f"(status={existing[0][0]!r}, relationship={existing[0][1]!r}, weight={existing[0][2]!r}, "
                        f"start={existing[0][3]!r}); NOT archiving. A person must resolve this row.")
                actions.append(f"transition {t.key} already present and matches (status {existing[0][0]})")
                continue
            note = f"{marker(change)} {t.notes or ''}".strip()[:500]
            cur.execute(
                "INSERT INTO dbo.product_transition_map (legacy_product_code, legacy_bu_code, new_product_code, "
                "new_bu_code, relationship_type, blend_weight, blend_start_date, transition_status, notes, "
                "created_at_utc, updated_at_utc) VALUES (?, ?, ?, ?, ?, ?, NULL, 'blending', ?, ?, ?)",
                *t.key, t.relationship_type, float(t.blend_weight), note, now, now)
            if cur.rowcount != 1:
                raise ScheduledChangeError(f"{change.change_id}: transition insert affected {cur.rowcount} rows")
            actions.append(f"inserted transition {t.key} (blending)")
        for gk, bu in change.archive:
            cur.execute("UPDATE dbo.dim_product SET is_active=?, forecast_status='archived', updated_at_utc=? "
                        "WHERE product_code=? AND business_unit_code=?", False, now, gk, bu)
            n1 = cur.rowcount
            cur.execute("UPDATE dbo.dim_product_bu_attributes SET forecast_status='archived' "
                        "WHERE product_code=? AND bu_code=?", gk, bu)
            n2 = cur.rowcount
            if n1 != 1 or n2 != 1:
                raise ScheduledChangeError(
                    f"{change.change_id}: archive {gk}/{bu} expected 1+1 rows, got dim_product={n1} bu_attr={n2}")
            actions.append(f"archived {gk}/{bu} (dim_product is_active=0, both tables forecast_status=archived)")
        if application_record(cur, change) is None:
            import getpass
            cur.execute(
                "INSERT INTO dbo.etl_load_audit (load_batch_id, load_started_at_utc, load_finished_at_utc, "
                "load_status, initiated_by, source_manifest, notes) VALUES (?, ?, ?, ?, ?, ?, ?)",
                str(uuid.uuid4()), now, now, APPLY_STATUS, getpass.getuser()[:100],
                json.dumps({"change_id": change.change_id, "spec_hash": spec_hash(change),
                            "effective_on": change.effective_on.isoformat(),
                            "transitions": [list(t.key) for t in change.transitions],
                            "archive": [list(a) for a in change.archive]}),
                f"scheduled:{change.change_id}")
            actions.append("application record written (etl_load_audit)")
        state = db_state(conn, change)  # same connection = same open transaction
        if not state["applied"]:
            raise ScheduledChangeError(f"{change.change_id}: post-apply verification failed: {state}")
        if rehearse and change.archive:
            # Downstream effect inside the same transaction: the published upload view drops the archived
            # products, the history view (accuracy) keeps them. A product flagged no_history never had a
            # published forecast, so 0 history rows is expected for it.
            no_hist = {(normalize_code(g), normalize_code(b)) for g, b in change.archive_no_history}
            for gk, bu in change.archive:
                counts = {}
                for view in ("vw_forecast_upload_monthly", HISTORY_VIEW):
                    rows = _fetch(cur, f"SELECT COUNT(*) FROM dbo.{view} WHERE lower(product_code)=lower(?) "
                                       "AND lower(bu_code)=lower(?)", gk, bu)
                    counts[view] = int(rows[0][0]) if rows else -1
                min_history = 0 if (normalize_code(gk), normalize_code(bu)) in no_hist else 1
                if counts["vw_forecast_upload_monthly"] != 0 or counts[HISTORY_VIEW] < min_history:
                    raise ScheduledChangeError(f"{change.change_id}: rehearsal view check failed for {gk}/{bu}: {counts}")
                actions.append(f"REHEARSAL: {gk}/{bu} rows in upload view = 0, in history view = {counts[HISTORY_VIEW]}")
        if rehearse:
            conn.rollback()
            actions.append("REHEARSAL: verified inside the transaction, then ROLLED BACK")
        else:
            conn.commit()
            actions.append("committed")
        return actions
    except Exception:
        conn.rollback()
        raise
    finally:
        try:
            cur.close()
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------- files
def _atomic_write_bytes(path: Path, data: bytes) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _snapshot_originals(base: Path, change: ScheduledChange) -> Optional[Path]:
    """Copy the files this change edits, once (a retry must not overwrite the true originals)."""
    dest = base / SNAPSHOT_DIR / change.change_id
    if dest.exists():
        return None
    for rel in (CATALOG_PATH, TRANSITIONS_CSV, WATCHLIST_YAML):
        if (base / rel).exists():
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(base / rel, dest / rel)
    return dest


def _watch_entries(text: str) -> List[dict]:
    return list((yaml.safe_load(text) or {}).get("products") or [])


def _watch_key(entry: dict) -> Tuple[str, str]:
    return (str(entry.get("product_code", "")).strip().upper(), str(entry.get("bu_code", "")).strip().upper())


def watchlist_swap_ok(entries: List[dict], s: WatchlistSwap) -> bool:
    """Legacy entry gone; exactly one successor entry, carrying the legacy code as a reference."""
    old = (s.old_product_code.strip().upper(), s.bu_code.strip().upper())
    new = (s.new_product_code.strip().upper(), s.bu_code.strip().upper())
    if any(_watch_key(e) == old for e in entries):
        return False
    succ = [e for e in entries if _watch_key(e) == new]
    if len(succ) != 1:
        return False
    refs = {str(c).strip().upper() for c in (succ[0].get("reference_codes") or [])}
    return s.old_product_code.strip().upper() in refs


def catalog_rows(base: Path, change: ScheduledChange) -> Dict[Tuple[str, str], List[int]]:
    from openpyxl import load_workbook
    wb = load_workbook(base / CATALOG_PATH, read_only=True)
    ws = wb.worksheets[0]
    hdr = {str(c.value).strip(): i for i, c in enumerate(next(ws.iter_rows(max_row=1)))}
    want = {(normalize_code(g), normalize_code(b)): [] for g, b in change.archive}
    for r_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
        key = (normalize_code(row[hdr["group_key"]]), normalize_code(row[hdr["business_unit_code"]]))
        if key in want:
            want[key].append(r_idx)
    wb.close()
    return want


def files_state(base: Path, change: ScheduledChange) -> Dict[str, bool]:
    from openpyxl import load_workbook
    out = {"catalog": True, "transitions_csv": True, "watchlist": True}
    if change.archive:
        wb = load_workbook(base / CATALOG_PATH, read_only=True)
        ws = wb.worksheets[0]
        hdr = {str(c.value).strip(): i for i, c in enumerate(next(ws.iter_rows(max_row=1)))}
        keys = {(normalize_code(g), normalize_code(b)) for g, b in change.archive}
        for row in ws.iter_rows(min_row=2, values_only=True):
            key = (normalize_code(row[hdr["group_key"]]), normalize_code(row[hdr["business_unit_code"]]))
            if key in keys and str(row[hdr["forecast_status"]]).strip().lower() != "archived":
                out["catalog"] = False
        wb.close()
    if change.transitions:
        have = set()
        with open(base / TRANSITIONS_CSV, newline="", encoding="utf-8-sig") as fh:
            for r in csv.DictReader(fh):
                have.add((normalize_code(r["legacy_product_code"]), normalize_code(r["legacy_bu_code"]),
                          normalize_code(r["new_product_code"]), normalize_code(r["new_bu_code"])))
        out["transitions_csv"] = all(t.key in have for t in change.transitions)
    if change.watchlist_swaps:
        entries = _watch_entries((base / WATCHLIST_YAML).read_text(encoding="utf-8"))
        out["watchlist"] = all(watchlist_swap_ok(entries, s) for s in change.watchlist_swaps)
    return out


def _watch_line_re(code: str, bu: str):
    return re.compile(r'(\{\s*product_code:\s*)"' + re.escape(code) + r'"(,\s*bu_code:\s*' + re.escape(bu) + r',)')


def apply_files(base: Path, change: ScheduledChange) -> List[str]:
    """Idempotently bring the repo files in line with ``change``. Each file is written atomically."""
    from openpyxl import load_workbook
    actions: List[str] = []
    snap = _snapshot_originals(base, change)
    if snap is not None:
        actions.append(f"original files snapshotted to {snap}")
    if change.archive:
        path = base / CATALOG_PATH
        rows = catalog_rows(base, change)
        for key, idx in rows.items():
            if len(idx) != 1:
                raise ScheduledChangeError(f"{change.change_id}: catalog row {key} matched {len(idx)} rows")
        wb = load_workbook(path)
        ws = wb.worksheets[0]
        hdr = {str(c.value).strip(): c.column for c in ws[1]}
        changed = []
        for key, (r,) in rows.items():
            if str(ws.cell(r, hdr["forecast_status"]).value).strip().lower() != "archived":
                ws.cell(r, hdr["forecast_status"]).value = "archived"
                if "is_active" in hdr:
                    ws.cell(r, hdr["is_active"]).value = False
                changed.append(f"{key[0]}/{key[1]} (row {r})")
        if changed:
            buf = io.BytesIO()
            wb.save(buf)
            _atomic_write_bytes(path, buf.getvalue())
            check = load_workbook(path, read_only=True).worksheets[0]
            for key, (r,) in rows.items():
                v = list(check.iter_rows(min_row=r, max_row=r, values_only=True))[0]
                if str(v[hdr["forecast_status"] - 1]).strip().lower() != "archived":
                    raise ScheduledChangeError(f"{change.change_id}: catalog verify failed for {key}")
            actions.append("catalog archived: " + ", ".join(changed))
    if change.transitions:
        path = base / TRANSITIONS_CSV
        raw = path.read_bytes()
        text = raw.decode("utf-8-sig")
        nl = "\r\n" if "\r\n" in text else "\n"
        have = files_state(base, ScheduledChange(change.change_id, change.effective_on, "", change.transitions))
        if not have["transitions_csv"]:
            existing = {(normalize_code(r["legacy_product_code"]), normalize_code(r["legacy_bu_code"]),
                         normalize_code(r["new_product_code"]), normalize_code(r["new_bu_code"]))
                        for r in csv.DictReader(io.StringIO(text))}
            add = []
            for t in change.transitions:
                if t.key not in existing:
                    add.append(",".join([t.legacy_product_code, t.legacy_bu_code, t.new_product_code, t.new_bu_code,
                                         t.relationship_type, f"{float(t.blend_weight):g}", "",
                                         f"{marker(change)} {t.notes or ''}".strip().replace(",", ";")]))
            body = text if text.endswith(("\n", "\r\n")) else text + nl
            out = body + nl.join(add) + nl
            bom = raw.startswith(b"\xef\xbb\xbf")
            _atomic_write_bytes(path, (b"\xef\xbb\xbf" if bom else b"") + out.encode("utf-8"))
            actions.append(f"transitions CSV: appended {len(add)} row(s)")
    if change.watchlist_swaps:
        path = base / WATCHLIST_YAML
        text = path.read_bytes().decode("utf-8")  # bytes: keep the file's own line endings
        new = text
        before = _watch_entries(text)
        for s in change.watchlist_swaps:
            if watchlist_swap_ok(before, s):
                continue
            old_key = (s.old_product_code.strip().upper(), s.bu_code.strip().upper())
            new_key = (s.new_product_code.strip().upper(), s.bu_code.strip().upper())
            olds = [e for e in before if _watch_key(e) == old_key]
            if len(olds) != 1 or any(_watch_key(e) == new_key for e in before):
                raise ScheduledChangeError(
                    f"{change.change_id}: watchlist swap {s.old_product_code}->{s.new_product_code} is ambiguous "
                    f"(legacy entries={len(olds)}, successor already listed="
                    f"{any(_watch_key(e) == new_key for e in before)}); edit the watch list by hand")
            pat = _watch_line_re(s.old_product_code, s.bu_code)
            if pat.search(new):
                # keep the legacy code as the spike screen's family reference (see forecast_spike_screen)
                repl = (r'\g<1>"' + s.new_product_code + r'"\g<2>'
                        + ' reference_codes: ["' + s.old_product_code + '"],')
                new, n = pat.subn(repl, new, count=1)
                if n != 1:
                    raise ScheduledChangeError(f"{change.change_id}: watchlist swap {s} matched {n}")
        if new != text:
            after = _watch_entries(new)  # must still parse
            for s in change.watchlist_swaps:
                if not watchlist_swap_ok(after, s):
                    raise ScheduledChangeError(f"{change.change_id}: watchlist swap {s} not verified after edit")
                prev = next((e for e in before if _watch_key(e) == (s.old_product_code.strip().upper(),
                                                                      s.bu_code.strip().upper())), None)
                succ = next(e for e in after if _watch_key(e) == (s.new_product_code.strip().upper(),
                                                                  s.bu_code.strip().upper()))
                if prev is not None:
                    for f in ("family", "planned_in", "unit_price_usd", "rank", "reason"):
                        if prev.get(f) != succ.get(f):
                            raise ScheduledChangeError(f"{change.change_id}: watchlist field {f} changed in swap {s}")
            if new.count("\n") != text.count("\n") or new.count("\r\n") != text.count("\r\n"):
                raise ScheduledChangeError(f"{change.change_id}: watchlist line structure would change")
            _atomic_write_bytes(path, new.encode("utf-8"))
            actions.append("watchlist: " + ", ".join(f"{s.old_product_code}->{s.new_product_code} ({s.bu_code})"
                                                     for s in change.watchlist_swaps))
    return actions


# --------------------------------------------------------------------------- orchestration
class _FileLock:
    """Cross-process lock file (O_EXCL). A lock older than LOCK_STALE_SECONDS is treated as abandoned."""

    def __init__(self, path: Path):
        self.path = path
        self.fd = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                self.fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self.fd, f"{os.getpid()} {datetime.now(timezone.utc).isoformat()}".encode())
                return self
            except FileExistsError:
                age = datetime.now().timestamp() - self.path.stat().st_mtime
                if age > LOCK_STALE_SECONDS:
                    self.path.unlink(missing_ok=True)
                    continue
                raise ScheduledChangeError(f"another scheduled-change apply holds {self.path} (age {age:.0f}s)")  # noqa: B904
        raise ScheduledChangeError(f"could not take {self.path}")

    def __exit__(self, *exc):
        if self.fd is None:
            return  # never acquired: the lock belongs to someone else, leave it alone
        os.close(self.fd)
        self.fd = None
        self.path.unlink(missing_ok=True)


def due_changes(base: Path, *, config_path: Optional[Path] = None,
                today: Optional[date] = None) -> List[ScheduledChange]:
    """Changes whose effective date has arrived (America/New_York). Pure config read: no DB, no files."""
    today = today or today_eastern()
    return [ch for ch in load_changes(config_path or base / DEFAULT_CONFIG) if ch.is_due(today)]


def catalog_reload_guard(conn, base: Path, *, config_path: Optional[Path] = None,
                         today: Optional[date] = None) -> set:
    """(group_key, bu) pairs a catalog loader must keep ARCHIVED, from DURABLE application state.

    * change applied (its etl_load_audit record exists): its archive keys are forced archived, so a
      stale workbook can never reactivate e.g. 224/225 after the cutover;
    * change due but NOT applied (e.g. a held transition blocked it): the reload is REFUSED, so it can
      neither archive by date alone nor run ahead of the validated change;
    * change not due: nothing.
    """
    due = due_changes(base, config_path=config_path, today=today)
    out = set()
    if not due:
        return out                             # future changes are never read or enforced
    own = hasattr(conn, "cursor")          # a connection (own cursor) or a caller's cursor
    cur = conn.cursor() if own else conn
    try:
        for ch in due:
            rec = application_record(cur, ch)
            if rec is not None:
                out |= {(normalize_code(g), normalize_code(b)) for g, b in ch.archive}
            else:
                raise ScheduledChangeError(
                    f"scheduled change {ch.change_id} is due but not applied; a catalog reload now could "
                    "archive or reactivate its products outside the validated change. Run the production "
                    "pipeline (or apply_scheduled_changes --apply) first.")
    finally:
        if own:
            cur.close()
    return out


def applied_signature(conn, base: Path, *, config_path: Optional[Path] = None,
                      today: Optional[date] = None) -> List[dict]:
    """Immutable identity of every APPLIED (due) change: what a run's phase 1 captures and phases 2/3
    compare. ``conn`` may be a zero-arg factory; it is only called when a change is due."""
    due = due_changes(base, config_path=config_path, today=today)
    if not due:
        return []
    if not hasattr(conn, "cursor"):
        conn = conn()
    out = []
    cur = conn.cursor()
    try:
        for ch in due:
            rec = application_record(cur, ch)
            if rec is not None:
                out.append({"change_id": ch.change_id, "load_batch_id": rec["load_batch_id"],
                            "spec_hash": rec["spec_hash"]})
    finally:
        cur.close()
    return sorted(out, key=lambda r: r["change_id"])


def run_scheduled_changes(
    base: Path,
    conn_factory: Callable[[], object],
    *,
    config_path: Optional[Path] = None,
    today: Optional[date] = None,
    mode: str = "check",            # check | apply | rehearse
    file_base: Optional[Path] = None,
) -> List[ChangeReport]:
    """Check / apply / rehearse every scheduled change.

    ``apply`` is for production-target runs only (the caller decides). ``rehearse`` performs the DB
    statements inside a transaction that is rolled back and edits the files under ``file_base``
    (a scratch copy), so nothing shared changes. apply/rehearse hold a lock file (and, on Postgres,
    a session advisory lock) for the whole reconciliation.
    """
    if mode not in {"check", "apply", "rehearse"}:
        raise ValueError(mode)
    if mode == "rehearse" and (file_base is None or Path(file_base).resolve() == Path(base).resolve()):
        raise ValueError("rehearse needs file_base pointing at a scratch copy, not the repo")
    changes = load_changes(config_path or base / DEFAULT_CONFIG)
    today = today or today_eastern()
    reports: List[ChangeReport] = []
    if not changes:
        return reports
    if mode != "rehearse" and not any(ch.is_due(today) for ch in changes):
        # nothing due: no connection, no lock, no DB or file reads (a pre-cutover run is unaffected)
        return [ChangeReport(ch.change_id, ch.effective_on.isoformat(), False, False, False) for ch in changes]
    fb = Path(file_base) if file_base else base
    lock = _FileLock(fb / LOCK_FILE) if mode != "check" else None
    conn = conn_factory()
    session_locked = False
    try:
        if lock is not None:
            lock.__enter__()
            if getattr(conn, "backend", "") == "postgres":
                cur = conn.cursor()
                cur.execute(f"SELECT pg_advisory_lock({ADVISORY_LOCK_KEY})")
                cur.close()
                conn.commit()
                session_locked = True
        for ch in changes:
            st = db_state(conn, ch)
            fs = files_state(fb, ch)
            rep = ChangeReport(ch.change_id, ch.effective_on.isoformat(), ch.is_due(today),
                               bool(st["applied"]), all(fs.values()), rehearsal=(mode == "rehearse"))
            if st["blocked"]:
                rep.actions.append(f"BLOCKED: existing transition row(s) held or mismatched: {st['blocked']}")
            if not rep.due:
                if st["applied"] and mode != "rehearse":
                    rep.actions.append("WARNING: already applied in the DB before its effective date")
                reports.append(rep)
                continue
            if mode == "check":
                reports.append(rep)
                continue
            if not st["applied"] or mode == "rehearse":
                rep.actions += apply_db(conn, ch, rehearse=(mode == "rehearse"))
            rep.actions += apply_files(fb, ch)
            if mode == "apply":
                after = db_state(conn, ch)
                if not after["applied"] or not all(files_state(fb, ch).values()):
                    raise ScheduledChangeError(f"{ch.change_id}: not fully applied after apply: {after}")
                if rep.actions:  # something changed now: log it once (the DB record is the authority)
                    _write_receipt(base, ch, rep)
            rep.applied = mode == "apply"
            reports.append(rep)
    finally:
        try:
            if session_locked:
                cur = conn.cursor()
                cur.execute(f"SELECT pg_advisory_unlock({ADVISORY_LOCK_KEY})")
                cur.close()
                conn.commit()
        except Exception:  # noqa: BLE001
            pass
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
        if lock is not None:
            lock.__exit__(None, None, None)
    return reports


def _write_receipt(base: Path, change: ScheduledChange, rep: ChangeReport) -> None:
    """Human-readable log of the run that made changes. Never overwritten; not used for decisions."""
    d = base / RECEIPT_DIR
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{change.change_id}.applied.json"
    if path.exists():
        path = d / f"{change.change_id}.applied.{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
    rec = rep.as_dict() | {"recorded_at_utc": datetime.now(timezone.utc).isoformat()}
    path.write_text(json.dumps(rec, indent=2), encoding="utf-8")


def unapplied_due(reports: Sequence[ChangeReport]) -> List[ChangeReport]:
    return [r for r in reports if r.due and not (r.db_applied_before and r.files_applied_before) and not r.applied]
