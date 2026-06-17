"""
Story-variant renderer for the 626 D100 trailing-3-month investigation.

This is the prototype for the EXPERIMENTAL `sku-investigation-report_dev` skill:
the same investigation, retold as an inverted-pyramid briefing instead of a
lab-notebook. The production report (`626_d100_trailing3mo_investigation.html`)
front-loads ~10 sections and ~14 charts at equal weight and buries the
"read this if you only have 2 minutes" brief at section 9 of 10. This renderer
restructures that exact content so the first screen carries the whole story:

    LAYER 1 (the briefing, always visible)
      - Verdict        : the existing #headline panel (cumulative KPIs + table)
      - Why            : the existing #why 3-beat
      - Two hero charts : each-side-vs-actual + pipeline-vs-actual
      - What to do     : a tight recommendation block
    LAYER 2 (the evidence, collapsed <details>, nothing deleted)
      - every remaining production section, one per <details class="evidence">

Design choice — DB-free post-processor. Rather than re-pull from SQL, this
reads the already-rendered production HTML and rewrites only its <body>
structure (and injects a little CSS + JS). The inlined DATA payload, every
chart config, and every KPI populator are reused verbatim, so the numbers are
byte-identical to production and the build runs with no database. Re-run it
any time the production report is regenerated to re-apply the story layout.

Charts demoted into collapsed <details> are built eagerly by the reused
production script (binding to a 0x0 canvas) and then resized on first open —
the same pattern production already uses for its trend-context charts
(see `trendContextResize` in build_investigation.py). The two hero charts live
in Layer 1 (always visible) so they size correctly on load.

Run from anywhere (no DB, no args):
    python diagnostics/2026-06_626_d100_trailing3mo_miss/build_story.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

DIAG_DIR = Path(__file__).resolve().parent
SRC_HTML = DIAG_DIR / "626_d100_trailing3mo_investigation.html"
OUT_HTML = DIAG_DIR / "626_d100_trailing3mo_story.html"


# ---------------------------------------------------------------------------
# Injected CSS — the only visual additions over the inherited 225 design system:
# the collapsible "evidence" disclosure and the two-up hero-chart grid. Uses
# existing palette variables only (copy, don't invent).
# ---------------------------------------------------------------------------
EVIDENCE_CSS = """
  /* ---- STORY VARIANT ADDITIONS ---- */
  .story-rail { margin: 18px 0 6px; font: 700 11px/1 'Century Gothic','Segoe UI',Arial,sans-serif;
                letter-spacing: 2px; text-transform: uppercase; color: var(--muted); }
  .story-rail .bar { display:inline-block; width:26px; height:3px; border-radius:2px;
                     background: var(--sky); vertical-align: middle; margin-right: 8px; }
  .hero-charts { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; margin-top: 8px; }
  .hero-charts h3 { margin: 4px 0 8px; }
  @media (max-width: 980px) { .hero-charts { grid-template-columns: 1fr; } }

  details.evidence { background: var(--card); border: 1px solid var(--line);
    border-left: 4px solid var(--sky); border-radius: 14px; box-shadow: var(--shadow-sm);
    margin: 14px 0; padding: 0 22px; }
  details.evidence > summary { cursor: pointer; list-style: none; padding: 18px 0;
    font: 700 13px/1.2 'Century Gothic','Apple Gothic','URW Gothic','Segoe UI',Arial,sans-serif;
    letter-spacing: 1.4px; text-transform: uppercase; color: var(--navy);
    display: flex; align-items: center; gap: 12px; }
  details.evidence > summary::-webkit-details-marker { display: none; }
  details.evidence > summary::before { content: '\\25B8'; color: var(--sky);
    font-size: 12px; transition: transform .18s ease; flex: 0 0 auto; }
  details.evidence[open] > summary::before { transform: rotate(90deg); }
  details.evidence > summary .ev-sub { font-weight: 400; text-transform: none;
    letter-spacing: .2px; color: var(--muted); font-size: 12px; margin-left: 4px; }
  details.evidence > .details-body { padding: 2px 0 20px; }
  details.evidence > .details-body > section > .panel { box-shadow: none; padding-left: 0;
    padding-right: 0; }
