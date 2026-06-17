"""
story_common.py — shared engine for the `sku-investigation-report` story format.

Turns a dense, already-rendered SKU investigation HTML into the inverted-pyramid
briefing layout: a first-screen briefing (verdict, why, two hero charts,
recommendation) over collapsed `<details>` evidence sections. It is a DB-free
post-processor — it reads the rendered report, restructures only the <body>,
and reuses the report's inlined DATA + chart builders verbatim, so the numbers
stay byte-identical to production.

Mechanism — promote-existing-canvas. Rather than re-implement chart builders
(each report's are denomination- and schema-specific), the hero charts are the
report's OWN chart blocks, physically moved into Layer 1. The unchanged
production <script> finds each canvas by id wherever it now lives and renders
it; because the hero canvases sit in the always-visible Layer 1, they size on
load. Charts left inside collapsed evidence sections are resized on first open
(the same pattern production already uses for its trend-context charts).

A per-report `build_story.py` supplies a config and calls `build_story(...)`.
See the 626 / Preva / SS-Kennels build_story.py wrappers for examples.
"""
from __future__ import annotations

import re


# Injected CSS — only the collapsible "evidence" disclosure, the two-up hero
# grid, and the section rails. Uses existing 225 palette variables only.
EVIDENCE_CSS = """
  /* ---- STORY FORMAT ADDITIONS ---- */
  .story-rail { margin: 20px 0 6px; font: 700 11px/1 'Century Gothic','Segoe UI',Arial,sans-serif;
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
    display: flex; align-items: baseline; gap: 12px; }
  details.evidence > summary::-webkit-details-marker { display: none; }
  details.evidence > summary::before { content: '\\25B8'; color: var(--sky);
    font-size: 12px; transition: transform .18s ease; flex: 0 0 auto; align-self: center; }
  details.evidence[open] > summary::before { transform: rotate(90deg); }
  details.evidence > summary .ev-sub { font-weight: 400; text-transform: none;
    letter-spacing: .2px; color: var(--muted); font-size: 12px; }
  details.evidence > .details-body { padding: 2px 0 20px; }
  details.evidence > .details-body > section > .panel { box-shadow: none;
    padding-left: 0; padding-right: 0; }
"""


