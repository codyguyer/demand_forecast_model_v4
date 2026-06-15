"""Seed a variant backtest cell from a donor cell's completed stage artifacts.

For arms whose flags only change a later stage (e.g. Exp B touches Stage 3
only), the earlier stages are identical to the donor (usually baseline), so
re-running them wastes ~an hour per cell. This copies the donor's completed
stage artifacts + state entries into a new variant cell; run_asof_backtest
then resumes the remaining stages with the arm's flags in a fresh worktree.

Example (Stage-3-only arm):
  python -m scripts.analysis.seed_variant_cell --donor baseline --variant expB_tau020 ^
      --cutoff 2025-05 --stages 1,2
  python -m scripts.analysis.run_asof_backtest --cutoff 2025-05 --variant expB_tau020 ^
      --stages 3 --flags-stage3 "--blend-tau 0.20"
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

BACKTESTS_ROOT = REPO_ROOT / "outputs" / "backtests"

STAGE_FILES = {
    "1": ["order_search_summary.xlsx", "order_search_summary.parquet",
          "stage1_metrics.json", "stage1_run_order_selector.log"],
    "2": ["multi_sku_engine.xlsx", "stage2_metrics.json", "stage2_run_multi_sku_engine.log"],
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--donor", required=True, help="Donor variant name, e.g. baseline.")
    parser.add_argument("--variant", required=True, help="New variant cell to create.")
    parser.add_argument("--cutoff", required=True, help="Cutoff YYYY-MM shared by both cells.")
    parser.add_argument(
        "--stages",
        default="1,2",
        help="Comma list of completed donor stages to copy (default 1,2).",
    )
    args = parser.parse_args()

    stages = [s.strip() for s in args.stages.split(",") if s.strip()]
    unknown = [s for s in stages if s not in STAGE_FILES]
    if unknown:
        raise ValueError(f"Can only seed stages {sorted(STAGE_FILES)} (got {unknown}).")

    donor_dir = BACKTESTS_ROOT / args.donor / args.cutoff
    donor_state_path = donor_dir / "state.json"
    if not donor_state_path.exists():
        raise FileNotFoundError(f"Donor state not found: {donor_state_path}")
    donor_state = json.loads(donor_state_path.read_text(encoding="utf-8"))

    target_dir = BACKTESTS_ROOT / args.variant / args.cutoff
    target_state_path = target_dir / "state.json"
    if target_state_path.exists():
        raise FileExistsError(
            f"{target_state_path} already exists; delete the cell first to re-seed."
        )
    target_dir.mkdir(parents=True, exist_ok=True)

    seeded_stages: dict = {}
    for stage in stages:
        donor_entry = donor_state.get("stages", {}).get(stage)
        if not donor_entry or donor_entry.get("status") != "done":
            raise RuntimeError(f"Donor stage {stage} is not done in {donor_state_path}.")
        copied_artifacts = {}
        for name in STAGE_FILES[stage]:
            src = donor_dir / name
            if not src.exists():
                continue
            shutil.copy2(src, target_dir / name)
            copied_artifacts[name] = str(target_dir / name)
        entry = dict(donor_entry)
        entry["artifacts"] = copied_artifacts
        entry["seeded_from"] = f"{args.donor}/{args.cutoff}"
        seeded_stages[stage] = entry

    state = {
        "variant": args.variant,
        "cutoff": donor_state["cutoff"],
        "as_of_month": donor_state["as_of_month"],
        "ref": donor_state.get("ref"),
        "commit_sha": donor_state.get("commit_sha"),
        "flags": donor_state.get("flags", {}),
        "sku_pairs": donor_state.get("sku_pairs", ""),
        "worktree": None,
        "stages": seeded_stages,
    }
    target_state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    print(f"Seeded {args.variant}/{args.cutoff} with donor stages {stages} from {args.donor}.")
    print(f"State: {target_state_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
