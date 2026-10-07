"""Check, rehearse or apply the dated catalog changes in config/scheduled_changes.yaml.

  --check     read-only status of every change (default)
  --rehearse  run the real DB statements inside a transaction that is ROLLED BACK, and edit the
              files in a scratch copy of the repo files (nothing shared changes); --today simulates a date
  --apply     production use only: apply every DUE change (called by run_full_pipeline_sql.py for
              prod-target runs). --today is refused here so a date can never be faked into prod.

Exit codes: 0 ok / nothing due, 3 a due change is NOT applied (check mode), 2 error.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from datetime import date
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from src.demand_forecast import scheduled_changes as sc  # noqa: E402
from src.demand_forecast.sql import connect  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--check", action="store_true")
    g.add_argument("--rehearse", action="store_true")
    g.add_argument("--apply", action="store_true")
    ap.add_argument("--today", help="YYYY-MM-DD; check/rehearse only")
    ap.add_argument("--config", type=Path, default=None)
    ap.add_argument("--state-json", type=Path, default=None,
                    help="also write the applied-change signature (change_id, load_batch_id, spec_hash) here; "
                         "run_v4 phase 1 captures it and phases 2/3 compare against it")
    args = ap.parse_args(argv)
    mode = "apply" if args.apply else "rehearse" if args.rehearse else "check"
    if args.today and mode == "apply":
        print("[SCHEDULED] FAIL --today is not allowed with --apply", flush=True)
        return 2
    today = date.fromisoformat(args.today) if args.today else None
    scratch = None
    try:
        if mode == "rehearse":
            scratch = Path(tempfile.mkdtemp(prefix="scheduled_rehearse_"))
            for rel in (sc.CATALOG_PATH, sc.TRANSITIONS_CSV, sc.WATCHLIST_YAML):
                (scratch / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(BASE / rel, scratch / rel)
        reports = sc.run_scheduled_changes(BASE, connect, config_path=args.config, today=today,
                                           mode=mode, file_base=scratch)
    except Exception as ex:  # noqa: BLE001
        print(f"[SCHEDULED] FAIL {type(ex).__name__}: {ex}", flush=True)
        return 2
    for r in reports:
        state = ("APPLIED" if (r.db_applied_before and r.files_applied_before) else
                 "applied now" if r.applied else "rehearsed (rolled back)" if r.rehearsal and r.due else
                 "DUE, NOT APPLIED" if r.due else "not due yet")
        print(f"[SCHEDULED] {r.change_id} effective {r.effective_on}: {state}", flush=True)
        for a in r.actions:
            print(f"[SCHEDULED]   - {a}", flush=True)
    if scratch:
        print(f"[SCHEDULED] rehearsal file edits left for inspection in {scratch}", flush=True)
    print("SCHEDULED_CHANGES_JSON=" + json.dumps([r.as_dict() for r in reports]), flush=True)
    if args.state_json:
        conns = []

        def _factory():
            conns.append(connect())
            return conns[-1]
        try:
            sig = sc.applied_signature(_factory, BASE, config_path=args.config, today=today)
        except Exception as ex:  # noqa: BLE001
            print(f"[SCHEDULED] FAIL could not read applied state: {type(ex).__name__}: {ex}", flush=True)
            return 2
        finally:
            for c in conns:
                c.close()
        args.state_json.parent.mkdir(parents=True, exist_ok=True)
        args.state_json.write_text(json.dumps({"applied": sig}, indent=2), encoding="utf-8")
        print(f"[SCHEDULED] applied-state signature written to {args.state_json}", flush=True)
    if mode == "check" and sc.unapplied_due(reports):
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
