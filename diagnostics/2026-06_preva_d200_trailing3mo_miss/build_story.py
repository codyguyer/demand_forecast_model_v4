"""
Story-format renderer for the Preva D200 trailing-3-month investigation.

Restructures the dense `preva_d200_trailing3mo_investigation.html` into the
inverted-pyramid briefing (verdict, why, two hero charts, recommendation, then
collapsed evidence) using the shared story_common engine. DB-free: it reuses
the rendered report's inlined DATA and chart builders verbatim, so the numbers
stay byte-identical. Re-run after regenerating the production report.

Preva's miss is two-sided UNDER-shooting of a spring surge; the usable early
signal is the opportunity COUNT, not the (structurally thin) factored pipeline
volume — so the hero charts are the trajectory and the open/new-opps chart.

    python diagnostics/2026-06_preva_d200_trailing3mo_miss/build_story.py
"""
from __future__ import annotations

import sys
from pathlib import Path

DIAG_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(DIAG_DIR.parent))
import story_common  # noqa: E402

SRC = DIAG_DIR / "preva_d200_trailing3mo_investigation.html"
OUT = DIAG_DIR / "preva_d200_trailing3mo_story.html"

HERO_INTRO = (
    "<strong>Left:</strong> each estimator's forecast against what Preva actually shipped &mdash; "
    "the spring surge (Mar 513, Apr 479) ran above both the stats and marketing lines, twice. "
    "<strong>Right:</strong> the Salesforce opportunity count &mdash; new opportunities spiked to "
    "<strong>36</strong> in March against a 3&ndash;5 baseline, the early signal that flagged the turn "
    "before either forecast moved."
)

RECO = (
    "<strong>Preva isn't biased low &mdash; it's volatile, and both forecasters were slow to the spring "
    "surge.</strong> March and April shipped 513 and 479 against forecasts near 320&ndash;355; both "
    "estimators under-shot because they stayed anchored to the winter trough and the standing number barely "
    "moved as fresh actuals printed above it. The usable early signal was the <em>opportunity count</em> "
    "&mdash; new opps jumped to 36 in March (vs a 3&ndash;5 baseline) &mdash; not the factored pipeline "
    "volume, which is structurally too thin to anchor a 300&ndash;500-unit SKU. Three guardrails for the "
    "next few cycles: flag a SKU when two consecutive months print well above the live forecast; treat a "
    "new-opps spike &gt;3&times; the trailing baseline as a pull-up trigger; and revise the committed number "
    "in-cycle (both directions) when the latest actual contradicts it by &gt;15%."
    "<div style=\"margin-top:10px;font-size:13px;color:var(--muted);\">The full four-lever recommendation, "
    "the cycle-by-cycle timeline, and the pipeline signals are below &mdash; expand any section for the "
    "evidence.</div>"
)


def main() -> None:
    if not SRC.exists():
        raise SystemExit(f"Source report not found: {SRC}")
    story = story_common.build_story(
        SRC.read_text(encoding="utf-8"),
        out_title="Preva D200 - Mar-May 2026 - story briefing",
        nav=[("#headline", "Verdict"), ("#why", "Why"), ("#hero", "The two charts"),
             ("#reco", "What to do"), ("#ev-cumulative", "Cumulative"),
             ("#ev-signals", "Signals"), ("#ev-recs", "Recommendations")],
        verdict_section="headline",
        why_section="why",
        heroes=[
            ("chHistory", "Each side vs. actual &mdash; both under-shot the spring surge"),
            ("chSf", "The signal that flagged the turn &mdash; open &amp; new opportunities"),
        ],
        hero_intro=HERO_INTRO,
        reco_html=RECO,
        evidence=[
            ("bigpicture", "Big picture &mdash; the one-paragraph framing", ""),
            ("cumulative", "How big was the cumulative miss, and how did it accrue?",
             "cumulative running total + per-month committed vs actual"),
            ("trajectory", "How each forecaster set each month across its cycles", ""),
            ("timeline", "When each month locked, and what each forecaster could see", ""),
            ("signals", "What the Salesforce pipeline was saying",
             "pipeline value + pipeline-vs-actuals"),
            ("recs", "Full recommendations", "the four levers + caveats"),
        ],
        # #history was promoted into the hero (chHistory); repoint its beat-link.
        redirect_anchors={"#history": "#hero"},
    )
    OUT.write_text(story, encoding="utf-8")
    print(f"  wrote {OUT}  ({OUT.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
