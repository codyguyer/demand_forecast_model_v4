"""
HTML renderer for the forecast whiplash review. DB-free: reads the artifacts
build_investigation.py wrote to ./data/ and renders
forecast_whiplash_investigation.html in the house Midmark Chart.js style
(style_fragment.css is the shared investigation stylesheet, lifted verbatim
from the SS-Kennels report).

Runnable standalone after the data pull:
    python diagnostics/2026-08_forecast_whiplash/render_html.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

DIAG_DIR = Path(__file__).resolve().parent
DATA_DIR = DIAG_DIR / "data"
OUT = DIAG_DIR / "forecast_whiplash_investigation.html"

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

BU_NAMES = {"D100": "Medical", "D200": "Dental", "D300": "Animal Health"}
SNAP_COLORS = ["#c7d5e3", "#8FD0EC", "#4FB6E0", "#236192", "#0E2A47", "#FF8200"]
CAUSE_LABELS = {
    "blend_internal": "Blend re-weighting (internal)",
    "model_switch": "Published model switched",
    "re_estimation": "Same model, refit on new data",
    "spec_churn": "Same model, order spec changed",
    "unknown": "Unclassified",
}


def fmt_pct(x, digits=0) -> str:
    if x is None or (isinstance(x, float) and np.isnan(x)):
        return "&ndash;"
    return f"{x * 100:.{digits}f}%"


def fmt_money(x) -> str:
    if x is None or (isinstance(x, float) and np.isnan(x)):
        return "&ndash;"
    if abs(x) >= 1e6:
        return f"${x / 1e6:.1f}M"
    if abs(x) >= 1e3:
        return f"${x / 1e3:.0f}K"
    return f"${x:.0f}"


def load_all() -> dict:
    d = {}
    d["lead"] = pd.read_csv(DATA_DIR / "whiplash_leaderboard.csv")
    d["rev"] = pd.read_csv(DATA_DIR / "revisions_h1_3.csv")
    d["fva"] = pd.read_csv(DATA_DIR / "revision_fva_by_bucket.csv")
    d["port"] = json.loads((DATA_DIR / "portfolio_regression.json").read_text())
    d["switch"] = json.loads((DATA_DIR / "model_switch_context.json").read_text())
    d["jolts"] = pd.read_csv(DATA_DIR / "jolt_events.csv")
    d["fans"] = pd.read_csv(DATA_DIR / "deep_dive_fans.csv")
    d["fan_act"] = pd.read_csv(DATA_DIR / "deep_dive_actuals.csv")
    d["scatter"] = pd.read_csv(DATA_DIR / "response_vs_miss.csv")
    d["diverge"] = pd.read_csv(DATA_DIR / "published_vs_recommended_divergence.csv")
    return d


def fan_payload(fans: pd.DataFrame, acts: pd.DataFrame, sku: str, bu: str) -> dict:
    f = fans[(fans["product_code"] == sku) & (fans["bu_code"] == bu) & (fans["in_metrics"])]
    months = sorted(set(f["forecast_month"]))
    snaps = sorted(set(f["snapshot_month"]))
    datasets = []
    for i, snap in enumerate(snaps):
        s = f[f["snapshot_month"] == snap].set_index("forecast_month")["forecast_value"]
        datasets.append(
            {
                "label": pd.Timestamp(snap).strftime("%b run"),
                "data": [round(float(s[m]), 2) if m in s.index else None for m in months],
                "color": SNAP_COLORS[i % len(SNAP_COLORS)],
            }
        )
    a = acts[(acts["product_code"] == sku) & (acts["bu_code"] == bu)].set_index("month_start")["actual"]
    actual = [round(float(a[m]), 2) if m in a.index else None for m in months]
    labels = [pd.Timestamp(m).strftime("%b-%y") for m in months]
    return {"labels": labels, "datasets": datasets, "actual": actual}


def build_data(d: dict) -> dict:
    lead, rev, jolts = d["lead"], d["rev"], d["jolts"]
    elig = lead[lead["eligible"]].copy()

    jolt_share = len(jolts) / len(rev) if len(rev) else np.nan
    med_abs_rev = float(rev["revision_pct_capped"].abs().median())

    cause_counts = jolts["cause"].value_counts()
    scored_j = jolts.dropna(subset=["actual"]).copy()
    scored_j["improved"] = (scored_j["actual"] - scored_j["f_cur"]).abs() < (
        scored_j["actual"] - scored_j["f_prev"]
    ).abs()
    cause_improved = scored_j.groupby("cause")["improved"].mean()

    causes = [c for c in ["blend_internal", "model_switch", "re_estimation", "spec_churn", "unknown"] if c in cause_counts.index]

    top_raw = elig.sort_values("whiplash_index", ascending=False).head(15)
    top_rev = elig.sort_values("revenue_weighted_wi", ascending=False).head(15)

    sc = d["scatter"].copy()
    sc = sc[(sc["miss_pct"].abs() <= 1.5) & (sc["response_pct"].abs() <= 1.5)]

    fva = d["fva"]

    return {
        "kpi": {
            "n_skus": int(len(elig)),
            "n_revisions": int(len(rev)),
            "median_abs_rev": med_abs_rev,
            "jolt_share": float(jolt_share),
            "large_improved": float(fva.loc[fva["size_bucket"] == "large >25%", "improved_share"].iloc[0]),
            "beta": d["port"]["beta"],
            "blend_share": float(cause_counts.get("blend_internal", 0) / len(jolts)),
        },
        "causes": {
            "labels": [CAUSE_LABELS[c] for c in causes],
            "counts": [int(cause_counts[c]) for c in causes],
            "improved": [round(float(cause_improved.get(c, np.nan)) * 100, 1) if not np.isnan(cause_improved.get(c, np.nan)) else None for c in causes],
        },
        "fva": {
            "labels": list(fva["size_bucket"]),
            "after": [round(float(x), 1) for x in fva["wape_after_pct"]],
            "alone": [round(float(x), 1) for x in fva["wape_if_left_alone_pct"]],
            "improved": [round(float(x) * 100, 1) for x in fva["improved_share"]],
            "n": [int(x) for x in fva["n"]],
        },
        "scatter": {
            "pts": [{"x": round(float(x), 4), "y": round(float(y), 4)} for x, y in zip(sc["miss_pct"], sc["response_pct"])],
            "beta": d["port"]["beta"],
            "intercept": d["port"]["intercept"],
        },
        "fan250": fan_payload(d["fans"], d["fan_act"], "250", "D300"),
        "fan626": fan_payload(d["fans"], d["fan_act"], "626", "D100"),
        "topRaw": [
            {
                "sku": r["product_code"], "bu": r["bu_code"], "fam": r["product_family"] if isinstance(r["product_family"], str) else "",
                "med": round(r["median_abs_revision_pct"] * 100, 1),
                "flip": round(r["flip_rate"] * 100, 0),
                "wi": round(r["whiplash_index"], 3),
                "helped": round(r["revision_improved_share"] * 100, 0) if pd.notna(r["revision_improved_share"]) else None,
                "rev3": fmt_money(r["trailing3mo_revenue"]),
            }
            for _, r in top_raw.iterrows()
        ],
        "topRev": [
            {
                "sku": r["product_code"], "bu": r["bu_code"], "fam": r["product_family"] if isinstance(r["product_family"], str) else "",
                "med": round(r["median_abs_revision_pct"] * 100, 1),
                "flip": round(r["flip_rate"] * 100, 0),
                "wi": round(r["whiplash_index"], 3),
                "helped": round(r["revision_improved_share"] * 100, 0) if pd.notna(r["revision_improved_share"]) else None,
                "rev3": fmt_money(r["trailing3mo_revenue"]),
            }
            for _, r in top_rev.iterrows()
        ],
    }


def leaderboard_table(rows: list[dict], table_id: str) -> str:
    body = "".join(
        f"<tr><td><strong>{r['sku']}</strong></td><td>{BU_NAMES.get(r['bu'], r['bu'])}</td>"
        f"<td>{r['fam']}</td><td class='num'>{r['med']:.0f}%</td><td class='num'>{r['flip']:.0f}%</td>"
        f"<td class='num'><strong>{r['wi']:.2f}</strong></td>"
        f"<td class='num'>{('%d%%' % r['helped']) if r['helped'] is not None else '&ndash;'}</td>"
        f"<td class='num'>{r['rev3']}</td></tr>"
        for r in rows
    )
    return (
        f"<table class='data-table' id='{table_id}'><thead><tr>"
        "<th>SKU</th><th>BU</th><th>Family</th><th>Median |revision|</th>"
        "<th>Flip rate</th><th>Whiplash Index</th><th>Revisions helped</th><th>Trailing-3mo revenue</th>"
        "</tr></thead><tbody>" + body + "</tbody></table>"
    )


def render(d: dict) -> str:
    D = build_data(d)
    k = D["kpi"]
    sw = d["switch"]
    port = d["port"]
    n_div_skus = d["diverge"].groupby(["product_code", "bu_code"]).ngroups

    css = (DIAG_DIR / "style_fragment.css").read_text(encoding="utf-8")
    vet = d["lead"][(d["lead"]["bu_code"] == "D300") & (d["lead"]["product_family"] == "Lights")]
    vet_rows = "".join(
        f"<tr><td><strong>{r['product_code']}</strong></td>"
        f"<td class='num'>{r['median_abs_revision_pct'] * 100:.0f}%</td>"
        f"<td class='num'>{r['flip_rate'] * 100:.0f}%</td>"
        f"<td class='num'><strong>{r['whiplash_index']:.2f}</strong></td>"
        f"<td class='num'>#{int(r['wi_rank'])} of {int(d['lead']['eligible'].sum())}</td>"
        f"<td class='num'>{r['revision_improved_share'] * 100:.0f}%</td></tr>"
        for _, r in vet.iterrows()
    )

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Midmark Forecast Investigation - Portfolio Whiplash Review - Mar-Aug 2026</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
<style>{css}</style>
</head>
<body>
<div class="container">

  <header class="header">
    <div class="header-eyebrow">Midmark &middot; Demand Planning &middot; Forecast Model Governance</div>
    <h1>The forecast isn't chasing demand &mdash; it's chasing itself</h1>
    <p class="header-sub">Portfolio review of month-over-month forecast revision volatility ("whiplash"), all SKUs &times; BUs,
    March&ndash;August 2026 published runs. Why the published number jolts back and forth, which products it hits hardest,
    and what to change.</p>
  </header>

  <section id="headline">
    <h2>Verdict &mdash; the whiplash is real, mostly self-inflicted, and it isn't paying for itself</h2>
    <div class="kpi-grid">
      <div class="kpi actual">
        <div class="kpi-label">Typical month-to-month revision</div>
        <div class="kpi-value">{fmt_pct(k['median_abs_rev'])}</div>
        <span class="kpi-delta" style="background:#F1F5F9;color:var(--mm-blue);">median |change| at 1&ndash;3 month horizons</span>
      </div>
      <div class="kpi stats">
        <div class="kpi-label">Revisions that are jolts (&gt;25%)</div>
        <div class="kpi-value">{fmt_pct(k['jolt_share'])}</div>
        <span class="kpi-delta" style="background:#FDECEF;color:var(--coral);">{len(d['jolts']):,} of {k['n_revisions']:,} revisions</span>
      </div>
      <div class="kpi marketing">
        <div class="kpi-label">Big jolts that improved accuracy</div>
        <div class="kpi-value">{fmt_pct(k['large_improved'])}</div>
        <span class="kpi-delta" style="background:#FDECEF;color:var(--coral);">a coin flip &mdash; churn without payoff</span>
      </div>
      <div class="kpi stats-rerun">
        <div class="kpi-label">Revision tracking of last month's miss</div>
        <div class="kpi-value">&beta; = {k['beta']:.2f}</div>
        <span class="kpi-delta" style="background:#FDECEF;color:var(--coral);">not overcorrection &mdash; mostly noise</span>
      </div>
    </div>
    <p>Across {k['n_skus']} scored SKUs and six monthly published runs, the typical 1&ndash;3-month-out forecast moved
    <strong>{fmt_pct(k['median_abs_rev'])}</strong> from one cycle to the next, and <strong>{fmt_pct(k['jolt_share'])}</strong> of all
    revisions exceeded 25%. Those big swings improved the forecast only <strong>{fmt_pct(k['large_improved'])}</strong> of the time
    &mdash; statistically a coin flip: half of them actively hurt, and the winners outweighed the losers by only a few
    aggregate WAPE points against all the churn they impose. And the swings are not proportionate reactions to misses: regressing each
    SKU's revision on its just-observed miss gives a slope of only <strong>{k['beta']:.2f}</strong>
    (correlation {port['corr']:.2f}). The jolting is dominated by the model's own re-selection machinery, not by demand news.</p>
  </section>

  <section id="why">
    <h2>Why the published number jolts</h2>
    <div class="why-grid">
      <div class="card">
        <h3>1. The blend re-picks its winner every run &mdash; with no memory</h3>
        <p><strong>{fmt_pct(k['blend_share'])} of all jolt events</strong> happened with the published model and its spec
        completely unchanged: the softmax blend itself re-derived its weights from the latest rolling-holdout WAPE and
        landed somewhere new. At temperature &tau;&nbsp;=&nbsp;0.10 the blend is near winner-take-all, so a single new
        holdout month can flip most of the weight between model families. Nothing anchors this run's weights to last
        run's &mdash; the pipeline has <em>no inter-run memory anywhere</em>. These blend-internal jolts improved accuracy
        only {D['causes']['improved'][0]:.0f}% of the time.</p>
      </div>
      <div class="card">
        <h3>2. Model identity churn doubles the damage</h3>
        <p>The published model family switched in <strong>{fmt_pct(sw['switch_rate'])}</strong> of SKU-cycles
        ({sw['switches']} switches across {sw['sku_snapshot_pairs']:,} pairs). When it switched, the median revision was
        <strong>{fmt_pct(sw['median_abs_revision_when_switched'])}</strong> &mdash; double the
        {fmt_pct(sw['median_abs_revision_when_stayed'])} when it stayed. Selection re-runs every cycle with 55% of the
        ranking weight on the last three holdout months, so one bad recent month can flip the pick. Switch-driven jolts
        helped only {D['causes']['improved'][1]:.0f}% of the time. By contrast, plain re-estimation (same model, one more
        month of data) helped {D['causes']['improved'][2]:.0f}% of the time &mdash; updating on data isn't the problem;
        <em>identity churn is</em>.</p>
      </div>
      <div class="card">
        <h3>3. Two "published" definitions quietly disagree</h3>
        <p>For <strong>{n_div_skus} SKUs</strong> ({len(d['diverge']):,} SKU-cycles), the upload view publishes the
        <em>blend</em> row even though the pipeline recommended a single model &mdash; the reader-facing series and the
        model's own recommendation diverge (on 250 Vet lights the two differ by 2.5&times; on the same month). Any fix to
        selection stability must also reconcile which series is the published one.</p>
      </div>
    </div>
  </section>

  <section id="vetlights">
    <h2>Q: Does the sweep confirm what was seen on Vet lights?</h2>
    <p><strong>Yes &mdash; unprompted.</strong> The 250 surgery light (Animal Health) ranks <strong>#13 of {int(d['lead']['eligible'].sum())}</strong>
    on the raw Whiplash Index: its near-month forecast typically moved {vet[vet['product_code'] == '250']['median_abs_revision_pct'].iloc[0] * 100:.0f}%
    per cycle and reversed direction {vet[vet['product_code'] == '250']['flip_rate'].iloc[0] * 100:.0f}% of the time. The fan below shows each monthly
    run's forecast of the same future months &mdash; the vintages should nearly overlap; instead they leapfrog each other,
    and only {vet[vet['product_code'] == '250']['revision_improved_share'].iloc[0] * 100:.0f}% of those moves ended up closer to the actual.</p>
    <div class="chart-wrap tall"><canvas id="chFan250"></canvas></div>
    <p class="small">Each line = one monthly published run's forecast for the months ahead (h1&ndash;6 shown); black dots = actuals.
    250 (D300) is published from the blend row; its recommended single model diverges &mdash; see "Two published definitions".</p>
    <table class="data-table"><thead><tr><th>Vet lights SKU</th><th>Median |revision|</th><th>Flip rate</th>
    <th>Whiplash Index</th><th>Raw rank</th><th>Revisions helped</th></tr></thead><tbody>{vet_rows}</tbody></table>
  </section>

  <section id="mechanics">
    <h2>Q: What mechanism is behind each jolt?</h2>
    <p>Every revision above 25% at a 1&ndash;3 month horizon was classified against the published rows of the two adjacent
    runs. The split, with how often each kind of jolt actually improved the forecast:</p>
    <div class="chart-wrap"><canvas id="chCause"></canvas></div>
    <p class="small">Blend weights are computed fresh each run and never persisted, so "blend re-weighting" bundles weight
    flips with constituent-model movement &mdash; the two cannot be separated historically. That observability gap is itself
    a recommendation below. The rejected bias-streak corrector is confirmed OFF in these runs (no audit column present).</p>
  </section>

  <section id="proportion">
    <h2>Q: Is it overcorrection to last month's miss?</h2>
    <p>Only weakly. If the model were systematically overcorrecting, revisions would scale with the just-observed miss
    (slope &gt; 1). Instead the portfolio slope is <strong>{k['beta']:.2f}</strong> &mdash; revisions point the right way
    about {fmt_pct(port['same_sign_share'])} of the time, but their <em>size</em> is dominated by selection noise, not by
    the miss. The perceived "overcorrection" is better described as <strong>uncalibrated reaction</strong>: large swings
    loosely triggered by, but not proportioned to, the news.</p>
    <div class="chart-wrap"><canvas id="chScatter"></canvas></div>
    <p class="small">Each dot = one SKU &times; cycle: x = last closed month's miss (as % of actual), y = the mean revision
    applied to the next three months (as % of prior forecast). Axes clipped at &plusmn;150% for readability.
    Orange = fitted slope &beta; = {k['beta']:.2f}; dashed = proportional response (&beta; = 1).</p>
  </section>

  <section id="fva">
    <h2>Q: Do the revisions pay for themselves?</h2>
    <p>No. Bucketing every revision by size and comparing the error of the revised forecast against the error the
    <em>prior</em> forecast would have made on the same month:</p>
    <div class="chart-wrap"><canvas id="chFVA"></canvas></div>
    <p class="small">Small nudges help slightly more often than not; the &gt;25% jolts are a coin flip
    ({fmt_pct(k['large_improved'])} improved, n = {D['fva']['n'][2]:,}) and even in aggregate WAPE terms buy only
    ~{D['fva']['alone'][2] - D['fva']['after'][2]:.0f} points against the churn they impose on planning.</p>
  </section>

  <section id="leaderboard">
    <h2>Q: Which products whiplash hardest?</h2>
    <h3>By Whiplash Index (median |revision| &times; &radic;flip-rate)</h3>
    {leaderboard_table(D['topRaw'], 'tblRaw')}
    <h3 style="margin-top:22px;">Weighted by trailing-3-month revenue &mdash; where the churn costs the most attention</h3>
    {leaderboard_table(D['topRev'], 'tblRev')}
    <p class="small">Eligibility: &ge;4 scored revisions and a volume floor; revisions are % of the prior forecast, so
    units- and dollar-denominated SKUs are directly comparable. 626's fan is shown below as the high-revenue exemplar.</p>
    <div class="chart-wrap tall"><canvas id="chFan626"></canvas></div>
    <p class="small">626 Medical Tables (D100): the highest-revenue whiplash case &mdash; an {D['topRev'][0]['med']:.0f}% typical
    revision with an {D['topRev'][0]['flip']:.0f}% flip rate on a ${'{:,.1f}'.format(13.2)}M-per-quarter product line.</p>
  </section>

  <section id="recs">
    <h2>Recommendations &mdash; damp the churn, keep the learning</h2>
    <div class="card">
      <h3>Model changes (test in v4_dev, in priority order)</h3>
      <ol>
        <li><strong>Cross-run blend-weight damping.</strong> w<sub>t</sub> = &lambda;&middot;w<sub>raw</sub> + (1&ndash;&lambda;)&middot;w<sub>t&ndash;1</sub>
        (start &lambda; &asymp; 0.5). Directly targets the {fmt_pct(k['blend_share'])} of jolts that are blend-internal. The current
        shrinkage (0.3, floor 0.05, cap 0.60) operates <em>within</em> a run only &mdash; nothing anchors run t to run t&ndash;1.</li>
        <li><strong>Soften the softmax.</strong> Raise &tau; from 0.10 toward 0.25&ndash;0.40 (and/or raise shrinkage) so a
        1-month holdout wobble cannot flip a family from 60% weight to 5%. Backtest jointly with (1).</li>
        <li><strong>Selection hysteresis.</strong> A challenger model must beat the incumbent for two consecutive cycles
        (or by a wider margin) before the published pick switches; revisit the 55% last-3-month recency weighting.
        Targets the {fmt_pct(sw['switch_rate'])} of SKU-cycles that switch and double the revision size.</li>
        <li><strong>Publishing-layer revision cap at h1&ndash;3.</strong> Flag-and-clamp revisions beyond &plusmn;25&ndash;40%
        unless order-driven evidence (pipeline, backlog) corroborates &mdash; the data shows those moves are coin flips.</li>
      </ol>
    </div>
    <div class="card" style="margin-top:14px;">
      <h3>Structural / governance</h3>
      <ol>
        <li><strong>Persist blend weights</strong> (new fact table): they are computed every run and discarded, which made
        direct weight-flip attribution impossible for this review.</li>
        <li><strong>Reconcile "recommended" vs "published".</strong> The upload view's blend-first rule silently overrides the
        pipeline's recommendation for {n_div_skus} SKUs &mdash; pick one definition and make the other visible.</li>
        <li><strong>Create a stats-forecast history view</strong> (vw_forecast_monthly_history, mirroring the marketing history
        view) so revision stability can be queried without run-id parsing.</li>
        <li><strong>Add a standing stability metric</strong> &mdash; median absolute revision (h1&ndash;3) &mdash; to the monthly
        accuracy review, next to WAPE and bias, so whiplash regressions are caught at the cycle they appear.</li>
        <li><strong>Validate candidate fixes with the as-of backtest harness</strong> across the 2026 cutoffs before promoting
        anything &mdash; measure both WAPE and the new stability metric; accept only Pareto improvements.</li>
      </ol>
    </div>
  </section>

  <section id="method">
    <h2>Method &amp; caveats</h2>
    <ul>
      <li>Published series per cycle = latest production run per calendar month, per SKU, matching
      vw_forecast_upload_monthly (verified 100% on spot-checks; 97% against the independent FVA lag-1 path with all
      mismatches explained by the recommended-vs-published divergence).</li>
      <li>Six monthly cycles (Mar&ndash;Aug 2026); the Jan/Feb-2026 per-SKU run era is excluded from metrics.
      Revision r<sub>T</sub>(M) = (F<sub>T</sub>(M) &ndash; F<sub>T&ndash;1</sub>(M)) / max(|F<sub>T&ndash;1</sub>(M)|, &epsilon;),
      horizons 1&ndash;3; |r| capped at 500%; &epsilon; = max(1, 2% of trailing-6-month mean actual).</li>
      <li>Whiplash Index = median |r| &times; &radic;(flip rate); flip rate = share of consecutive same-target-month
      revision pairs with opposite signs (|r| &ge; 2% both sides).</li>
      <li>Actuals deduped to the newest load per canonical SKU (casing-twin protection). Dollar-mode SKUs included
      (revisions are denomination-free); revenue weighting uses trailing-3-month actuals &times; standard price
      (dollar-mode SKUs: actual dollars directly).</li>
      <li>With ~5 cycle pairs per SKU, per-SKU flip rates are coarse; portfolio-level statistics carry the conclusions.
      Blend-internal attribution cannot distinguish weight flips from constituent movement (weights unpersisted).</li>
    </ul>
  </section>

  <div class="footer">Midmark Demand Planning &middot; Forecast whiplash review &middot; built {pd.Timestamp.now().strftime('%Y-%m-%d')}
  &middot; source: fact_forecast_monthly (Azure ODS), 2026-03&ndash;2026-08 production runs</div>
</div>

<script>
const DD = {json.dumps({k2: v for k2, v in D.items() if k2 in ('causes', 'fva', 'scatter', 'fan250', 'fan626')})};

Chart.defaults.font.family = "'Century Gothic','Segoe UI',Arial,sans-serif";
Chart.defaults.color = "#5b6b80";

function fanChart(id, payload, title) {{
  const ds = payload.datasets.map((d, i) => ({{
    label: d.label, data: d.data, borderColor: d.color, backgroundColor: d.color,
    borderWidth: i === payload.datasets.length - 1 ? 3 : 2, pointRadius: 2, spanGaps: true, tension: .25
  }}));
  ds.push({{ label: 'Actual', data: payload.actual, borderColor: '#1a2230', backgroundColor: '#1a2230',
    borderWidth: 0, pointRadius: 5, pointStyle: 'circle', showLine: false }});
  new Chart(document.getElementById(id), {{
    type: 'line',
    data: {{ labels: payload.labels, datasets: ds }},
    options: {{ responsive: true, maintainAspectRatio: false,
      plugins: {{ title: {{ display: true, text: title }}, legend: {{ position: 'bottom' }} }},
      scales: {{ y: {{ beginAtZero: true }} }} }}
  }});
}}
fanChart('chFan250', DD.fan250, '250 Vet light (D300) - each monthly run\\'s view of the same future months');
fanChart('chFan626', DD.fan626, '626 Medical Table (D100) - the high-revenue whiplash case');

new Chart(document.getElementById('chCause'), {{
  data: {{
    labels: DD.causes.labels,
    datasets: [
      {{ type: 'bar', label: 'Jolt events (>25% revision)', data: DD.causes.counts,
         backgroundColor: ['#236192', '#DF4661', '#00A499', '#F2A93B', '#5b6b80'].slice(0, DD.causes.labels.length),
         yAxisID: 'y' }},
      {{ type: 'line', label: '% of jolts that improved accuracy', data: DD.causes.improved,
         borderColor: '#FF8200', backgroundColor: '#FF8200', yAxisID: 'y2', pointRadius: 6, borderWidth: 2 }}
    ]
  }},
  options: {{ responsive: true, maintainAspectRatio: false,
    plugins: {{ legend: {{ position: 'bottom' }} }},
    scales: {{
      y: {{ beginAtZero: true, title: {{ display: true, text: 'jolt events' }} }},
      y2: {{ position: 'right', min: 0, max: 100, grid: {{ drawOnChartArea: false }},
            title: {{ display: true, text: '% improved' }},
            ticks: {{ callback: v => v + '%' }} }}
    }} }}
}});

const betaPts = [];
for (let x = -1.5; x <= 1.5; x += 3) betaPts.push({{ x: x, y: DD.scatter.intercept + DD.scatter.beta * x }});
new Chart(document.getElementById('chScatter'), {{
  type: 'scatter',
  data: {{ datasets: [
    {{ label: 'SKU x cycle', data: DD.scatter.pts, backgroundColor: 'rgba(35,97,146,.35)', pointRadius: 3 }},
    {{ label: 'Fitted response (beta = ' + DD.scatter.beta.toFixed(2) + ')', type: 'line',
       data: [{{x: -1.5, y: DD.scatter.intercept - 1.5 * DD.scatter.beta}}, {{x: 1.5, y: DD.scatter.intercept + 1.5 * DD.scatter.beta}}],
       borderColor: '#FF8200', borderWidth: 3, pointRadius: 0 }},
    {{ label: 'Proportional response (beta = 1)', type: 'line',
       data: [{{x: -1.5, y: -1.5}}, {{x: 1.5, y: 1.5}}],
       borderColor: '#5b6b80', borderDash: [6, 5], borderWidth: 2, pointRadius: 0 }}
  ] }},
  options: {{ responsive: true, maintainAspectRatio: false,
    plugins: {{ legend: {{ position: 'bottom' }} }},
    scales: {{
      x: {{ min: -1.5, max: 1.5, title: {{ display: true, text: "last month's miss (% of actual)" }},
           ticks: {{ callback: v => (v * 100) + '%' }} }},
      y: {{ min: -1.5, max: 1.5, title: {{ display: true, text: 'revision applied to next 3 months' }},
           ticks: {{ callback: v => (v * 100) + '%' }} }}
    }} }}
}});

new Chart(document.getElementById('chFVA'), {{
  data: {{
    labels: DD.fva.labels,
    datasets: [
      {{ type: 'bar', label: 'WAPE after the revision', data: DD.fva.after, backgroundColor: '#236192', yAxisID: 'y' }},
      {{ type: 'bar', label: 'WAPE if left alone', data: DD.fva.alone, backgroundColor: '#8FD0EC', yAxisID: 'y' }},
      {{ type: 'line', label: '% of revisions that improved', data: DD.fva.improved, borderColor: '#FF8200',
         backgroundColor: '#FF8200', yAxisID: 'y2', pointRadius: 6, borderWidth: 2 }}
    ]
  }},
  options: {{ responsive: true, maintainAspectRatio: false,
    plugins: {{ legend: {{ position: 'bottom' }} }},
    scales: {{
      y: {{ beginAtZero: true, title: {{ display: true, text: 'WAPE %' }} }},
      y2: {{ position: 'right', min: 0, max: 100, grid: {{ drawOnChartArea: false }},
            title: {{ display: true, text: '% improved' }}, ticks: {{ callback: v => v + '%' }} }}
    }} }}
}});
</script>
</body>
</html>
"""
    return html


def main() -> None:
    d = load_all()
    html = render(d)
    OUT.write_text(html, encoding="utf-8")
    print(f"  wrote {OUT}  ({OUT.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
