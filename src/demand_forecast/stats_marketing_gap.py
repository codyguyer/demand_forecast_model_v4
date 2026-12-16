"""Stats-vs-marketing gap review (flag only).

After a forecast run, list the products where the new stats forecast and the marketing
plan currently in force are far apart, so the cycle can ask "is the model off, or should
marketing readjust?". Requested by Cody 2026-12-14; marketing source = the ODS marketing
forecast (Marketing Forecast Data.xlsx -> vw_marketing_forecast_monthly_2026_history).

This is NOT a gate. It never holds the publish, never changes a forecast and reads
nothing itself: ``scripts/preflight/check_stats_marketing_gap.py`` loads the frames and
calls :func:`review`. The spike screen (forecast_spike_screen) is the run-over-run
check that can hold the publish; this compares against marketing instead.

Rules (constants below, printed on the review page):
* Each product is compared in the unit it is planned in: dollar-mode products
  (catalog ``salesforce_feature_mode = dollars``) stats dollars vs marketing
  ``forecast_dollars``; all others units vs ``forecast_quantity``.
* Windows: the next 3 forecast months, and the next 12 limited to the months marketing
  has a plan for (marketing usually covers only the current plan year). Coverage is per
  product: a month where the snapshot has plan rows for other products but none for this
  one is left out of this product's windows (listed under Coverage), never read as a
  marketing 0. An explicitly entered 0 is a plan and is compared.
* Dollar size of a unit gap = each month's unit gap x that month's marketing $/unit
  (marketing dollars / marketing units), else the window's average; with no marketing
  price at all the product is listed under "could not size" instead of being flagged.
* A window is flagged when |gap %| >= GAP_PCT and |gap $| >= the window's floor.
  Marketing 0 with stats > 0 counts as an unbounded gap.
* Track record (who has been closer lately) comes from fact_forecast_fva_monthly,
  lag 1, the last TRACK_MONTHS graded months.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Dict, Iterable, List, Optional, Tuple

import pandas as pd

STAGE_NAME = "stats_marketing_gap_review"
LOG_TAG = "[gap-review]"

GAP_PCT = 0.25
FLOOR_DOLLARS = {3: 25_000.0, 12: 50_000.0}
WINDOWS = (3, 12)
TRACK_MONTHS = 3
# Fewer graded months than this = no 'closer lately' call.
MIN_TRACK_MONTHS = 2

Key = Tuple[str, str]  # (UPPER product_code, bu_code)


def key_of(product: object, bu: object) -> Key:
    """Match key; BU 'DIVISION' folds to D200 like the marketing view and FVA (#210906)."""
    b = str(bu).strip().upper()
    return (str(product).strip().upper(), "D200" if b == "DIVISION" else b)


def month_start(value: object) -> date:
    ts = pd.Timestamp(value)
    return date(ts.year, ts.month, 1)


@dataclass
class WindowGap:
    window: int  # 3 or 12
    months: List[date]
    stats: float
    marketing: float
    gap: float  # stats - marketing, in the product's own unit
    gap_pct: Optional[float]  # None when marketing is 0
    gap_dollars: Optional[float]  # None when a unit product has no marketing price
    flagged: bool


@dataclass
class Finding:
    product_code: str
    bu_code: str
    measure: str  # 'units' | 'dollars'
    family: str
    windows: Dict[int, WindowGap]
    confidence_tier: Optional[str] = None
    track: Optional[str] = None
    lean: Optional[str] = None  # who has been closer: 'stats' | 'marketing' | None

    @property
    def flagged(self) -> bool:
        return any(w.flagged for w in self.windows.values())

    @property
    def sized(self) -> bool:
        return all(w.gap_dollars is not None for w in self.windows.values())

    def headline(self) -> WindowGap:
        """The window to talk about: the flagged one with the biggest dollar gap
        (else the biggest of all)."""
        pool = [w for w in self.windows.values() if w.flagged] or list(self.windows.values())
        return max(pool, key=lambda w: (abs(w.gap_dollars) if w.gap_dollars is not None else -1.0, w.window))

    def rank_value(self) -> float:
        vals = [abs(w.gap_dollars) for w in self.windows.values() if w.gap_dollars is not None]
        return max(vals) if vals else 0.0


@dataclass
class GapReport:
    run_id: str
    snapshot_month: Optional[date]
    forecast_months: List[date]
    covered_months: List[date]
    findings: List[Finding] = field(default_factory=list)
    unsized: List[Finding] = field(default_factory=list)
    names: Dict[Key, str] = field(default_factory=dict)
    stats_only: List[Key] = field(default_factory=list)
    marketing_only: List[Key] = field(default_factory=list)
    # Products with marketing rows for some covered months but not all: key -> missing months.
    partial_coverage: Dict[Key, List[date]] = field(default_factory=dict)
    compared: int = 0

    @property
    def flagged(self) -> List[Finding]:
        return [f for f in self.findings if f.flagged]

    @property
    def uncovered_months(self) -> List[date]:
        return [m for m in self.forecast_months if m not in set(self.covered_months)]

    def coverage_text(self) -> str:
        if not self.forecast_months:
            return "no forecast months"
        if not self.covered_months:
            return (f"no marketing plan for {self.forecast_months[0]:%b %Y}-{self.forecast_months[-1]:%b %Y}"
                    + (f" in the {self.snapshot_month:%b %Y} snapshot" if self.snapshot_month else " (no snapshot)"))
        return (f"marketing covers {len(self.covered_months)} of {len(self.forecast_months)} forecast months "
                f"({self.covered_months[0]:%b %Y}-{self.covered_months[-1]:%b %Y})")

    def summary_line(self, review_path: object = "") -> str:
        snap = f"{self.snapshot_month:%Y-%m}" if self.snapshot_month else "none"
        return (f"{LOG_TAG} SUMMARY run_id={self.run_id} flagged={len(self.flagged)} compared={self.compared} "
                f"snapshot={snap} covered_months={len(self.covered_months)}/{len(self.forecast_months)} "
                f"review={review_path}")


# --------------------------------------------------------------------------- core
def _window_months(forecast_months: List[date], covered: List[date], n: int) -> List[date]:
    cov = set(covered)
    if n == 3:
        first = forecast_months[:3]
        return first if first and all(m in cov for m in first) else []
    return [m for m in forecast_months[:n] if m in cov]


def _window_gap(
    n: int,
    months: List[date],
    stats: Dict[date, float],
    mkt_value: Dict[date, float],
    mkt_qty: Dict[date, float],
    mkt_dollars: Dict[date, float],
    measure: str,
) -> WindowGap:
    s = sum(stats.get(m, 0.0) for m in months)
    mk = sum(mkt_value.get(m, 0.0) for m in months)
    gap = s - mk
    pct = (gap / mk) if mk else None
    if measure == "dollars":
        gap_dollars: Optional[float] = gap
    else:
        q = sum(mkt_qty.get(m, 0.0) for m in months)
        d = sum(mkt_dollars.get(m, 0.0) for m in months)
        avg_price = d / q if q > 0 and d > 0 else None
        total, priced = 0.0, True
        for m in months:
            qm, dm = mkt_qty.get(m, 0.0), mkt_dollars.get(m, 0.0)
            price = dm / qm if qm > 0 and dm > 0 else avg_price
            month_gap = stats.get(m, 0.0) - mkt_value.get(m, 0.0)
            if price is None:
                if month_gap:
                    priced = False
                continue
            total += month_gap * price
        gap_dollars = total if priced else None
    big_pct = (abs(pct) >= GAP_PCT) if pct is not None else (s > 0)
    flagged = bool(gap_dollars is not None and big_pct and abs(gap_dollars) >= FLOOR_DOLLARS[n])
    return WindowGap(n, months, s, mk, gap, pct, gap_dollars, flagged)


def _wape(errors: pd.Series, actual_sum: float) -> str:
    return f"{errors.sum() / actual_sum:.0%}" if actual_sum else "n/a"


def track_record(fva: pd.DataFrame) -> Dict[Key, Tuple[str, Optional[str]]]:
    """{key: (text, lean)} from lag-1 FVA rows (target_month, product_code, bu_code,
    forecaster, forecast_value, actual). Uses each product's last TRACK_MONTHS graded
    months where both forecasters were graded."""
    out: Dict[Key, Tuple[str, Optional[str]]] = {}
    if fva is None or fva.empty:
        return out
    df = fva.dropna(subset=["actual", "forecast_value"]).copy()
    df["_k"] = [key_of(p, b) for p, b in zip(df["product_code"], df["bu_code"], strict=True)]
    wide = df.pivot_table(index=["_k", "target_month"], columns="forecaster", values="forecast_value",
                          aggfunc="first").reset_index()
    if "stats" not in wide or "marketing" not in wide:
        return out
    act = df.groupby(["_k", "target_month"])["actual"].first().reset_index()
    wide = wide.merge(act, on=["_k", "target_month"]).dropna(subset=["stats", "marketing", "actual"])
    for k, g in wide.groupby("_k"):
        g = g.sort_values("target_month").tail(TRACK_MONTHS)
        es = (g["stats"] - g["actual"]).abs()
        em = (g["marketing"] - g["actual"]).abs()
        n = len(g)
        s_wins = int((es < em).sum())
        m_wins = int((em < es).sum())
        act_sum = float(g["actual"].abs().sum())
        lean = None if n < MIN_TRACK_MONTHS else "stats" if s_wins * 3 >= n * 2 and s_wins > m_wins else (
            "marketing" if m_wins * 3 >= n * 2 and m_wins > s_wins else None)
        text = (f"last {n} graded month{'s' if n != 1 else ''}: stats closer {s_wins}, marketing closer {m_wins} "
                f"(lag-1 WAPE stats {_wape(es, act_sum)}, marketing {_wape(em, act_sum)})")
        out[k] = (text, lean)
    return out


def review(
    run_id: str,
    stats: pd.DataFrame,
    marketing: pd.DataFrame,
    measure_map: Dict[Key, str],
    covered_months: Iterable[date],
    snapshot_month: Optional[date],
    family_map: Optional[Dict[Key, str]] = None,
    confidence: Optional[Dict[Key, str]] = None,
    fva: Optional[pd.DataFrame] = None,
    names: Optional[Dict[Key, str]] = None,
) -> GapReport:
    """Compare the run's stats path with the marketing plan.

    stats:     product_code, bu_code, forecast_month, forecast_value (published path)
    marketing: product_code, bu_code, forecast_month, forecast_quantity, forecast_dollars
               (already mapped to catalog product codes)
    measure_map: key -> 'dollars' for dollar-mode products (anything else = units)
    covered_months: forecast months the marketing snapshot has any plan rows for
    """
    family_map, confidence, names = family_map or {}, confidence or {}, dict(names or {})
    for frame in (stats, marketing):
        for p, b in zip(frame["product_code"], frame["bu_code"], strict=True):
            names.setdefault(key_of(p, b), str(p).strip())
    s_by: Dict[Key, Dict[date, float]] = {}
    for p, b, m, v in zip(stats["product_code"], stats["bu_code"], stats["forecast_month"], stats["forecast_value"], strict=True):
        d = s_by.setdefault(key_of(p, b), {})
        d[month_start(m)] = d.get(month_start(m), 0.0) + float(v or 0.0)
    forecast_months = sorted({m for d in s_by.values() for m in d})[:12]
    covered = sorted(set(month_start(m) for m in covered_months) & set(forecast_months))
    q_by: Dict[Key, Dict[date, float]] = {}
    d_by: Dict[Key, Dict[date, float]] = {}
    for p, b, m, q, dl in zip(marketing["product_code"], marketing["bu_code"], marketing["forecast_month"],
                              marketing["forecast_quantity"], marketing["forecast_dollars"], strict=True):
        k, mm = key_of(p, b), month_start(m)
        q_by.setdefault(k, {})[mm] = q_by.get(k, {}).get(mm, 0.0) + float(q or 0.0)
        d_by.setdefault(k, {})[mm] = d_by.get(k, {}).get(mm, 0.0) + float(dl or 0.0)

    report = GapReport(run_id, snapshot_month, forecast_months, covered, names=names)
    tracks = track_record(fva) if fva is not None else {}
    mkt_keys = set(q_by) | set(d_by)
    report.stats_only = sorted(k for k in s_by if k not in mkt_keys) if covered else []
    report.marketing_only = sorted(k for k in mkt_keys if k not in s_by)
    for k in sorted(set(s_by) & mkt_keys):
        # Per-product coverage: a month with no marketing row for this product is not a 0.
        planned = set(q_by.get(k, {})) | set(d_by.get(k, {}))
        own = [m for m in covered if m in planned]
        missing = [m for m in covered if m not in planned]
        if missing:
            report.partial_coverage[k] = missing
        windows = {n: _window_months(forecast_months, own, n) for n in WINDOWS}
        measure = "dollars" if measure_map.get(k) == "dollars" else "units"
        mkt_value = d_by.get(k, {}) if measure == "dollars" else q_by.get(k, {})
        gaps = {n: _window_gap(n, months, s_by[k], mkt_value, q_by.get(k, {}), d_by.get(k, {}), measure)
                for n, months in windows.items() if months}
        if not gaps:
            continue
        report.compared += 1
        text, lean = tracks.get(k, (None, None))
        f = Finding(names.get(k, k[0]), k[1], measure, family_map.get(k, ""), gaps,
                    confidence.get(k), text, lean)
        if not f.sized and any((w.gap_pct is None and w.stats > 0) or (w.gap_pct is not None and abs(w.gap_pct) >= GAP_PCT)
                               for w in gaps.values()):
            report.unsized.append(f)
        report.findings.append(f)
    report.findings.sort(key=lambda f: -f.rank_value())
    return report


# --------------------------------------------------------------------------- output
def _fmt(v: Optional[float], measure: str) -> str:
    if v is None:
        return "n/a"
    if measure == "dollars":
        return f"-${-v:,.0f}" if v < 0 else f"${v:,.0f}"
    return f"{v:,.0f}"


def _pct(v: Optional[float]) -> str:
    return "marketing 0" if v is None else f"{v:+.0%}"


def _lean_text(f: Finding) -> str:
    if f.lean == "stats":
        return "Stats has been closer lately: worth asking marketing whether the plan needs a refresh."
    if f.lean == "marketing":
        return "Marketing has been closer lately: worth checking whether the model is missing something."
    return "No clear track record either way." if f.track else "Not graded yet (no FVA history)."


def review_markdown(report: GapReport) -> str:
    L = [f"# Stats vs marketing gap review: {report.run_id}", ""]
    snap = f"{report.snapshot_month:%b %Y}" if report.snapshot_month else "none found"
    L += [f"Marketing plan compared: the **{snap}** snapshot (newest at or before this run's cycle). "
          f"{report.coverage_text()}.", "",
          "Flag only: nothing here holds the publish or changes a forecast.", ""]
    if not report.covered_months:
        L += ["**No comparison was possible**: the marketing snapshot has no plan rows for the forecast months. "
              "Load the plan year's marketing sheet (e.g. `2027 Data` in Marketing Forecast Data.xlsx via "
              "`scripts.sql.load_marketing_forecast_2026_to_sql --sheet \"2027 Data\"`) and rerun:",
              "", f"    python -m scripts.preflight.check_stats_marketing_gap --run-id {report.run_id}", ""]
    flagged = report.flagged
    L += [f"## Flagged: {len(flagged)} of {report.compared} products compared", ""]
    if flagged:
        L += ["| Product | BU | Window | Stats | Marketing | Gap | Gap % | Gap $ | Confidence | Closer lately |",
              "|---|---|---|---|---|---|---|---|---|---|"]
        for f in flagged:
            for n, w in sorted(f.windows.items()):
                label = f"next {len(w.months)} mo" + ("" if n == 3 or len(w.months) == 12 else " (plan year)")
                label += " *" if w.flagged else ""
                L.append(f"| {f.product_code} | {f.bu_code} | {label} | {_fmt(w.stats, f.measure)} | "
                         f"{_fmt(w.marketing, f.measure)} | {_fmt(w.gap, f.measure)} | {_pct(w.gap_pct)} | "
                         f"{_fmt(w.gap_dollars, 'dollars')} | {f.confidence_tier or '-'} | {f.lean or '-'} |")
        L += ["", "`*` = the window that crossed the threshold.", "", "### What the track record says", ""]
        for f in flagged:
            w = f.headline()
            direction = (f"stats {'above' if w.gap > 0 else 'below'} marketing by "
                         f"{_fmt(abs(w.gap_dollars), 'dollars') if w.gap_dollars is not None else 'n/a'} "
                         f"over the next {len(w.months)} mo")
            L.append(f"- **{f.product_code} {f.bu_code}** ({f.family or 'no family'}; {direction}): "
                     f"{f.track or 'no graded months'}. {_lean_text(f)}")
        L.append("")
    if report.unsized:
        L += [f"## Could not size in dollars: {len(report.unsized)}", "",
              "Unit products with a big % gap but no marketing price (marketing dollars missing); not flagged.", ""]
        L += [f"- {f.product_code} {f.bu_code}: " + ", ".join(
            f"next {len(w.months)} mo {_pct(w.gap_pct)}" for _, w in sorted(f.windows.items())) for f in report.unsized]
        L.append("")
    L += ["## Coverage", "",
          f"- In stats but not in the marketing plan: {len(report.stats_only)}"
          + (f" ({', '.join(f'{report.names.get((p, b), p)} {b}' for p, b in report.stats_only[:25])}{' ...' if len(report.stats_only) > 25 else ''})"
             if report.stats_only else ""),
          f"- In the marketing plan but not forecast by this run: {len(report.marketing_only)}"
          + (f" ({', '.join(f'{report.names.get((p, b), p)} {b}' for p, b in report.marketing_only[:25])}{' ...' if len(report.marketing_only) > 25 else ''})"
             if report.marketing_only else ""),
          f"- In the marketing plan for only some of the covered months (missing months left out of the "
          f"comparison, not read as 0): {len(report.partial_coverage)}"
          + (" (" + "; ".join(
              f"{report.names.get(k, k[0])} {k[1]} missing {', '.join(f'{m:%b %Y}' for m in ms)}"
              for k, ms in sorted(report.partial_coverage.items())[:25])
             + (" ..." if len(report.partial_coverage) > 25 else "") + ")"
             if report.partial_coverage else ""),
          "", "## Rules", "",
          f"- Flag when |gap %| >= {GAP_PCT:.0%} and |gap $| >= ${FLOOR_DOLLARS[3]:,.0f} (next 3 months) "
          f"or ${FLOOR_DOLLARS[12]:,.0f} (next 12, limited to months marketing has planned).",
          "- Dollar products compare dollars; unit products compare units, sized with marketing's own $/unit by month.",
          "- A month with no marketing row for a product is left out of that product's comparison; "
          "an entered 0 is compared.",
          f"- Closer lately = lag-1 forecast accuracy (FVA), last {TRACK_MONTHS} graded months.",
          "- Constants live at the top of `src/demand_forecast/stats_marketing_gap.py`.", ""]
    return "\n".join(L)


def findings_frame(report: GapReport) -> pd.DataFrame:
    rows = []
    for f in report.findings:
        for n, w in sorted(f.windows.items()):
            rows.append({
                "product_code": f.product_code, "bu_code": f.bu_code, "family": f.family, "measure": f.measure,
                "window": f"next_{n}", "months": len(w.months),
                "first_month": w.months[0] if w.months else None, "last_month": w.months[-1] if w.months else None,
                "stats": w.stats, "marketing": w.marketing, "gap": w.gap, "gap_pct": w.gap_pct,
                "gap_dollars": w.gap_dollars, "window_flagged": w.flagged, "product_flagged": f.flagged,
                "confidence_tier": f.confidence_tier, "closer_lately": f.lean, "track_record": f.track,
            })
    return pd.DataFrame(rows)
