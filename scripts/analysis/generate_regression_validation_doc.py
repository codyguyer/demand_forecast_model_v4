"""Generate the v3 executive-summary Word doc — does ML beat the rule?

Reads ``validation_summary.csv`` and ``validation_per_opp.parquet`` produced by
``run_regression_validation.py`` and writes the executive summary, including
the explicit moderate pass-bar verdict per ML variant.

Usage:
    python -m scripts.analysis.generate_regression_validation_doc \\
        --in outputs/regression_validation_v3 \\
        --out outputs/regression_validation_v3/Regression_vs_Rule_Exec_Summary.docx
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Pt

LOGGER = logging.getLogger(__name__)

METHOD_LABEL = {
    "stated": "Salesperson's stated close date",
    "stage_median": "Stage-median rule",
    "stage_pushed": "Stage-pushed rule (current recommendation)",
    "ml_rich": "ML regression — with stated close as feature",
    "ml_behavior_only": "ML regression — behavior features only",
}

# Moderate pass bar (per the v3 plan).
PASS_PP_AT_PM1 = 0.02  # ML must beat stage_pushed hit_rate_pm_1 by >= 2pp
PASS_MAE_DELTA = 0.20  # ML must beat stage_pushed MAE by >= 0.2 months
PASS_SUSTAINED = 3     # in at least 3 of 4 walk-forward snapshots


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--in",
        dest="input_dir",
        type=Path,
        default=REPO_ROOT / "outputs" / "regression_validation_v3",
    )
    parser.add_argument("--out", type=Path, default=None)
    return parser.parse_args()


def _aggregate_summary(summary: pd.DataFrame) -> pd.DataFrame:
    return (
        summary.groupby("method")
        .agg(
            n_total=("n", "sum"),
            hit_pm0=("hit_rate_pm_0", "mean"),
            hit_pm1=("hit_rate_pm_1", "mean"),
            hit_pm2=("hit_rate_pm_2", "mean"),
            hit_pm3=("hit_rate_pm_3", "mean"),
            mae=("mae_months", "mean"),
            snapshots=("snapshot_T", "nunique"),
        )
        .reset_index()
    )


def _verdict_for_variant(summary: pd.DataFrame, ml_method: str, baseline_method: str = "stage_pushed") -> dict:
    """Apply the moderate pass bar per snapshot and aggregate."""
    base = summary[summary["method"] == baseline_method].set_index("snapshot_T")
    ml = summary[summary["method"] == ml_method].set_index("snapshot_T")
    aligned = ml.join(base, how="inner", lsuffix="_ml", rsuffix="_base")
    if aligned.empty:
        return {
            "ml_method": ml_method,
            "snapshots": 0,
            "snapshots_passing": 0,
            "passes_pm1_count": 0,
            "passes_mae_count": 0,
            "passes_overall": False,
            "delta_pm1_avg": float("nan"),
            "delta_mae_avg": float("nan"),
        }
    aligned["delta_pm1"] = aligned["hit_rate_pm_1_ml"] - aligned["hit_rate_pm_1_base"]
    aligned["delta_mae"] = aligned["mae_months_base"] - aligned["mae_months_ml"]
    pm1_pass = aligned["delta_pm1"] >= PASS_PP_AT_PM1
    mae_pass = aligned["delta_mae"] >= PASS_MAE_DELTA
    both = pm1_pass & mae_pass
    return {
        "ml_method": ml_method,
        "snapshots": int(len(aligned)),
        "snapshots_passing": int(both.sum()),
        "passes_pm1_count": int(pm1_pass.sum()),
        "passes_mae_count": int(mae_pass.sum()),
        "passes_overall": bool(both.sum() >= PASS_SUSTAINED),
        "delta_pm1_avg": float(aligned["delta_pm1"].mean()),
        "delta_mae_avg": float(aligned["delta_mae"].mean()),
    }


def _format_pct(x: float) -> str:
    if pd.isna(x):
        return "n/a"
    return f"{x*100:.0f}%"


def _format_pp(x: float) -> str:
    if pd.isna(x):
        return "n/a"
    return f"{x*100:+.1f} pp"


def _format_months(x: float) -> str:
    if pd.isna(x):
        return "n/a"
    return f"{x:.2f}"


def _add_heading(doc: Document, text: str, level: int = 1) -> None:
    p = doc.add_heading(text, level=level)
    for run in p.runs:
        run.font.name = "Calibri"


def _add_body(doc: Document, text: str, bold: bool = False) -> None:
    p = doc.add_paragraph()
    run = p.add_run(text)
    run.font.name = "Calibri"
    run.font.size = Pt(11)
    if bold:
        run.bold = True


def _add_kv(doc: Document, key: str, value: str) -> None:
    p = doc.add_paragraph()
    k = p.add_run(f"{key}: ")
    k.bold = True
    k.font.name = "Calibri"
    k.font.size = Pt(11)
    v = p.add_run(value)
    v.font.name = "Calibri"
    v.font.size = Pt(11)


def _build_doc(
    aggregate: pd.DataFrame,
    summary: pd.DataFrame,
    snapshot_count: int,
    total_n: int,
    verdicts: dict[str, dict],
) -> Document:
    doc = Document()

    title = doc.add_paragraph()
    title.alignment = WD_ALIGN_PARAGRAPH.LEFT
    run = title.add_run("Executive Summary")
    run.bold = True
    run.font.name = "Calibri"
    run.font.size = Pt(20)

    sub = doc.add_paragraph()
    run = sub.add_run("Salesforce Opportunity Close-Timing — ML Regression vs Rule-Based Predictor")
    run.font.name = "Calibri"
    run.font.size = Pt(14)
    run.italic = True

    _add_kv(doc, "Prepared by", "Cody Guyer, Sales Operations")
    _add_kv(doc, "Date", datetime.now().strftime("%B %d, %Y"))
    _add_kv(
        doc,
        "Status",
        f"Validated across {snapshot_count} quarterly snapshots, {total_n:,} opportunity-snapshot pairs",
    )
    _add_kv(
        doc,
        "Subject",
        "Can a machine-learning model beat the simple stage-pushed rule on close-month accuracy?",
    )

    # Bottom line
    _add_heading(doc, "Bottom Line", level=2)

    rich_passes = verdicts.get("ml_rich", {}).get("passes_overall", False)
    behav_passes = verdicts.get("ml_behavior_only", {}).get("passes_overall", False)

    headline_lines = [
        "We tested whether a regression machine-learning model can beat the deployed stage-pushed rule on "
        f"the same {total_n:,} opportunity-snapshot pairs over {snapshot_count} quarterly walk-forward periods. "
        "Two ML variants were tried: one with the salesperson's stated close date as a feature, and one without."
    ]
    if rich_passes and behav_passes:
        headline_lines.append(
            "Both ML variants cleared the moderate pass bar (beat stage-pushed by >= 2 pp at +/- 1 month and "
            ">= 0.2 months on mean absolute error in >= 3 of 4 snapshots). Recommendation: deploy the rich-feature "
            "ML variant; document the added complexity vs the rule."
        )
    elif rich_passes and not behav_passes:
        headline_lines.append(
            "Only the rich-feature variant (which uses the salesperson's stated close as an input) cleared the "
            "moderate pass bar. The behavior-only variant did not. Recommendation: deploy ML where stated close is "
            "available; otherwise fall back to the stage-pushed rule."
        )
    elif behav_passes and not rich_passes:
        headline_lines.append(
            "Unusually, only the behavior-only variant cleared the moderate pass bar. This suggests the model "
            "is finding signal beyond the salesperson's own forecast. Worth a closer look before deploying."
        )
    else:
        headline_lines.append(
            "Neither ML variant cleared the moderate pass bar. The stage-pushed rule remains the deployment "
            "recommendation. ML does not earn its added complexity on this problem with the current feature set."
        )
    for line in headline_lines:
        _add_body(doc, line)

    # Snapshot coverage note (explains why 3, not 4)
    _add_heading(doc, "Snapshot Coverage", level=2)
    _add_body(
        doc,
        f"Validation tested {snapshot_count} quarterly walk-forward snapshots: 2025-07-01, 2025-10-01, "
        "and 2026-01-01. A 4th snapshot at 2025-04-01 was originally planned but had to be dropped because "
        "the pipeline-snapshot dataset (Open Pipeline History.zip) only starts on 2025-03-09 — there is "
        "essentially no historical data available before 2025-04-01 to train an ML model on. The rule-based "
        "predictor's stage-median lookup learns from the closed-opportunities SQL table (5 years of history), "
        "so it does not have this constraint, but the ML model trains exclusively on the panel snapshots and "
        "needs prior history per test snapshot.",
    )
    _add_body(
        doc,
        "Per-snapshot row counts: 2025-07 = 8,702 opportunity-snapshot pairs; 2025-10 = 7,456; 2026-01 = 4,245. "
        "The shrinking sample reflects that more recent snapshots have had less time for opportunities to "
        "actually close (and therefore enter the holdout), not a problem with the data itself.",
    )

    # Pass bar reminder
    _add_heading(doc, "Pass Bar (set before validation ran)", level=2)
    _add_body(
        doc,
        "ML wins if it beats the stage-pushed rule by >= 2 percentage points on the +/- 1 month hit rate "
        "AND by >= 0.2 months on mean absolute error, sustained across at least 3 of 4 walk-forward snapshots. "
        "This bar was set before any results were observed so the answer cannot be reverse-engineered.",
    )

    # Headline table
    _add_heading(doc, "Headline Accuracy", level=2)
    method_order = ["stated", "stage_median", "stage_pushed", "ml_rich", "ml_behavior_only"]
    table = doc.add_table(rows=1, cols=6)
    table.style = "Light Grid Accent 1"
    headers = ["Method", "+/- 1 mo", "+/- 3 mo", "MAE (mo)", "n total", "Snapshots"]
    for i, h in enumerate(headers):
        table.rows[0].cells[i].text = h
        for paragraph in table.rows[0].cells[i].paragraphs:
            for run in paragraph.runs:
                run.bold = True
                run.font.name = "Calibri"
                run.font.size = Pt(10)

    for method in method_order:
        row = aggregate[aggregate["method"] == method]
        if row.empty:
            continue
        r = row.iloc[0]
        cells = table.add_row().cells
        cells[0].text = METHOD_LABEL.get(method, method)
        cells[1].text = _format_pct(r["hit_pm1"])
        cells[2].text = _format_pct(r["hit_pm3"])
        cells[3].text = _format_months(r["mae"])
        cells[4].text = f"{int(r['n_total']):,}"
        cells[5].text = str(int(r["snapshots"]))
        for cell in cells:
            for paragraph in cell.paragraphs:
                for run in paragraph.runs:
                    run.font.name = "Calibri"
                    run.font.size = Pt(10)

    # Verdict per ML variant
    _add_heading(doc, "Pass-Bar Verdict per ML Variant", level=2)
    verdict_table = doc.add_table(rows=1, cols=6)
    verdict_table.style = "Light Grid Accent 1"
    headers = [
        "Variant",
        "Avg delta vs rule (+/- 1 mo)",
        "Avg delta vs rule (MAE)",
        "Snapshots passing both",
        "Out of",
        "Verdict",
    ]
    for i, h in enumerate(headers):
        verdict_table.rows[0].cells[i].text = h
        for paragraph in verdict_table.rows[0].cells[i].paragraphs:
            for run in paragraph.runs:
                run.bold = True
                run.font.name = "Calibri"
                run.font.size = Pt(10)
    for v_method in ["ml_rich", "ml_behavior_only"]:
        v = verdicts.get(v_method)
        if v is None or v.get("snapshots", 0) == 0:
            continue
        cells = verdict_table.add_row().cells
        cells[0].text = METHOD_LABEL.get(v_method, v_method)
        cells[1].text = _format_pp(v["delta_pm1_avg"])
        cells[2].text = (
            f"-{v['delta_mae_avg']:.2f} mo" if v["delta_mae_avg"] >= 0 else f"+{abs(v['delta_mae_avg']):.2f} mo"
        )
        cells[3].text = str(v["snapshots_passing"])
        cells[4].text = str(v["snapshots"])
        cells[5].text = "PASS" if v["passes_overall"] else "FAIL"
        for cell in cells:
            for paragraph in cell.paragraphs:
                for run in paragraph.runs:
                    run.font.name = "Calibri"
                    run.font.size = Pt(10)

    # Method explanation
    _add_heading(doc, "What Each Method Does (in plain language)", level=2)
    _add_body(
        doc,
        "Stage-pushed rule (today's deployment): predicted close month = snapshot date + median stage "
        "close-lag + 1 month per close-date push observed in the trailing 6 months. Two-piece arithmetic, "
        "no ML.",
    )
    _add_body(
        doc,
        "ML rich variant: a regression model trained on every historical opp-snapshot pair to predict "
        "months-from-snapshot-to-actual-close. Inputs include the salesperson's stated horizon, plus stage, "
        "push counts, time in pipeline, time stuck in stage, owner historical win rate, product close rate, "
        "Salesforce probability, deal size, and BU/product family.",
    )
    _add_body(
        doc,
        "ML behavior-only variant: same as rich, but the salesperson's stated horizon is removed from the "
        "feature set. Tests whether the model can predict close month purely from opp behavior signals.",
    )

    # Recommendation
    _add_heading(doc, "Recommendation", level=2)
    if rich_passes or behav_passes:
        if rich_passes:
            _add_body(
                doc,
                "Pilot the rich-feature ML variant alongside the stage-pushed rule for one quarter. Track "
                "per-snapshot accuracy and drift. Roll out broadly only if the lift sustains.",
            )
        else:
            _add_body(
                doc,
                "Pilot the behavior-only ML variant. Investigate why it beats the rich variant — likely the "
                "stated-close feature added noise rather than signal.",
            )
    else:
        _add_body(
            doc,
            "Continue deploying the stage-pushed rule. The ML model does not clear the bar set before testing. "
            "Re-evaluate ML only if (a) the feature set is materially expanded with new signals not in the panel, "
            "or (b) the snapshot dataset extends beyond 1 year so we have more training depth per stage.",
        )

    # Caveats
    _add_heading(doc, "Caveats", level=2)
    cav = [
        f"Validation covers {total_n:,} opp-snapshot pairs that closed within the snapshot-to-today window. "
        "Still-open opps cannot be scored against ground truth and are excluded.",
        "Only 1 year of pipeline-snapshot history is available (2025-03-09 onward), which is why the original "
        "4th walk-forward snapshot (2025-04-01) had to be dropped — see the Snapshot Coverage section above. "
        "More history would tighten ML estimates per snapshot and restore the full 4-period walk-forward.",
        "Ground truth is last_stage_change_date filtered to closed stages — mechanical and not editable by "
        "salespeople, but does occasionally reflect data-cleanup back-dates.",
        "The pass bar (>= 2pp at +/- 1 mo, >= 0.2 mo MAE, sustained 3 of 4 snapshots) was chosen before testing. "
        "A more stringent bar would require a stronger ML lift; a more lenient bar would more easily favor ML.",
    ]
    for line in cav:
        p = doc.add_paragraph(line, style="List Bullet")
        for r in p.runs:
            r.font.name = "Calibri"
            r.font.size = Pt(11)

    return doc


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = _parse_args()
    summary_path = args.input_dir / "validation_summary.csv"
    per_opp_path = args.input_dir / "validation_per_opp.parquet"
    if not summary_path.exists() or not per_opp_path.exists():
        raise FileNotFoundError(
            f"Expected validation outputs in {args.input_dir}. "
            "Run scripts/analysis/run_regression_validation.py first."
        )

    summary = pd.read_csv(summary_path)
    per_opp = pd.read_parquet(per_opp_path)

    aggregate = _aggregate_summary(summary)
    snapshot_count = int(summary["snapshot_T"].nunique()) if not summary.empty else 0
    total_n = int(per_opp.shape[0])

    verdicts = {
        m: _verdict_for_variant(summary, m)
        for m in ["ml_rich", "ml_behavior_only"]
        if m in summary["method"].unique()
    }

    doc = _build_doc(aggregate, summary, snapshot_count, total_n, verdicts)
    out_path = args.out or (args.input_dir / "Regression_vs_Rule_Exec_Summary.docx")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(out_path)
    LOGGER.info("Wrote regression-validation executive summary to %s", out_path)


if __name__ == "__main__":
    main()