"""


# ---------------------------------------------------------------------------
# Layer-1 building blocks
# ---------------------------------------------------------------------------
STORY_NAV = """  <nav>
    <a href="#headline">Verdict</a>
    <a href="#why">Why</a>
    <a href="#hero">The two charts</a>
    <a href="#reco">What to do</a>
    <a href="#ev-comparison">Comparison</a>
    <a href="#ev-signals">Signals</a>
    <a href="#ev-portfolio">Portfolio</a>
    <a href="#ev-headtohead">Head-to-head</a>
    <a href="#ev-brief">Brief</a>
  </nav>
"""

HERO_SECTION = """  <div class="story-rail"><span class="bar"></span>The two charts that tell it</div>
  <section id="hero">
    <div class="panel">
      <h2>Each side vs. actual, and whether the pipeline justified the number</h2>
      <p class="small"><strong>Left:</strong> each estimator's forecast against what 626 actually shipped across the trailing window &mdash; the stats line tracks the actuals, the marketing line rides above them. <strong>Right:</strong> the factored Salesforce pipeline by close month (faded&rarr;vivid = oldest&rarr;newest snapshot) against realized shipments (dark diamonds). If the bars sit below the diamonds, the pipeline did not support the level marketing committed.</p>
      <div class="hero-charts">
        <div>
          <h3>Each side vs. actual</h3>
          <div class="chart-wrap"><canvas id="chHeroTraj"></canvas></div>
        </div>
        <div>
          <h3>Pipeline vs. actual</h3>
          <div class="chart-wrap" style="height:380px;"><canvas id="chHeroPipeline"></canvas></div>
        </div>
      </div>
    </div>
  </section>
"""

RECO_SECTION = """  <div class="story-rail"><span class="bar"></span>What to do</div>
  <section id="reco">
    <div class="panel accent">
      <h2>What to do</h2>
      <div class="recommend">
        <strong>626 is a marketing over-commitment, not a model failure.</strong> Over Mar&ndash;May the stats baseline committed close to what 626 actually shipped, while marketing committed well above it &mdash; every month, and by a widening margin. The durable fix is narrow and specific: when the marketing number sits far above both the run-rate and the stats baseline with no event behind it, ease it toward the baseline or attach the reason (promo, capacity hold, large-deal timing) that justifies the lift.
        <div style="margin-top:10px;font-size:13px;color:var(--muted);">The cycle-by-cycle timeline, the leading signals, the portfolio context, the full marketing brief, and the stats head-to-head are all below &mdash; expand any section for the evidence.</div>
      </div>
    </div>
  </section>