# Appended script: resize evidence charts on first open + open the evidence
# section an in-page anchor lands in. No hero builders — heroes are promoted
# existing canvases that the production script already builds.
STORY_SCRIPT = r"""
<script>
/* ===== STORY FORMAT: progressive-disclosure plumbing ===== */
(function storyDisclosure() {
  /* Resize charts inside an evidence <details> the first time it opens.
     Production builds every chart eagerly; a chart in a closed <details>
     binds to a 0x0 canvas and needs a resize once its section is visible. */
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

  /* Clicking any in-page anchor opens the evidence section it lands in (and any
     nested <details>), so the briefing's "see the evidence" links work. */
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


def _grab(container: str, pattern: str, label: str) -> str:
    m = re.search(pattern, container, re.DOTALL)
    if not m:
        raise SystemExit(f"story_common: could not extract {label}")
    return m.group(0)


def _promote_chart(container: str, canvas_id: str):
    """Remove a chart block from `container` and return (chartwrap_html, container).

    Extracts the `<div class="chart-wrap ...">…<canvas id=ID></canvas></div>`
    plus any immediately-preceding `<p class="small">` note and `<h3>`/`<h4>`
    sub-heading (so the source section is not left with a dangling heading).
    The hero re-wraps the chart-wrap with its own heading, so the extracted
    heading/note are simply removed. Section-level `<h2>` headings are never
    grabbed.
    """
    cw_pat = (r'<div class="chart-wrap[^"]*"[^>]*>\s*'
              r'<canvas id="%s"[^>]*>\s*</canvas>\s*</div>' % re.escape(canvas_id))
    m = re.search(cw_pat, container, re.DOTALL)
    if not m:
        raise SystemExit(f"story_common: hero canvas '{canvas_id}' not found")
    chartwrap = m.group(0)
    start, end = m.start(), m.end()

    # Extend the removal start backward over an element that sits IMMEDIATELY
    # before the chart (whitespace only between) — the nearest one, not the
    # first in the document. Grabs an adjacent note <p> then an adjacent
    # sub-heading <h3>/<h4> so the source section is not left with a dangling
    # heading. Section-level <h2> is never grabbed.
    def extend(tags):
        nonlocal start
        stripped = container[:start].rstrip()
        for tag in tags:
            if stripped.endswith(f"</{tag}>"):
                opens = list(re.finditer(rf"<{tag}(?:\s[^>]*)?>", stripped))
                if opens:
                    start = opens[-1].start()
                return

    extend(["p"])          # optional explanatory note directly above the chart
    extend(["h3", "h4"])   # optional sub-heading directly above (never h2)

    new_container = container[:start] + container[end:]
    # Normalize a `tall` hero chart to the default height for the 2-up grid.
    chartwrap = chartwrap.replace('class="chart-wrap tall"', 'class="chart-wrap"')
    return chartwrap, new_container


def _evidence(inner: str, ev_id: str, title: str, sub: str = "") -> str:
    sub_html = f' <span class="ev-sub">{sub}</span>' if sub else ""
    return (
        f'  <details class="evidence" id="{ev_id}">\n'
        f'    <summary>{title}{sub_html}</summary>\n'
        f'    <div class="details-body">\n{inner}\n    </div>\n'
        f'  </details>\n'
    )


def build_story(
    src_html: str,
    *,
    out_title: str,
    nav,                 # list of (href, label)
    verdict_section,     # section id used as the verdict (Layer 1)
    why_section,         # section id used as the "why" (Layer 1)
    heroes,              # list of (canvas_id, hero_heading) to promote, in order
    hero_intro,          # HTML for the hero panel's intro <p>
    reco_html,           # inner HTML for the Layer-1 recommendation block
    evidence,            # list of (section_id, summary_title, summary_sub) in order
    keep_key_finding=True,
    redirect_anchors=None,  # {"#old": "#new"} — repoint links to dropped/moved targets
) -> str:
    # 1) Inject story CSS.
    if EVIDENCE_CSS.strip() not in src_html:
        src_html = src_html.replace("</style>", EVIDENCE_CSS + "</style>", 1)

    # 2) Isolate the container body (everything inside the final
    #    <div class="container"> … </div> before the main <script>).
    m = re.search(r'<div class="container">(.*)</div>\s*(?=<script>)', src_html, re.DOTALL)
    if not m:
        raise SystemExit("story_common: could not locate <div class=\"container\"> body")
    container = m.group(1)

    header = _grab(container, r'<header class="header">.*?</header>', "header")
    kf = ""
    if keep_key_finding:
        kfm = re.search(r'<div class="key-finding"[^>]*>.*?</div>', container, re.DOTALL)
        if kfm:
            kf = kfm.group(0)

    # 3) Promote hero charts OUT of the container first, so the sections we
    #    extract next no longer contain them (keeps canvas ids unique).
    hero_cells = []
    for cid, heading in heroes:
        chartwrap, container = _promote_chart(container, cid)
        hero_cells.append(f'        <div>\n          <h3>{heading}</h3>\n'
                          f'          {chartwrap}\n        </div>')

    verdict_html = _grab(container, rf'<section id="{verdict_section}">.*?</section>',
                         f"verdict section #{verdict_section}")
    why_html = _grab(container, rf'<section id="{why_section}">.*?</section>',
                     f"why section #{why_section}")

    hero_section = (
        '  <div class="story-rail"><span class="bar"></span>The two charts that tell it</div>\n'
        '  <section id="hero">\n'
        '    <div class="panel">\n'
        f'      <p class="small">{hero_intro}</p>\n'
        '      <div class="hero-charts">\n'
        + "\n".join(hero_cells) + "\n"
        '      </div>\n'
        '    </div>\n'
        '  </section>\n'
    )

    reco_section = (
        '  <div class="story-rail"><span class="bar"></span>What to do</div>\n'
        '  <section id="reco">\n'
        '    <div class="panel accent">\n'
        '      <h2>What to do</h2>\n'
        f'      <div class="recommend">{reco_html}</div>\n'
        '    </div>\n'
        '  </section>\n'
    )

    layer1 = (
        '  <div class="story-rail"><span class="bar"></span>The verdict</div>\n'
        + verdict_html + "\n"
        + '  <div class="story-rail"><span class="bar"></span>Why it missed</div>\n'
        + why_html + "\n"
        + hero_section
        + reco_section
    )

    evidence_blocks = ['  <div class="story-rail"><span class="bar"></span>The evidence</div>\n']
    for sid, title, sub in evidence:
        inner = _grab(container, rf'<section id="{sid}">.*?</section>', f"evidence #{sid}")
        evidence_blocks.append(_evidence(inner, f"ev-{sid}", title, sub))
    layer2 = "".join(evidence_blocks)

    nav_html = "  <nav>\n" + "".join(
        f'    <a href="{href}">{label}</a>\n' for href, label in nav) + "  </nav>\n"

    new_container = (
        '<div class="container">\n'
        + header + "\n"
        + nav_html
        + (kf + "\n\n" if kf else "\n")
        + layer1 + "\n"
        + layer2
        + "\n</div>\n"
    )

    out = src_html[:m.start()] + new_container + src_html[m.end():]
    # Repoint anchors whose target section was dropped or whose chart moved to
    # the hero (e.g., a beat-link to #history when chHistory is now in #hero).
    for old, new in (redirect_anchors or {}).items():
        out = out.replace(f'href="{old}"', f'href="{new}"')
    out = out.replace("</body>", STORY_SCRIPT + "\n</body>", 1)
    out = re.sub(r"<title>.*?</title>", f"<title>{out_title}</title>", out, count=1, flags=re.DOTALL)

    _self_check(out)
    return out


def _self_check(html: str) -> None:
    """Mirror the story lints; fail loudly if the layout is wrong."""
    first_details = html.find('<details class="evidence"')
    reco_pos = html.find('id="reco"')
    if reco_pos == -1 or (first_details != -1 and reco_pos > first_details):
        raise SystemExit("STORY LINT FAIL: recommendation must precede the first evidence <details>.")
    # DOM tag balance (excluding <script>/<style> text).
    dom = re.sub(r"<script.*?</script>", "", html, flags=re.DOTALL)
    dom = re.sub(r"<style.*?</style>", "", dom, flags=re.DOTALL)
    for tag in ("details", "section"):
        o = len(re.findall(rf"<{tag}(?:\s[^>]*)?>", dom))
        c = dom.count(f"</{tag}>")
        if o != c:
            raise SystemExit(f"STORY LINT FAIL: unbalanced <{tag}> ({o} open / {c} close).")
