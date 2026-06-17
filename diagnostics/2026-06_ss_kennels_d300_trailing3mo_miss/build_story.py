"""
Story-format renderer for the Stainless Steel Kennels D300 trailing-3-month
investigation.

Restructures the dense `ss_kennels_d300_trailing3mo_investigation.html` into the
inverted-pyramid briefing (verdict, why, two hero charts, recommendation, then
collapsed evidence) using the shared story_common engine. DB-free: it reuses the
rendered report's inlined DATA and chart builders verbatim, so the numbers stay
byte-identical. Re-run after regenerating the production report.

SS Kennels is the mirror of the marketing-driven cases: it is a STATS-model
artifact, 86% of the combined miss carried by one explosive May month. The two
hero charts are the dollar trajectory (the stats line exploding in May) and the
published curve that exposes the isolated-spike + twin-echo artifact.

    python diagnostics/2026-06_ss_kennels_d300_trailing3mo_miss/build_story.py
"""
from __future__ import annotations

import sys
from pathlib import Path

DIAG_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(DIAG_DIR.parent))
import story_common  # noqa: E402

SRC = DIAG_DIR / "ss_kennels_d300_trailing3mo_investigation.html"
OUT = DIAG_DIR / "ss_kennels_d300_trailing3mo_story.html"

HERO_INTRO = (
    "<strong>Left:</strong> each side's forecast against actual dollars shipped &mdash; the stats line "
    "tracks actuals until May, when it explodes to <strong>$1.3M</strong> against a <strong>$231K</strong> "
    "actual. <strong>Right:</strong> the full curve the May cycle published &mdash; one isolated spike at "
    "May with a twin echo at Feb-2027 and flat months between, the fingerprint of a blend artifact rather "
    "than a demand forecast."
)

RECO = (
    "<strong>This is a stats-model artifact, not a demand miss &mdash; and the fix is surgical.</strong> "
    "86% of the quarter's combined dollar miss is a single month: the May cycle published $1.3M for a May "
    "that shipped $231K (5.7&times;), with a twin $1.3M spike at Feb-2027 &mdash; the signature of an "
    "explosive SARIMA constituent winning the blend, not a demand readout (the publish-time candidate "
    "evaluation shows that constituent carrying a $1.7M bias). Three actions: apply the SARIMA "
    "order-override remedy used on the other isolated-spike SKUs and correct the published curve with a "
    "scoped single-SKU reload; add a pre-publish guard that flags any month exceeding ~2&times; the median "
    "of its neighbors; and, for marketing, anchor near-month revisions to the close-month factored pipeline "
    "&mdash; its May raise moved <em>away</em> from a falling pipeline that was already closer to the actual "
    "than either headline forecast."
    "<div style=\"margin-top:10px;font-size:13px;color:var(--muted);\">The month-by-month breakdown, the "
    "spike anatomy and candidate evaluation, the pipeline signals, and the full recommendations are below "
    "&mdash; expand any section for the evidence.</div>"
)


def main() -> None:
    if not SRC.exists():
        raise SystemExit(f"Source report not found: {SRC}")
    story = story_common.build_story(
        SRC.read_text(encoding="utf-8"),
        out_title="Stainless Steel Kennels D300 - Mar-May 2026 - story briefing",
        nav=[("#headline", "Verdict"), ("#why", "Why"), ("#hero", "The two charts"),
             ("#reco", "What to do"), ("#ev-bymonth", "By month"),
             ("#ev-anatomy", "Anatomy"), ("#ev-signals", "Signals"),
             ("#ev-recs", "Recommendations")],
        verdict_section="headline",
        why_section="why",
        heroes=[
            ("chHistory", "Each side vs. actual &mdash; the stats line explodes in May"),
            ("chCurve", "The May-cycle published curve &mdash; an isolated spike with a twin echo"),
        ],
        hero_intro=HERO_INTRO,
        reco_html=RECO,
        evidence=[
            ("bigpicture", "Big picture &mdash; the one-paragraph framing", ""),
            ("bymonth", "How the miss breaks down month by month", ""),
            ("trajectory", "How each target month's forecast moved across cycles", ""),
            ("anatomy", "Is the May spike a demand readout or a model artifact?",
             "publish-time candidate evaluation &mdash; the SARIMA constituent's $1.7M bias"),
            ("history", "Underlying history &amp; 2026 scoreboard",
             "published forecasts vs actuals"),
            ("signals", "What the Salesforce pipeline was saying",
             "open/new opps, pipeline value, pipeline-vs-actuals"),
            ("recs", "Full recommendations", "order-override remedy, spike guard, pipeline anchor"),
        ],
    )
    OUT.write_text(story, encoding="utf-8")
    print(f"  wrote {OUT}  ({OUT.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