"""


def _evidence(inner: str, ev_id: str, title: str, sub: str = "") -> str:
    sub_html = f' <span class="ev-sub">{sub}</span>' if sub else ""
    return (
        f'  <details class="evidence" id="{ev_id}">\n'
        f'    <summary>{title}{sub_html}</summary>\n'
        f'    <div class="details-body">\n{inner}\n    </div>\n'
        f'  </details>\n'
    )


# ---------------------------------------------------------------------------
# Appended script — two hero-chart builders (Layer 1, eager) + generic
# resize-on-open for every collapsed evidence chart + open-on-anchor-click.
# Reuses the page-global DATA from the production <script> (top-level `const`
# in a classic script is shared across classic scripts). Palette is redefined
# locally so the hero builders depend only on DATA.
# ---------------------------------------------------------------------------
STORY_SCRIPT = r"""
<script>
/* ===== STORY VARIANT: hero charts + progressive-disclosure plumbing ===== */
(function storyEnhance() {
  var C = { blue:'#0E2A47', lightBlue:'#4FB6E0', orange:'#FF8200', teal:'#00A499',
            ink:'#1a2230', muted:'#5b6b80' };
  var tip = { backgroundColor: C.blue, padding: 10, cornerRadius: 8,
              titleFont: { weight: 'bold', size: 13 }, bodyFont: { size: 12 }, displayColors: true };
  function mlabel(d) {
    var dt = new Date(d);
    return dt.toLocaleString('en-US', { month: 'short', year: '2-digit', timeZone: 'UTC' });
  }

  /* ---- HERO 1: each side vs actual (mirrors chTraj) ---- */
  (function heroTraj() {
    var el = document.getElementById('chHeroTraj');
    if (!el || typeof DATA === 'undefined' || !DATA.canonical) return;
    var can = DATA.canonical;
    var labels  = can.map(function (r) { return mlabel(r.month_start); });
    var actuals = can.map(function (r) { return r.actuals == null ? null : Number(r.actuals); });
    var stats   = can.map(function (r) { return r.stats_qty == null ? null : Number(r.stats_qty); });
    var mkt     = can.map(function (r) { return r.marketing_qty == null ? null : Number(r.marketing_qty); });
    new Chart(el, {
      type: 'line',
      data: { labels: labels, datasets: [
        { label: 'Actuals', data: actuals, borderColor: C.blue, borderWidth: 3,
          pointRadius: 4, pointHoverRadius: 8, tension: 0.35, fill: false,
          pointBackgroundColor: C.blue, pointBorderColor: 'transparent' },
        { label: 'Stats (published)', data: stats, borderColor: C.lightBlue, borderWidth: 3,
          pointRadius: 4, pointHoverRadius: 8, tension: 0.35, fill: false, spanGaps: false,
          pointBackgroundColor: C.lightBlue, pointBorderColor: 'transparent' },
        { label: 'Marketing (latest)', data: mkt, borderColor: C.orange, borderWidth: 3,
          pointRadius: 4, pointHoverRadius: 8, tension: 0.35, fill: false, spanGaps: false,
          pointBackgroundColor: C.orange, pointBorderColor: 'transparent' }
      ] },
      options: {
        responsive: true, maintainAspectRatio: false,
        plugins: {
          legend: { display: true, position: 'bottom', labels: { usePointStyle: true, boxWidth: 10, font: { size: 11 } } },
          tooltip: Object.assign({}, tip, { callbacks: { label: function (c) {
            return ' ' + c.dataset.label + ': ' + (c.parsed.y == null ? 'n/a' : Math.round(c.parsed.y)); } } })
        },
        scales: {
          y: { grid: { color: 'rgba(91,107,128,.10)' }, title: { display: true, text: 'Units' },
               ticks: { callback: function (v) { return Math.round(v); } } },
          x: { grid: { display: false }, ticks: { autoSkip: true, maxTicksLimit: 14 } }
        },
        interaction: { mode: 'index', intersect: false },
        animation: { duration: 900, easing: 'easeOutQuart' }
      }
    });
  })();

  /* ---- HERO 2: pipeline vs actual (mirrors chSfPipelineVol) ---- */
  (function heroPipeline() {
    var el = document.getElementById('chHeroPipeline');
    if (!el || typeof DATA === 'undefined') return;
    var snaps = DATA.pipeline_fwd || [];
    var acts  = DATA.actuals_fwd || [];
    if (!snaps.length) return;
    var monthsSet = {};
    snaps.forEach(function (s) { s.points.forEach(function (p) { monthsSet[p.close_month] = 1; }); });
    acts.forEach(function (a) { monthsSet[a.month_start] = 1; });
    var xMonths = Object.keys(monthsSet).sort();
    var xLabels = xMonths.map(mlabel);
    function ramp(i, n, a) {
      if (n <= 1) return 'hsla(180,70%,42%,' + a + ')';
      var t = i / (n - 1);
      return 'hsla(180,' + (18 + 68 * t) + '%,' + (70 - 30 * t) + '%,' + a + ')';
    }
    var snapDs = snaps.map(function (s, i) {
      var data = xMonths.map(function () { return null; });
      s.points.forEach(function (p) { var j = xMonths.indexOf(p.close_month); if (j >= 0) data[j] = p.factored_qty; });
      return { type: 'bar', label: mlabel(s.snapshot_month) + ' snap', data: data,
               backgroundColor: ramp(i, snaps.length, 0.85), borderColor: ramp(i, snaps.length, 1.0),
               borderWidth: 1, borderRadius: 3, categoryPercentage: 0.78, barPercentage: 0.95, order: 2 };
    });
    var byMonth = {}; acts.forEach(function (a) { byMonth[a.month_start] = Number(a.actuals); });
    var actualsData = xMonths.map(function (m) { return (m in byMonth) ? byMonth[m] : null; });
    var actualsDs = { type: 'line', label: 'Actual shipments', data: actualsData,
      borderColor: C.ink, backgroundColor: C.ink, borderWidth: 2.5, tension: 0.0,
      pointRadius: 7, pointHoverRadius: 9, pointStyle: 'rectRot', pointBackgroundColor: C.ink,
      pointBorderColor: '#fff', pointBorderWidth: 2, spanGaps: true, fill: false, order: 1 };
    new Chart(el, {
      type: 'bar',
      data: { labels: xLabels, datasets: snapDs.concat([actualsDs]) },
      options: {
        responsive: true, maintainAspectRatio: false,
        plugins: {
          legend: { display: true, position: 'bottom', labels: { usePointStyle: true, boxWidth: 10, font: { size: 11 } } },
          tooltip: Object.assign({}, tip, { mode: 'index', intersect: false, callbacks: { label: function (c) {
            return ' ' + c.dataset.label + ': ' + (c.parsed.y == null ? '-' : Math.round(c.parsed.y).toLocaleString() + ' units'); } } })
        },
        scales: {
          y: { title: { display: true, text: 'Units (factored pipeline / actual shipped)' },
               grid: { color: 'rgba(91,107,128,.10)' }, beginAtZero: true,
               ticks: { callback: function (v) { return Math.round(v).toLocaleString(); } } },
          x: { title: { display: true, text: 'Close month' }, grid: { display: false },
               ticks: { autoSkip: false, font: { size: 11 } } }
        },
        animation: { duration: 900, easing: 'easeOutQuart' },
        interaction: { mode: 'index', intersect: false }
      }
    });
  })();

  /* ---- Resize charts inside an evidence <details> the first time it opens.
         Production builds every chart eagerly; charts in a closed <details>
         bind to a 0x0 canvas and need a resize once the section is visible. ---- */
  document.querySelectorAll('details.evidence').forEach(function (d) {
    var done = false;
    d.addEventListener('toggle', function () {
      if (!d.open || done) return;
      done = true;
      requestAnimationFrame(function () {
        d.querySelectorAll('canvas').forEach(function (cv) {
          var ch = (typeof Chart !== 'undefined' && Chart.getChart) ? Chart.getChart(cv) : null;
          if (ch) ch.resize();
        });
      });
    });
  });

  /* ---- Clicking any in-page anchor opens the evidence section it lands in
         (and any nested <details>), so briefing "see the evidence" links work. ---- */
  document.querySelectorAll('a[href^="#"]').forEach(function (a) {
    a.addEventListener('click', function () {
      var t = document.getElementById(a.getAttribute('href').slice(1));
      if (!t) return;
      var d = t.closest('details');
      while (d) { d.open = true; d = d.parentElement ? d.parentElement.closest('details') : null; }
    });
  });
})();
</script>
"""


def build_story_html(src_html: str) -> str:
    # 1) Inject the story CSS just before the close of the <style> block.
    if EVIDENCE_CSS.strip() not in src_html:
        src_html = src_html.replace("</style>", EVIDENCE_CSS + "</style>", 1)

    # 2) Grab the whole container body (everything inside the final
    #    <div class="container"> ... </div> that precedes the main <script>).
    m = re.search(r'<div class="container">(.*)</div>\s*(?=<script>)', src_html, re.DOTALL)
    if not m:
        raise SystemExit("Could not locate the <div class=\"container\"> body in the source HTML.")
    container = m.group(1)

    def grab(pattern: str, label: str) -> str:
        mm = re.search(pattern, container, re.DOTALL)
        if not mm:
            raise SystemExit(f"Could not extract block: {label}")
        return mm.group(0)

    header = grab(r'<header class="header">.*?</header>', "header")
    key_finding = '<div class="key-finding" id="keyFinding"></div>'

    sec = {}
    for sid in ["headline", "why", "timeline", "comparison", "snapshots",
                "signals", "portfolio", "headtohead", "brief", "deepdive"]:
        sec[sid] = grab(rf'<section id="{sid}">.*?</section>', f"section#{sid}")
    trend = grab(r'<details id="trend-context">.*?</details>', "details#trend-context")

    # 3) Reassemble: Layer 1 (briefing) then Layer 2 (collapsed evidence).
    layer1 = (
        '  <div class="story-rail"><span class="bar"></span>The verdict</div>\n'
        + sec["headline"] + "\n"
        + '  <div class="story-rail"><span class="bar"></span>Why it missed</div>\n'
        + sec["why"] + "\n"
        + HERO_SECTION
        + RECO_SECTION
    )

    layer2 = (
        '  <div class="story-rail"><span class="bar"></span>The evidence</div>\n'
        + _evidence(sec["comparison"], "ev-comparison",
                    "How big was the miss, and was it one-directional?",
                    "cumulative running total, per-month bias, per-month trajectories")
        + _evidence(sec["timeline"], "ev-timeline",
                    "Cycle by cycle &mdash; what was committed each month?",
                    "one beat per target month, Mar&rarr;May")
        + _evidence(sec["signals"], "ev-signals",
                    "What did the leading signals say?",
                    "Salesforce pipeline, pipeline-vs-actuals, bookings/shipments ratio")
        + _evidence(sec["portfolio"], "ev-portfolio",
                    "Was 626 a one-off, or systemic across the portfolio?",
                    "14 Med Tables SKUs, cumulative and month-by-month")
        + _evidence(sec["headtohead"], "ev-headtohead",
                    "Would the stats model have done better?",
                    "marketing vs stats on the 70-cell Med Tables panel")
        + _evidence(sec["snapshots"], "ev-snapshots",
                    "Reading the quarter &mdash; the narrative",
                    "cumulative and per-month interpretation")
        + _evidence(sec["brief"], "ev-brief",
                    "Marketing brief &mdash; the 2-minute read",
                    "what happened, what the model can and cannot see, what changes")
        + _evidence(sec["deepdive"] + "\n" + trend, "ev-deepdive",
                    "Deep dive &amp; 12-month context",
                    "units notes, SF mapping, dollar magnitude, trend context")
    )

    new_container = (
        '<div class="container">\n'
        + header + "\n"
        + STORY_NAV
        + key_finding + "\n\n"
        + layer1 + "\n"
        + layer2
        + "\n</div>\n"
    )

    out = src_html[:m.start()] + new_container + src_html[m.end():]

    # 4) Append the story script (hero charts + disclosure plumbing) after the
    #    production <script>, just before </body>.
    out = out.replace("</body>", STORY_SCRIPT + "\n</body>", 1)

    # 5) Retitle so the two files are easy to tell apart in browser tabs.
    out = out.replace(
        "<title>Midmark Forecast Investigation - SKU 626 - Mar-May 2026 cumulative</title>",
        "<title>SKU 626 - Mar-May 2026 - story briefing</title>", 1)
    return out


def main() -> None:
    if not SRC_HTML.exists():
        raise SystemExit(
            f"Source report not found: {SRC_HTML}\n"
            "Generate it first with: python diagnostics/2026-06_626_d100_trailing3mo_miss/build_investigation.py"
        )
    src = SRC_HTML.read_text(encoding="utf-8")
    story = build_story_html(src)
    OUT_HTML.write_text(story, encoding="utf-8")
    print(f"  wrote {OUT_HTML}  ({OUT_HTML.stat().st_size // 1024} KB)")
    # Quick self-checks mirroring the story lints.
    first_details = story.find("<details class=\"evidence\"")
    reco_pos = story.find('id="reco"')
    assert reco_pos != -1 and (first_details == -1 or reco_pos < first_details), \
        "LINT FAIL: recommendation must appear before the first evidence <details>."
    assert "chHeroTraj" in story and "chHeroPipeline" in story, "LINT FAIL: hero canvases missing."
    print("  story lints: recommendation-above-the-fold OK; hero charts present OK")


if __name__ == "__main__":
    main()
