"""
Story-format renderer for the portfolio forecast whiplash review.

Restructures the dense `forecast_whiplash_investigation.html` into the
inverted-pyramid briefing (verdict, why, two hero charts, recommendation, then
collapsed evidence) via the shared story_common engine. DB-free; re-run after
regenerating the investigation report.

    python diagnostics/2026-08_forecast_whiplash/build_story.py
"""
from __future__ import annotations

import sys
from pathlib import Path

DIAG_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(DIAG_DIR.parent))
import story_common  # noqa: E402

SRC = DIAG_DIR / "forecast_whiplash_investigation.html"
OUT = DIAG_DIR / "forecast_whiplash_story.html"

HERO_INTRO = (
    "<strong>Left:</strong> the 250 Vet light &mdash; each line is one monthly run's forecast of the same "
    "future months. The vintages should nearly overlap; instead they leapfrog each other cycle after cycle "
    "(#13 whiplash of 203 SKUs, confirming the behavior flagged on Vet lights). <strong>Right:</strong> what "
    "drives every &gt;25% jolt portfolio-wide &mdash; 86% happen with the model and spec unchanged (the blend "
    "silently re-weighting), and the orange line shows each cause improved accuracy only about half the time."
)

RECO = (
    "<strong>The whiplash is machinery, not demand &mdash; and it isn't paying for itself.</strong> "
    "Across six monthly runs, 38% of near-month revisions exceeded 25%, those jolts improved accuracy only "
    "49% of the time (a coin flip), and revisions barely track the miss they supposedly react to "
    "(&beta;&nbsp;=&nbsp;0.10). 86% of jolts occur with the published model unchanged &mdash; the &tau;=0.10 "
    "near-winner-take-all blend re-derives its weights from scratch every run with no memory of the prior "
    "run. Recommended, in priority order: <em>(1)</em> cross-run blend-weight damping "
    "(w<sub>t</sub>&nbsp;=&nbsp;&lambda;w<sub>raw</sub>&nbsp;+&nbsp;(1&ndash;&lambda;)w<sub>t&ndash;1</sub>), "
    "<em>(2)</em> soften the softmax (&tau; 0.10 &rarr; 0.25&ndash;0.40), <em>(3)</em> two-cycle hysteresis "
    "before a published model switch, <em>(4)</em> a publishing-layer revision cap at h1&ndash;3 &mdash; plus "
    "persisting blend weights, reconciling the recommended-vs-published divergence (48 SKUs), and adding a "
    "standing revision-stability metric to the monthly accuracy review. Validate on the as-of backtest "
    "harness; accept only changes that hold WAPE while cutting revision volatility."
    "<div style=\"margin-top:10px;font-size:13px;color:var(--muted);\">The full leaderboards, the Vet lights "
    "family detail, the mechanism split, the miss-response analysis, and the method notes are below &mdash; "
    "expand any section for the evidence.</div>"
)


def main() -> None:
    if not SRC.exists():
        raise SystemExit(f"Source report not found: {SRC}")
    story = story_common.build_story(
        SRC.read_text(encoding="utf-8"),
        out_title="Forecast Whiplash Review - Mar-Aug 2026 - story briefing",
        nav=[("#headline", "Verdict"), ("#why", "Why"), ("#hero", "The two charts"),
             ("#reco", "What to do"), ("#ev-vetlights", "Vet lights"),
             ("#ev-mechanics", "Mechanisms"), ("#ev-proportion", "Miss response"),
             ("#ev-fva", "Did it help?"), ("#ev-leaderboard", "Leaderboards"),
             ("#ev-method", "Method")],
        verdict_section="headline",
        why_section="why",
        heroes=[
            ("chFan250", "250 Vet light &mdash; six monthly runs leapfrogging each other"),
            ("chCause", "What drives the jolts &mdash; and how rarely they help"),
        ],
        hero_intro=HERO_INTRO,
        reco_html=RECO,
        evidence=[
            ("vetlights", "Vet lights &mdash; the flagged family, confirmed unprompted",
             "family table and revision fan"),
            ("mechanics", "What mechanism is behind each jolt",
             "blend-internal vs model switch vs re-estimation"),
            ("proportion", "Is it overcorrection to last month's miss?",
             "revision-vs-miss scatter, beta = 0.10"),
            ("fva", "Do the revisions pay for themselves?",
             "improvement rate and WAPE by revision size"),
            ("leaderboard", "Which products whiplash hardest",
             "raw and revenue-weighted top 15, 626 fan"),
            ("recs", "Full recommendations",
             "model changes and structural/governance actions"),
            ("method", "Method &amp; caveats", "definitions, filters, verification"),
        ],
    )
    OUT.write_text(story, encoding="utf-8")
    print(f"  wrote {OUT}  ({OUT.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
