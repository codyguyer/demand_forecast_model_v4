"""Publish data/raw/product_catalog_master.xlsx into dbo.dim_product_bu_attributes.

dim_product_bu_attributes in the ODS is the OFFICIAL product catalog that other teams
read (IT's Essbase -> ODS job, 2026-10). The prod sheet stays where we edit it; this
script keeps the ODS copy matching it. Scoped and additive:

* UPDATE changed fields on existing (product, BU) pairs, keeping the ODS casing;
* INSERT pairs that are only in the sheet;
* NEVER delete -- pairs only in the ODS are reported as advisories;
* products whose dated archive was applied (config/scheduled_changes.yaml) stay archived,
  and a change that is due but not applied blocks the write;
* marketing-only aliases listed in config/catalog_sync.yaml stay in sku_list.

Default is a read-only check that prints the plan. --apply writes it in one transaction
under the scheduled-change advisory lock, with an etl_load_audit record and a before-image
under outputs/catalog_sync/. Only the checkout named in config/catalog_sync.yaml
(authorized_publisher) may apply, because every copy points at the same shared table.

Exit codes: 0 ok (check, or applied), 2 refused / invalid sheet / blocked, 1 unexpected error.

    python -m scripts.sql.sync_product_catalog_to_sql            # check
    python -m scripts.sql.sync_product_catalog_to_sql --apply    # publish
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import subprocess
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd
import yaml

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from src.demand_forecast.discontinued import normalize_forecast_status  # noqa: E402

DEFAULT_SHEET = BASE / "data" / "raw" / "product_catalog_master.xlsx"
DEFAULT_CONFIG = BASE / "config" / "catalog_sync.yaml"
SHEET_NAME = "product_catalog_master"
OUT_DIR = BASE / "outputs" / "catalog_sync"
SOURCE_LABEL = "product_catalog_master.xlsx (catalog_sync)"

BU_NAMES = {"D100": "Medical", "D200": "Dental", "D300": "Animal Health"}
SF_MODES = {"dollars", "quantity"}
REQUIRED_COLUMNS = ["group_key", "business_unit_code", "product_family", "marketing_manager",
                    "salesforce_feature_mode", "sku_list", "forecast_status"]
FIELDS = ["sku_list", "product_family", "marketing_manager", "salesforce_feature_mode", "forecast_status"]
LOWER_FIELDS = {"salesforce_feature_mode", "forecast_status"}


class CatalogSyncError(RuntimeError):
    """Invalid input or a refused write. Nothing was written."""


Key = Tuple[str, str]  # (lower(product_code), BU)


@dataclass
class Plan:
    updates: List[dict] = field(default_factory=list)   # {code, bu, changes: {field: (old, new)}}
    inserts: List[dict] = field(default_factory=list)   # full row dicts
    advisories: List[str] = field(default_factory=list)

    @property
    def n_changes(self) -> int:
        return len(self.updates) + len(self.inserts)


# ----------------------------------------------------------------------------- normalize

def _text(value) -> str:
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return ""
    t = str(value).strip()
    return "" if t.lower() in {"nan", "none", "null"} else t


def _bu(value) -> str:
    t = _text(value)
    return "D200" if t.lower() == "division" else t.upper()


def _key(code, bu) -> Key:
    return (_text(code).lower(), _bu(bu))


def _tokens(sku_list) -> set:
    return {t.strip().upper() for t in _text(sku_list).split("|") if t.strip()}


def load_config(path: Path = DEFAULT_CONFIG) -> dict:
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    preserve: Dict[Key, List[str]] = {}
    for entry in cfg.get("preserve_ods_tokens") or []:
        preserve[_key(entry["group_key"], entry["bu"])] = [str(t).strip() for t in entry["tokens"]]
    brake = cfg.get("brake") or {}
    return {
        "authorized_publisher": _text(cfg.get("authorized_publisher")),
        "excluded": {_text(g).lower() for g in cfg.get("excluded_group_keys") or []},
        "preserve": preserve,
        "max_changes": int(brake.get("max_changes", 25)),
        "min_key_overlap": float(brake.get("min_key_overlap", 0.9)),
    }


def normalize_sheet(raw: pd.DataFrame, excluded: set) -> Dict[Key, dict]:
    """Validated sheet rows, one per (product, BU). Raises CatalogSyncError on a bad sheet."""
    missing = [c for c in REQUIRED_COLUMNS if c not in raw.columns]
    if missing:
        raise CatalogSyncError(f"catalog sheet is missing required columns: {missing}")
    df = raw[REQUIRED_COLUMNS].copy()
    for c in REQUIRED_COLUMNS:
        df[c] = df[c].map(_text)
    df = df[(df["group_key"] != "") | (df["business_unit_code"] != "")]
    blank = df[(df["group_key"] == "") | (df["business_unit_code"] == "")]
    if not blank.empty:
        raise CatalogSyncError(f"catalog sheet has rows with a blank product or BU (sheet rows {list(blank.index + 2)})")
    df["business_unit_code"] = df["business_unit_code"].map(_bu)
    bad_bu = sorted(set(df["business_unit_code"]) - set(BU_NAMES))
    if bad_bu:
        raise CatalogSyncError(f"catalog sheet has unknown BUs: {bad_bu}")
    df["salesforce_feature_mode"] = df["salesforce_feature_mode"].str.lower()
    bad_mode = sorted(set(df["salesforce_feature_mode"]) - SF_MODES)
    if bad_mode:
        raise CatalogSyncError(f"catalog sheet has invalid salesforce_feature_mode values: {bad_mode} "
                               "(shifted columns?)")
    try:
        df["forecast_status"] = df["forecast_status"].map(normalize_forecast_status)
    except ValueError as ex:
        raise CatalogSyncError(f"catalog sheet: {ex}") from ex
    df = df[~df["group_key"].str.lower().isin(excluded)]
    out: Dict[Key, dict] = {}
    dups = set()
    for row in df.to_dict("records"):
        key = _key(row["group_key"], row["business_unit_code"])
        if key in out:
            dups.add(key)
        out[key] = row
    if dups:
        raise CatalogSyncError(f"catalog sheet has duplicate (product, BU) pairs: {sorted(dups)}")
    return out


def normalize_ods(rows: List[tuple]) -> Dict[Key, dict]:
    """ODS rows (product_code, bu_code, + FIELDS) keyed like the sheet."""
    out: Dict[Key, dict] = {}
    dups = set()
    for values in rows:
        row = dict(zip(["product_code", "bu_code", *FIELDS], values, strict=True))
        key = _key(row["product_code"], row["bu_code"])
        if key in out:
            dups.add(key)
        out[key] = row
    if dups:
        raise CatalogSyncError(f"dim_product_bu_attributes has duplicate (product, BU) pairs "
                               f"ignoring case: {sorted(dups)}; fix by hand before syncing")
    return out


# ----------------------------------------------------------------------------- plan

def _same(fld: str, ods_value, target: str) -> bool:
    if fld == "sku_list":
        return _tokens(ods_value) == _tokens(target)
    if fld in LOWER_FIELDS:
        return _text(ods_value).lower() == target.lower()
    return _text(ods_value) == target


def _target_sku_list(sheet_value: str, preserved: List[str]) -> str:
    have = _tokens(sheet_value)
    extra = [t for t in preserved if t.upper() not in have]
    return "|".join([t for t in [sheet_value] if t] + extra)


def build_plan(sheet: Dict[Key, dict], ods: Dict[Key, dict], cfg: dict, forced_archived: set,
               dim_product_casing: Optional[Dict[Key, str]] = None) -> Plan:
    """Pure: what the sync would change. ``forced_archived`` holds (UPPER code, UPPER BU) keys."""
    plan = Plan()
    dim_product_casing = dim_product_casing or {}
    for key in cfg["preserve"]:
        if key not in sheet:
            plan.advisories.append(f"preserve_ods_tokens names {key} but the sheet has no such pair")
    for key, row in sheet.items():
        target = {f: row[f] for f in FIELDS}
        if key in cfg["preserve"]:
            target["sku_list"] = _target_sku_list(target["sku_list"], cfg["preserve"][key])
        if (key[0].upper(), key[1]) in forced_archived and target["forecast_status"] != "archived":
            plan.advisories.append(f"{row['group_key']}/{key[1]} kept archived (scheduled change applied; "
                                   f"sheet says {target['forecast_status']!r})")
            target["forecast_status"] = "archived"
        if key in ods:
            cur = ods[key]
            changes = {f: (cur[f], target[f]) for f in FIELDS if not _same(f, cur[f], target[f])}
            if changes:
                plan.updates.append({"code": cur["product_code"], "bu": cur["bu_code"], "changes": changes})
        else:
            code = dim_product_casing.get(key, row["group_key"])
            plan.inserts.append({"code": code, "bu": key[1], "bu_name": BU_NAMES[key[1]], **target})
            if key not in dim_product_casing:
                plan.advisories.append(f"{code}/{key[1]} is new here but not in dim_product: "
                                       "finish onboarding (dim_product first) by hand")
    for key in sorted(set(ods) - set(sheet)):
        r = ods[key]
        if key[0] not in cfg["excluded"]:
            plan.advisories.append(f"{r['product_code']}/{r['bu_code']} is in the ODS but not the sheet (left as is)")
    return plan


def brake_reasons(plan: Plan, sheet: Dict[Key, dict], ods: Dict[Key, dict], cfg: dict) -> List[str]:
    reasons = []
    if plan.n_changes > cfg["max_changes"]:
        reasons.append(f"{plan.n_changes} changes exceeds the brake of {cfg['max_changes']}")
    ods_keys = {k for k in ods if k[0] not in cfg["excluded"]}
    if ods_keys:
        overlap = len(ods_keys & set(sheet)) / len(ods_keys)
        if overlap < cfg["min_key_overlap"]:
            reasons.append(f"only {overlap:.0%} of ODS pairs are in the sheet "
                           f"(brake {cfg['min_key_overlap']:.0%}): wrong or stale sheet?")
    return reasons


def describe(plan: Plan) -> List[str]:
    lines = []
    for u in plan.updates:
        for f, (old, new) in u["changes"].items():
            lines.append(f"  UPDATE {u['code']}/{u['bu']} {f}: {_text(old)!r} -> {new!r}")
    for i in plan.inserts:
        lines.append(f"  INSERT {i['code']}/{i['bu']} ({i['product_family']}, {i['forecast_status']})")
    lines += [f"  ADVISORY {a}" for a in plan.advisories]
    return lines


# ----------------------------------------------------------------------------- publisher

def _same_path(a: Path, b: Path) -> bool:
    return str(a.resolve()).lower() == str(b.resolve()).lower()


def publisher_refusal(base: Path, sheet_path: Path, authorized: str) -> Optional[str]:
    """Why this checkout may not write the shared table, or None.

    Every copy of the repo (v4_dev, worktrees, teammate replicas under C:/SalesOps) points
    at the same table, so only the one checkout named in config/catalog_sync.yaml may
    publish, and only its own data/raw/product_catalog_master.xlsx.
    """
    if not authorized:
        return "config/catalog_sync.yaml has no authorized_publisher"
    if not _same_path(base, Path(authorized)):
        return f"only {authorized} publishes the catalog (this checkout is {base.resolve()})"
    if not _same_path(sheet_path, base / "data" / "raw" / "product_catalog_master.xlsx"):
        return f"only that checkout's data/raw/product_catalog_master.xlsx is published (got {sheet_path})"
    return None


def _git_head(base: Path) -> str:
    try:
        out = subprocess.run(["git", "-C", str(base), "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=20)
        return out.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def _target_identity(conn) -> dict:
    from src.demand_forecast.sql.db import load_db_config
    backend = getattr(conn, "backend", "")
    cfg = load_db_config(None)
    if backend == "postgres":
        pg = cfg["postgres"]
        return {"backend": backend, "host": pg.get("host"), "dbname": pg.get("dbname"), "schema": pg.get("schema")}
    ss = cfg.get("sqlserver") or {}
    return {"backend": backend, "server": ss.get("server"), "database": ss.get("database")}


# ----------------------------------------------------------------------------- db

def fetch_ods(cur) -> Dict[Key, dict]:
    cur.execute("SELECT product_code, bu_code, sku_list, product_family, marketing_manager, "
                "salesforce_feature_mode, forecast_status FROM dbo.dim_product_bu_attributes")
    return normalize_ods([tuple(r) for r in cur.fetchall()])


def fetch_dim_product_casing(cur) -> Dict[Key, str]:
    cur.execute("SELECT product_code, business_unit_code FROM dbo.dim_product")
    return {_key(c, b): _text(c) for c, b in cur.fetchall()}


def _null(v: str):
    return v if v != "" else None


def write_plan(cur, plan: Plan, batch_id: str) -> None:
    for u in plan.updates:
        sets = ", ".join(f"{f} = ?" for f in u["changes"])
        cur.execute(
            f"UPDATE dbo.dim_product_bu_attributes SET {sets}, source_file = ?, load_batch_id = ?, "
            "load_dtm = SYSUTCDATETIME() WHERE product_code = ? AND bu_code = ?",
            *[_null(new) for _, new in u["changes"].values()], SOURCE_LABEL, batch_id, u["code"], u["bu"])
        if cur.rowcount != 1:
            raise CatalogSyncError(f"UPDATE {u['code']}/{u['bu']} touched {cur.rowcount} rows, expected 1")
    for i in plan.inserts:
        cur.execute(
            "INSERT INTO dbo.dim_product_bu_attributes (product_code, bu_code, bu_name, sku_list, product_family, "
            "marketing_manager, salesforce_feature_mode, forecast_status, source_file, load_batch_id, load_dtm) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, SYSUTCDATETIME())",
            i["code"], i["bu"], i["bu_name"], _null(i["sku_list"]), _null(i["product_family"]),
            _null(i["marketing_manager"]), i["salesforce_feature_mode"], i["forecast_status"],
            SOURCE_LABEL, batch_id)


def _before_image(ods: Dict[Key, dict], plan: Plan, manifest: dict) -> dict:
    touched = []
    for u in plan.updates:
        row = ods[_key(u["code"], u["bu"])]
        touched.append({c: row[c] for c in ["product_code", "bu_code", *FIELDS]})
    return {**manifest, "before_rows": touched, "inserted_keys": [[i["code"], i["bu"]] for i in plan.inserts]}


def apply_sync(conn, sheet: Dict[Key, dict], cfg: dict, manifest: dict, allow_large: bool) -> Tuple[str, Plan]:
    """Write the plan. Audit RUNNING is committed first so a FAILED status survives a rollback."""
    from src.demand_forecast.scheduled_changes import ADVISORY_LOCK_KEY, catalog_reload_guard

    batch_id = str(uuid.uuid4())
    cur = conn.cursor()
    cur.execute("INSERT INTO dbo.etl_load_audit (load_batch_id, load_status, initiated_by, source_manifest, notes) "
                "VALUES (?, 'RUNNING', SUSER_SNAME(), ?, ?)", batch_id, json.dumps(manifest), "catalog_sync")
    conn.commit()
    try:
        if getattr(conn, "backend", "") == "postgres":
            cur.execute(f"SELECT pg_advisory_xact_lock({ADVISORY_LOCK_KEY})")
        forced = catalog_reload_guard(cur, BASE)          # raises when a change is due but unapplied
        ods = fetch_ods(cur)                              # fresh read, under the lock
        plan = build_plan(sheet, ods, cfg, forced, fetch_dim_product_casing(cur))
        brakes = brake_reasons(plan, sheet, ods, cfg)
        if brakes and not allow_large:
            raise CatalogSyncError("brake: " + "; ".join(brakes) + " (re-run with --allow-large if intended)")
        final = {**manifest, "load_batch_id": batch_id, "updates": len(plan.updates),
                 "inserts": len(plan.inserts), "advisories": plan.advisories,
                 "brake_overridden": bool(brakes and allow_large)}
        if plan.n_changes:
            OUT_DIR.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            snap = OUT_DIR / f"{stamp}_{batch_id[:8]}_before.json"
            snap.write_text(json.dumps(_before_image(ods, plan, final), indent=2, default=str), encoding="utf-8")
            final["before_image"] = str(snap)
            write_plan(cur, plan, batch_id)
        cur.execute("UPDATE dbo.etl_load_audit SET load_finished_at_utc = SYSUTCDATETIME(), load_status = 'SUCCESS', "
                    "source_manifest = ? WHERE load_batch_id = ?", json.dumps(final, default=str), batch_id)
        conn.commit()
        return batch_id, plan
    except Exception as ex:
        conn.rollback()
        try:
            cur = conn.cursor()
            cur.execute("UPDATE dbo.etl_load_audit SET load_finished_at_utc = SYSUTCDATETIME(), load_status = 'FAILED', "
                        "error_message = ? WHERE load_batch_id = ?", str(ex)[:4000], batch_id)
            conn.commit()
        except Exception as audit_ex:
            print(f"[catalog-sync] WARN could not record FAILED audit for {batch_id}: {audit_ex}", file=sys.stderr)
        raise


# ----------------------------------------------------------------------------- main

def parse_args(argv=None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Publish product_catalog_master.xlsx into dbo.dim_product_bu_attributes "
                                             "(scoped; never deletes). Read-only check unless --apply.")
    ap.add_argument("--apply", action="store_true", help="Write the changes (prod repo only).")
    ap.add_argument("--allow-large", action="store_true",
                    help="Override the size/overlap brake only (never the validation or scheduled-change checks).")
    ap.add_argument("--catalog-file", default=str(DEFAULT_SHEET))
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    return ap.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    from src.demand_forecast.config import load_sql_defaults
    from src.demand_forecast.scheduled_changes import ScheduledChangeError, catalog_reload_guard
    from src.demand_forecast.sql import connect

    sheet_path = Path(args.catalog_file)
    sheet_bytes = sheet_path.read_bytes()   # read once: the audit hash is of exactly what was parsed
    try:
        cfg = load_config(Path(args.config))
        raw = pd.read_excel(io.BytesIO(sheet_bytes), sheet_name=SHEET_NAME)
        sheet = normalize_sheet(raw, cfg["excluded"])
    except CatalogSyncError as ex:
        print(f"[catalog-sync] REFUSED {ex}", file=sys.stderr)
        return 2

    if args.apply:
        refusal = publisher_refusal(BASE, sheet_path, cfg["authorized_publisher"])
        if refusal:
            print(f"[catalog-sync] REFUSED {refusal}", file=sys.stderr)
            return 2

    d = load_sql_defaults()
    conn = connect(d.server, d.database, d.driver)
    try:
        manifest = {"load_scope": "product_catalog_sync", "source_file": str(sheet_path.resolve()),
                    "source_sha256": hashlib.sha256(sheet_bytes).hexdigest(), "repo": str(BASE), "git_head": _git_head(BASE),
                    "target": _target_identity(conn), "sheet_rows": int(len(sheet))}
        if not args.apply:
            cur = conn.cursor()
            ods = fetch_ods(cur)
            try:
                forced = catalog_reload_guard(cur, BASE)
            except ScheduledChangeError as ex:
                print(f"[catalog-sync] BLOCKED (an --apply would refuse): {ex}")
                forced = set()
            plan = build_plan(sheet, ods, cfg, forced, fetch_dim_product_casing(cur))
            conn.rollback()
            for line in describe(plan):
                print(line)
            for reason in brake_reasons(plan, sheet, ods, cfg):
                print(f"[catalog-sync] BRAKE (an --apply would refuse): {reason}")
            status = "CHANGES" if plan.n_changes else "PASS"
            print(f"[catalog-sync] {status} check only: updates={len(plan.updates)} inserts={len(plan.inserts)} "
                  f"advisories={len(plan.advisories)} target={manifest['target']}")
            return 0
        try:
            batch_id, plan = apply_sync(conn, sheet, cfg, manifest, args.allow_large)
        except (CatalogSyncError, ScheduledChangeError) as ex:
            print(f"[catalog-sync] REFUSED {ex}", file=sys.stderr)
            return 2
        for line in describe(plan):
            print(line)
        status = "APPLIED" if plan.n_changes else "PASS"
        print(f"[catalog-sync] {status} updates={len(plan.updates)} inserts={len(plan.inserts)} "
              f"advisories={len(plan.advisories)} load_batch_id={batch_id}")
        return 0
    except CatalogSyncError as ex:
        print(f"[catalog-sync] REFUSED {ex}", file=sys.stderr)
        return 2
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
