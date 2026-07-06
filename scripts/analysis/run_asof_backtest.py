"""Run one (variant, cutoff) as-of backtest cell, resumable per stage.

Each invocation runs the 3-stage forecast pipeline in EXCEL mode (no SQL reads
or writes) inside a disposable git worktree under %TEMP%, fed by a point-in-time
snapshot built with build_asof_snapshot.py. Stage completion is checkpointed to
outputs/backtests/<variant>/<cutoff>/state.json, so a killed run (e.g. laptop
shutdown) resumes from the next pending stage.

The worktree checks out committed code (default HEAD): commit experiment code
before launching an arm. Variant behavior is expressed through stage CLI flags
(--flags-stage1/2/3), keeping one codebase with feature-flag arms.

Example:
  python -m scripts.analysis.run_asof_backtest --cutoff 2025-05 --variant baseline
  python -m scripts.analysis.run_asof_backtest --cutoff 2025-05 --variant expA ^
      --flags-stage1 "--diff-policy adaptive"
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

BACKTESTS_ROOT = REPO_ROOT / "outputs" / "backtests"

STAGE_SPECS = {
    "1": {
        "name": "run_order_selector",
        "module": "scripts.forecast.run_order_selector",
        "artifacts": ["order_search_summary.xlsx", "order_search_summary.parquet"],
    },
    "2": {
        "name": "run_multi_sku_engine",
        "module": "scripts.forecast.run_multi_sku_engine",
        "artifacts": ["multi_sku_engine.xlsx"],
    },
    "3": {
        "name": "run_forecasts",
        "module": "scripts.forecast.run_forecasts",
        "artifacts": ["forecast_library.parquet"],
    },
}

# Artifacts that downstream stages read from data/processed inside the worktree.
PROCESSED_HANDOFFS = {
    "1": ["order_search_summary.xlsx"],
    "2": ["multi_sku_engine.xlsx"],
}


def _as_of_month(cutoff: str) -> str:
    return (pd.Period(str(cutoff), freq="M") + 1).strftime("%Y-%m")


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _head_sha(repo: Path, ref: str) -> str:
    return _git(repo, "rev-parse", ref)


def _warn_if_dirty(repo: Path) -> None:
    dirty = _git(repo, "status", "--porcelain", "--", "scripts", "src", "config")
    if dirty:
        print(
            "[WARN] Uncommitted changes in scripts/src/config will NOT be included "
            "in the backtest worktree (it checks out committed code only):"
        )
        for line in dirty.splitlines()[:15]:
            print(f"       {line}")


def _create_worktree(repo: Path, ref: str, label: str) -> Path:
    target = Path(tempfile.mkdtemp(prefix=f"asof_{label}_"))
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "--detach", str(target), ref],
        check=True,
    )
    return target


def _remove_worktree(repo: Path, worktree: Path) -> None:
    # GIT_ASK_YESNO=false stops git's interactive "Deletion of directory
    # failed. Should I try again? (y/n)" retry loop on Windows file locks
    # (antivirus scanning the temp dir); the failure then falls through to
    # our own retried force-delete instead of hanging the run.
    env = dict(os.environ, GIT_ASK_YESNO="false")
    try:
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "remove", "--force", str(worktree)],
            check=True,
            env=env,
        )
    except subprocess.CalledProcessError:
        for attempt in range(3):
            shutil.rmtree(worktree, ignore_errors=True)
            if not worktree.exists():
                break
            time.sleep(2 * (attempt + 1))
        subprocess.run(["git", "-C", str(repo), "worktree", "prune"], check=False)
        if worktree.exists():
            print(f"[WARN] Could not fully delete {worktree}; left for manual cleanup (harmless).")


def _stage_snapshot_inputs(snapshot_dir: Path, worktree: Path) -> None:
    src_data = snapshot_dir / "data"
    if not src_data.exists():
        raise FileNotFoundError(
            f"Snapshot data dir missing: {src_data}. Run build_asof_snapshot first."
        )
    shutil.copytree(src_data, worktree / "data", dirs_exist_ok=True)


def _restore_handoffs(state: dict, cell_dir: Path, worktree: Path) -> None:
    """Copy completed stages' published artifacts into a fresh worktree's data/processed."""
    processed = worktree / "data" / "processed"
    processed.mkdir(parents=True, exist_ok=True)
    for stage_key, names in PROCESSED_HANDOFFS.items():
        if state["stages"].get(stage_key, {}).get("status") == "done":
            for name in names:
                saved = cell_dir / name
                if saved.exists():
                    shutil.copy2(saved, processed / name)


def _latest_stage_dir(worktree: Path, stage_name: str) -> Path:
    matches = sorted((worktree / "outputs").glob(f"*_{stage_name}"))
    if not matches:
        raise FileNotFoundError(f"No outputs found for stage {stage_name} in {worktree}")
    return matches[-1]


def _save_state(state_path: Path, state: dict) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _load_state(state_path: Path) -> Optional[dict]:
    if state_path.exists():
        return json.loads(state_path.read_text(encoding="utf-8"))
    return None


def _run_stage(
    worktree: Path,
    stage_key: str,
    as_of: str,
    common_flags: list[str],
    extra_flags: str,
    log_path: Path,
) -> float:
    spec = STAGE_SPECS[stage_key]
    cmd = [
        sys.executable,
        "-m",
        spec["module"],
        "--data-source",
        "excel",
        "--fallback-policy",
        "never",
        "--write-mode",
        "excel",
        "--as-of-month",
        as_of,
        *common_flags,
        *shlex.split(extra_flags or ""),
    ]
    print(f"[stage {stage_key}] {' '.join(cmd)}")
    t0 = time.perf_counter()
    with log_path.open("w", encoding="utf-8", errors="replace") as log_fh:
        log_fh.write(" ".join(cmd) + "\n\n")
        log_fh.flush()
        result = subprocess.run(cmd, cwd=worktree, stdout=log_fh, stderr=subprocess.STDOUT)
    elapsed = time.perf_counter() - t0
    if result.returncode != 0:
        raise RuntimeError(
            f"Stage {stage_key} ({spec['name']}) failed with exit {result.returncode}. "
            f"See {log_path}"
        )
    return elapsed


def _collect_artifacts(worktree: Path, stage_key: str, cell_dir: Path) -> dict:
    spec = STAGE_SPECS[stage_key]
    run_dir = _latest_stage_dir(worktree, spec["name"])
    copied = {}
    for name in spec["artifacts"]:
        src = run_dir / name
        if not src.exists():
            raise FileNotFoundError(f"Expected stage artifact missing: {src}")
        shutil.copy2(src, cell_dir / name)
        copied[name] = str(cell_dir / name)
    metrics_src = run_dir / "stage_metrics.json"
    if metrics_src.exists():
        target = cell_dir / f"stage{stage_key}_metrics.json"
        shutil.copy2(metrics_src, target)
        copied["stage_metrics.json"] = str(target)
    copied["_run_dir"] = run_dir.name
    return copied


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run one (variant, cutoff) as-of backtest cell.")
    parser.add_argument("--cutoff", required=True, help="Last training month YYYY-MM (inclusive).")
    parser.add_argument("--variant", required=True, help="Arm label, e.g. baseline / expA.")
    parser.add_argument("--stages", default="1,2,3", help="Comma list of stages to run (default 1,2,3).")
    parser.add_argument("--sku-pairs", default="", help="Optional Product:Division filter for canary runs.")
    parser.add_argument("--max-workers", type=int, default=None)
    parser.add_argument("--flags-stage1", default="", help="Extra CLI flags for run_order_selector.")
    parser.add_argument("--flags-stage2", default="", help="Extra CLI flags for run_multi_sku_engine.")
    parser.add_argument("--flags-stage3", default="", help="Extra CLI flags for run_forecasts.")
    parser.add_argument("--ref", default="HEAD", help="Git ref to check out in the worktree.")
    parser.add_argument("--snapshot-dir", default=None, help="Override snapshot directory.")
    parser.add_argument("--keep-worktree", action="store_true", help="Keep the worktree after completion.")
    parser.add_argument("--reset", action="store_true", help="Discard prior state and start the cell over.")
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    cutoff = str(args.cutoff)
    as_of = _as_of_month(cutoff)
    requested = [s.strip() for s in args.stages.split(",") if s.strip()]
    for s in requested:
        if s not in STAGE_SPECS:
            raise ValueError(f"Unknown stage '{s}' (expected 1, 2, 3).")

    snapshot_dir = (
        Path(args.snapshot_dir)
        if args.snapshot_dir
        else BACKTESTS_ROOT / "snapshots" / cutoff
    )
    cell_dir = BACKTESTS_ROOT / args.variant / cutoff
    cell_dir.mkdir(parents=True, exist_ok=True)
    state_path = cell_dir / "state.json"

    flags_by_stage = {"1": args.flags_stage1, "2": args.flags_stage2, "3": args.flags_stage3}
    sha = _head_sha(REPO_ROOT, args.ref)
    _warn_if_dirty(REPO_ROOT)

    state = None if args.reset else _load_state(state_path)
    if state is None:
        state = {
            "variant": args.variant,
            "cutoff": cutoff,
            "as_of_month": as_of,
            "ref": args.ref,
            "commit_sha": sha,
            "flags": flags_by_stage,
            "sku_pairs": args.sku_pairs,
            "worktree": None,
            "stages": {},
        }
    else:
        if state.get("commit_sha") != sha:
            print(
                f"[WARN] State was created at commit {state.get('commit_sha')}, current ref resolves to {sha}. "
                "Completed stages are kept; pending stages run on the new commit."
            )
            state["commit_sha"] = sha
        if state.get("flags") != flags_by_stage:
            print("[WARN] Stage flags differ from the recorded state. Using the new flags for pending stages.")
            state["flags"] = flags_by_stage

    pending = [s for s in requested if state["stages"].get(s, {}).get("status") != "done"]
    if not pending:
        print(f"All requested stages already done for {args.variant}/{cutoff}. Nothing to do.")
        return 0

    worktree = Path(state["worktree"]) if state.get("worktree") else None
    if worktree is None or not worktree.exists():
        worktree = _create_worktree(REPO_ROOT, args.ref, f"{args.variant}_{cutoff}".replace("-", ""))
        state["worktree"] = str(worktree)
        _save_state(state_path, state)
        print(f"Created worktree: {worktree}")
    else:
        print(f"Reusing worktree: {worktree}")

    _stage_snapshot_inputs(snapshot_dir, worktree)
    _restore_handoffs(state, cell_dir, worktree)

    common_flags: list[str] = []
    if args.sku_pairs:
        common_flags += ["--sku-pairs", args.sku_pairs]
    if args.max_workers is not None:
        common_flags += ["--max-workers", str(args.max_workers)]

    for stage_key in pending:
        spec = STAGE_SPECS[stage_key]
        log_path = cell_dir / f"stage{stage_key}_{spec['name']}.log"
        print(f"\n=== {args.variant}/{cutoff} stage {stage_key} ({spec['name']}) ===")
        elapsed = _run_stage(
            worktree, stage_key, as_of, common_flags, state["flags"].get(stage_key, ""), log_path
        )
        artifacts = _collect_artifacts(worktree, stage_key, cell_dir)
        state["stages"][stage_key] = {
            "status": "done",
            "wall_seconds": round(elapsed, 1),
            "finished_utc": datetime.now(timezone.utc).isoformat(),
            "artifacts": artifacts,
        }
        _save_state(state_path, state)
        print(f"[stage {stage_key}] done in {elapsed:,.0f}s; artifacts -> {cell_dir}")

    all_done = all(state["stages"].get(s, {}).get("status") == "done" for s in ("1", "2", "3"))
    if all_done and not args.keep_worktree:
        _remove_worktree(REPO_ROOT, worktree)
        state["worktree"] = None
        _save_state(state_path, state)
        print("Worktree removed.")

    print(f"\nCell complete through requested stages. State: {state_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
