"""Pre-publish spike screen for the forecast watch list.

A handful of big, lumpy products carry most of the forecast error: the 46 products
on ``config/forecast_watchlist.yaml`` caused 80% of the stats model's dollar miss
over Jan-Aug 2026. Their worst misses were single-month blow-ups or craters in the
published BLEND path (225 / 255 / QC1 / 250 spikes, the Artizan Casework D200
November crater at ~$128K between ~$570K and ~$880K neighbours). Those were found
after marketing already had the file and fixed by hand with /forecast-spike-fix.

This module catches them first. The screen itself reads nothing and changes
nothing: the caller hands it the run's published path, the prior published path,
recent actuals and confidence tiers, and it returns a report of findings.
``scripts/preflight/check_forecast_spikes.py`` is the CLI that loads those frames;
the full v4 run calls it as the ``forecast_spike_screen`` stage, after the forecast
load and before the Stats_Model_Forecast.xlsx publish.

Under the default ``hold`` policy a flagged run does not publish. The screen
writes one hold record (``outputs/forecast_spike_screen/publish_hold.json``) and a
review page, the run ends with a PUBLISH HELD banner, and
``export_forecast_upload_csv`` refuses to publish until someone reviews the page
and releases the hold with ``--release-spike-hold <run_id>``. The screen never
changes a forecast; a real spike is fixed with /forecast-spike-fix first.

The only existing guard, ``forward_plausibility``, vetoes explosive-high
constituent paths before the blend. It never sees the published BLEND and never
looks for dips, which is how the Artizan crater got through.

Every threshold carries a materiality floor tied to the product's own recent
volume, so a 2-unit wobble on a 5-unit product is not reported.
"""

from __future__ import annotations

import getpass
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable, List, Optional

import pandas as pd

GATE_NAME = "forecast_spike_screen"

POLICY_HOLD = "hold"
POLICY_WARN = "warn"
POLICY_OFF = "off"
POLICIES = (POLICY_HOLD, POLICY_WARN, POLICY_OFF)

# Exit code of the CLI when a flagged run is held; the orchestrator reads it.
EXIT_HELD = 3

HOLD_STATUS_HELD = "held"
HOLD_STATUS_RELEASED = "released"
HOLD_STATUS_SUPERSEDED = "superseded"

CHECK_RUN_OVER_RUN = "run_over_run"
CHECK_SPIKE = "isolated_spike"
CHECK_DIP = "isolated_dip"
CHECK_LEVEL = "level_vs_last_year"
TRANSITION_BLENDED = "transition_blended_history"  # fact_forecast_monthly.training_history_source
CHECK_LOW_CONFIDENCE = "low_confidence"

LOW_CONFIDENCE_TIERS = ("Low", "Very low")

REVIEW_ROWS_PER_PRODUCT = 3


@dataclass(frozen=True)
class Thresholds:
    horizon_months: int = 12
    # Run-over-run revisions are only screened on the months marketing acts on next;
    # further out, a large revision is the model doing its job, not a publish risk.
    run_over_run_horizon_months: int = 6
    run_over_run_pct: float = 0.50
    neighbour_high_ratio: float = 2.0
    neighbour_low_ratio: float = 0.5
    level_high_ratio: float = 1.6
    level_low_ratio: float = 0.6
    level_months: int = 3
    # A finding must also move at least this share of the product's average month...
    materiality_share: float = 0.25
    # ...and at least this many dollars (units x the product's unit_price_usd).
    min_impact_usd: float = 100000.0
    min_monthly_base_quantity: float = 1.0
    min_monthly_base_dollars: float = 1000.0

    @classmethod
    def from_mapping(cls, raw: Optional[dict]) -> "Thresholds":
        if not raw:
            return cls()
        known = {f for f in cls.__dataclass_fields__}
        unknown = sorted(set(raw) - known)
        if unknown:
            raise ValueError(f"Unknown forecast watch-list threshold(s): {', '.join(unknown)}")
        return cls(**{k: type(getattr(cls(), k))(v) for k, v in raw.items()})


@dataclass(frozen=True)
class WatchProduct:
    product_code: str
    bu_code: str
    family: str = ""
    planned_in: str = "quantity"
    unit_price_usd: float = 1.0
    reason: str = ""
    rank: Optional[int] = None
    # Codes whose history stands in for this product's (a replacement that took over a legacy
    # product, e.g. 228 <- 224): their actuals are added to this product's, and their last
    # published path fills prior-run months this product has no path for yet.
    reference_codes: tuple = ()

    @property
    def key(self) -> tuple[str, str]:
        return (self.product_code.strip().upper(), self.bu_code.strip().upper())

    @property
    def reference_keys(self) -> tuple:
        return tuple((c.strip().upper(), self.bu_code.strip().upper()) for c in self.reference_codes)

    def to_usd(self, amount: float) -> float:
        return amount if self.planned_in == "dollars" else amount * self.unit_price_usd


@dataclass(frozen=True)
class Watchlist:
    thresholds: Thresholds
    products: tuple[WatchProduct, ...]

    def keys(self) -> set[tuple[str, str]]:
        return {p.key for p in self.products}

    def all_keys(self) -> set[tuple[str, str]]:
        """Watch-list keys plus every reference key (rows the screen needs to read)."""
        return self.keys() | {k for p in self.products for k in p.reference_keys}


def load_watchlist(path: Path) -> Watchlist:
    import yaml

    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    thresholds = Thresholds.from_mapping(raw.get("defaults"))
    products = []
    for item in raw.get("products") or []:
        if not item.get("product_code") or not item.get("bu_code"):
            raise ValueError(f"Watch-list entry needs product_code and bu_code: {item!r}")
        planned_in = str(item.get("planned_in", "quantity")).strip().lower()
        if planned_in not in ("quantity", "dollars"):
            raise ValueError(f"planned_in must be quantity or dollars: {item!r}")
        unit_price = float(item.get("unit_price_usd", 1.0))
        if unit_price <= 0:
            raise ValueError(f"unit_price_usd must be positive: {item!r}")
        products.append(
            WatchProduct(
                product_code=str(item["product_code"]).strip(),
                bu_code=str(item["bu_code"]).strip(),
                family=str(item.get("family", "")),
                planned_in=planned_in,
                unit_price_usd=unit_price,
                reason=str(item.get("reason", "")),
                rank=item.get("rank"),
                reference_codes=tuple(str(c).strip() for c in (item.get("reference_codes") or [])),
            )
        )
    if not products:
        raise ValueError(f"Forecast watch list {path} has no products.")
    dupes = [k for k in {p.key for p in products} if sum(p.key == k for p in products) > 1]
    if dupes:
        raise ValueError(f"Duplicate watch-list product(s): {sorted(dupes)}")
    return Watchlist(thresholds=thresholds, products=tuple(products))


@dataclass(frozen=True)
class Finding:
    product_code: str
    bu_code: str
    forecast_month: pd.Timestamp
    check: str
    value: float
    reference: float
    ratio: Optional[float]
    detail: str
    impact_usd: float = 0.0

    @property
    def advisory(self) -> bool:
        return self.check == CHECK_LOW_CONFIDENCE

    def sku(self) -> str:
        return f"{self.product_code}:{self.bu_code}"

    def describe(self) -> str:
        month = "" if pd.isna(self.forecast_month) else pd.Timestamp(self.forecast_month).strftime("%Y-%m") + " "
        return f"{self.sku()} {month}{self.check}: {self.detail}"


@dataclass
class ScreenReport:
    run_id: str
    products_checked: int
    findings: List[Finding] = field(default_factory=list)
    missing_products: List[str] = field(default_factory=list)

    @property
    def blocking(self) -> List[Finding]:
        return [f for f in self.findings if not f.advisory]

    @property
    def advisories(self) -> List[Finding]:
        return [f for f in self.findings if f.advisory]

    @property
    def flagged_products(self) -> List[str]:
        return sorted({f.sku() for f in self.blocking})

    @property
    def ok(self) -> bool:
        return not self.blocking

    def by_product(self) -> List[tuple[str, List[Finding]]]:
        """Flagged products, largest total dollar impact first; findings worst first."""
        groups: dict[str, List[Finding]] = {}
        for f in self.blocking:
            groups.setdefault(f.sku(), []).append(f)
        ordered = sorted(groups.items(), key=lambda kv: -sum(f.impact_usd for f in kv[1]))
        return [(sku, sorted(fs, key=lambda f: -f.impact_usd)) for sku, fs in ordered]

    def gate_lines(self, policy: str) -> List[str]:
        """Printed report lines.

        Only a HOLD prints ``[GATE]`` lines: the v4 ops wrapper (scripts/ops_lib.py
        ``_GATE_RE``) treats every ``[GATE]`` line as a breach and marks the run
        not-OK, which is right when the publish is held and wrong when it went ahead
        (warn). Warn findings, a clean screen and the advisories use the plain
        ``[spike-screen]`` prefix.
        """
        summary = (
            f"run_id={self.run_id} products_checked={self.products_checked} "
            f"products_flagged={len(self.flagged_products)} findings={len(self.blocking)} "
            f"advisories={len(self.advisories)}"
        )
        if self.ok:
            lines = [f"[spike-screen] PASS {summary}"]
        else:
            prefix = f"[GATE] {GATE_NAME}" if policy == POLICY_HOLD else "[spike-screen]"
            status = "HOLD" if policy == POLICY_HOLD else "WARN"
            lines = [f"{prefix} {status} {summary}"]
            # One line per flagged product (its worst finding); the full list is in review.md.
            for _sku, fs in self.by_product():
                more = f" (+{len(fs) - 1} more)" if len(fs) > 1 else ""
                lines.append(f"{prefix} DETAIL {fs[0].describe()} ~${fs[0].impact_usd:,.0f}{more}")
        lines += [f"[spike-screen] ADVISORY {f.describe()}" for f in self.advisories]
        if self.missing_products:
            lines.append(
                "[spike-screen] NOTE watch-list product(s) with no forecast in this run: "
                + ", ".join(self.missing_products)
            )
        return lines

    def total_line(self) -> str:
        passed = self.products_checked - len(self.flagged_products)
        return f"==== TOTAL: {passed}/{self.products_checked} passed; {len(self.flagged_products)} failed ===="

    def review_markdown(self, release_command: Optional[str] = None) -> str:
        """The page a person reads before releasing the publish."""
        lines = [f"# Forecast spike review: {self.run_id}", ""]
        if self.ok:
            lines.append(f"No spikes on the {self.products_checked} watch-list products. Nothing to review.")
        else:
            lines += [
                f"**{len(self.flagged_products)} of {self.products_checked} watch-list products look unusual.** "
                "Check each one before Stats_Model_Forecast.xlsx goes to marketing. Largest dollar impact first.",
                "",
                "For each product decide:",
                "",
                "- **Real spike or crater** (the model is wrong): fix it with `/forecast-spike-fix <SKU:BU>`, "
                "which reloads that one product, then release.",
                "- **Explainable** (a known project order, a launch, or last month's forecast was the odd one): "
                "leave it and release.",
                "",
                "| # | Product | Month | What looks wrong | ~$ impact |",
                "| --- | --- | --- | --- | --- |",
            ]
            for i, (_sku, fs) in enumerate(self.by_product(), start=1):
                # A product's three biggest issues are enough to judge it; the rest
                # are usually the same wobble seen from another angle.
                for j, f in enumerate(fs[:REVIEW_ROWS_PER_PRODUCT]):
                    month = "" if pd.isna(f.forecast_month) else pd.Timestamp(f.forecast_month).strftime("%b %Y")
                    label = str(i) if j == 0 else ""
                    name = f.sku() if j == 0 else ""
                    what = f"{_CHECK_LABELS.get(f.check, f.check)}: {f.detail}"
                    lines.append(f"| {label} | {name} | {month} | {what} | {f.impact_usd:,.0f} |")
                extra = fs[REVIEW_ROWS_PER_PRODUCT:]
                if extra:
                    lines.append(
                        f"|  |  |  | +{len(extra)} smaller issue(s) in "
                        + ", ".join(sorted({pd.Timestamp(f.forecast_month).strftime('%b %Y') for f in extra}))
                        + " |  |"
                    )
            if release_command:
                lines += [
                    "",
                    "## Release the publish after review",
                    "",
                    "Nothing has been published for this run. When the list is handled, run from the v4 repo root:",
                    "",
                    f"    {release_command}",
                    "",
                    "The forecast is already in the database, so /planning-sheet-generate and "
                    "/planning-sheet-refresh (which read the database directly) would show the new "
                    "numbers even before the release.",
                ]
        if self.advisories:
            lines += ["", "## For information: low recent accuracy (not a hold reason)", ""]
            lines += [f"- {f.describe()}" for f in self.advisories]
        if self.missing_products:
            lines += ["", "## Watch-list products with no forecast in this run", ""]
            lines += [f"- {p}" for p in self.missing_products]
        return "\n".join(lines) + "\n"


_CHECK_LABELS = {
    CHECK_RUN_OVER_RUN: "Changed a lot since the last published forecast",
    CHECK_SPIKE: "Spike vs the months around it",
    CHECK_DIP: "Dip vs the months around it",
    CHECK_LEVEL: "Next 3 months far off last year and the run rate",
}


def _norm(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out["product_code"] = out["product_code"].astype(str).str.strip()
    out["bu_code"] = out["bu_code"].astype(str).str.strip()
    out["_key"] = list(zip(out["product_code"].str.upper(), out["bu_code"].str.upper(), strict=True))
    return out


def published_path(forecasts: pd.DataFrame) -> pd.DataFrame:
    """One value per (product, bu, month): the BLEND row, else the recommended model.

    Same preference as ``vw_forecast_upload_monthly``. Expects columns product_code,
    bu_code, forecast_month, model_type, recommended_model, forecast_value.
    """
    if forecasts.empty:
        return pd.DataFrame(columns=["product_code", "bu_code", "forecast_month", "forecast_value"])
    df = forecasts.copy()
    df["forecast_month"] = pd.to_datetime(df["forecast_month"])
    df["_pref"] = 2
    df.loc[df["recommended_model"].fillna(False).astype(bool), "_pref"] = 1
    df.loc[df["model_type"].astype(str).str.upper() == "BLEND", "_pref"] = 0
    df = df.sort_values("_pref").drop_duplicates(["product_code", "bu_code", "forecast_month"], keep="first")
    df["forecast_value"] = pd.to_numeric(df["forecast_value"], errors="coerce").fillna(0.0)
    return df[["product_code", "bu_code", "forecast_month", "forecast_value"]].reset_index(drop=True)


def _monthly_base(actuals: pd.Series, first_forecast_month: pd.Timestamp, planned_in: str, t: Thresholds) -> float:
    """Mean monthly actual over the 12 closed months before the forecast starts."""
    floor = t.min_monthly_base_dollars if planned_in == "dollars" else t.min_monthly_base_quantity
    if actuals.empty:
        return floor
    start = first_forecast_month - pd.DateOffset(months=12)
    window = actuals[(actuals.index >= start) & (actuals.index < first_forecast_month)]
    if window.empty:
        return floor
    return max(float(window.mean()), floor)


def _ratio(a: float, b: float) -> Optional[float]:
    return None if b == 0 else a / b


def screen_product(
    product: WatchProduct,
    path: pd.Series,
    prior: pd.Series,
    actuals: pd.Series,
    t: Thresholds,
) -> List[Finding]:
    """Run the three checks on one product's published path (indexed by forecast_month).

    Zero or tiny references never divide: every check first requires the absolute
    gap to clear both materiality floors, and a zero prior month or zero neighbours
    is then judged on that absolute gap alone. The level check needs last year's
    actuals to be at least three materiality units and a positive run rate.
    """
    findings: List[Finding] = []
    path = path.sort_index()
    if path.empty:
        return findings
    path = path.iloc[: t.horizon_months]
    first = path.index[0]
    base = _monthly_base(actuals, first, product.planned_in, t)
    material = t.materiality_share * base

    def big_enough(gap: float) -> bool:
        return abs(gap) > material and product.to_usd(abs(gap)) >= t.min_impact_usd

    def add(month, check, value, reference, detail, gap=None):
        gap = float(value) - float(reference) if gap is None else gap
        findings.append(
            Finding(
                product_code=product.product_code,
                bu_code=product.bu_code,
                forecast_month=month,
                check=check,
                value=float(value),
                reference=float(reference),
                ratio=_ratio(float(value), float(reference)),
                detail=detail,
                impact_usd=product.to_usd(abs(gap)),
            )
        )

    # a) run over run: the same month in the previously published run.
    for month, value in path.iloc[: t.run_over_run_horizon_months].items():
        if month not in prior.index:
            continue
        old = float(prior.loc[month])
        change = value - old
        if not big_enough(change):
            continue
        if old <= 0:
            add(month, CHECK_RUN_OVER_RUN, value, old, f"{value:,.0f} vs {old:,.0f} in the prior run")
        elif abs(change) / old > t.run_over_run_pct:
            add(month, CHECK_RUN_OVER_RUN, value, old,
                f"{value:,.0f} vs {old:,.0f} in the prior run ({change / old:+.0%})")

    # b) isolated spike / dip against the month's own neighbours in this path. The
    # reference is the MEDIAN of up to two months either side (the month itself
    # excluded), so one spike cannot make the months next to it look like dips.
    # Near the ends of the path there are fewer than three neighbours and a median
    # is just their mean, so there a month must clear EVERY neighbour: a spike is
    # judged against the largest, a dip against the smallest.
    values = path.to_list()
    months = list(path.index)
    for i, (month, value) in enumerate(zip(months, values, strict=True)):
        neighbours = [values[j] for j in (i - 2, i - 1, i + 1, i + 2) if 0 <= j < len(values)]
        if not neighbours:
            continue
        if len(neighbours) >= 3:
            ref_spike = ref_dip = float(pd.Series(neighbours).median())
        else:
            ref_spike, ref_dip = max(neighbours), min(neighbours)
        if ref_spike <= 0:
            if value > 0 and big_enough(value - ref_spike):
                add(month, CHECK_SPIKE, value, ref_spike, f"{value:,.0f} between months at {ref_spike:,.0f}")
            continue
        if value / ref_spike > t.neighbour_high_ratio and big_enough(value - ref_spike):
            r = value / ref_spike
            add(month, CHECK_SPIKE, value, ref_spike, f"{value:,.0f} is {r:.1f}x its neighbours ({ref_spike:,.0f})")
        elif ref_dip > 0 and value / ref_dip < t.neighbour_low_ratio and big_enough(value - ref_dip):
            r = value / ref_dip
            add(month, CHECK_DIP, value, ref_dip, f"{value:,.0f} is {r:.0%} of its neighbours ({ref_dip:,.0f})")

    # c) level: first N months vs the same calendar months last year AND vs the
    # trailing-12 run rate. Both must disagree: last year alone misfires when last
    # year was itself odd (a product transition, a one-off project).
    head = path.iloc[: t.level_months]
    if len(head) == t.level_months:
        ly_months = [m - pd.DateOffset(years=1) for m in head.index]
        if all(m in actuals.index for m in ly_months):
            ly = float(actuals.loc[ly_months].sum())
            run_rate = t.level_months * base
            fc = float(head.sum())

            def off(ref: float) -> bool:
                return ref > 0 and not (t.level_low_ratio <= fc / ref <= t.level_high_ratio)

            if ly >= t.level_months * material and big_enough(fc - ly) and off(ly) and off(run_rate):
                r = fc / ly
                span = f"{head.index[0]:%b}-{head.index[-1]:%b %Y}"
                add(head.index[0], CHECK_LEVEL, fc, ly,
                    f"{span} sums to {fc:,.0f} vs {ly:,.0f} actual a year earlier ({r:.2f}x) "
                    f"and {fc / run_rate:.2f}x the trailing-12 run rate")
    return findings


def screen(
    run_id: str,
    watchlist: Watchlist,
    current: pd.DataFrame,
    prior: pd.DataFrame,
    actuals: pd.DataFrame,
    confidence: Optional[pd.DataFrame] = None,
) -> ScreenReport:
    """Screen every watch-list product.

    ``current`` / ``prior``: published paths (product_code, bu_code, forecast_month,
    forecast_value); ``prior`` may cover several earlier runs already reduced to one
    value per product-month. ``actuals``: product_code, bu_code, month_start, actuals.
    ``confidence``: product_code, bu_code, forecast_confidence_tier (optional).
    """
    t = watchlist.thresholds
    cur = _norm(current) if not current.empty else current
    pri = _norm(prior) if not prior.empty else prior
    act = _norm(actuals) if not actuals.empty else actuals
    report = ScreenReport(run_id=run_id, products_checked=0)
    for product in watchlist.products:
        key = product.key
        c = cur[cur["_key"] == key] if not cur.empty else cur
        if c.empty:
            report.missing_products.append(f"{product.product_code}:{product.bu_code}")
            continue
        report.products_checked += 1
        path = c.set_index(pd.to_datetime(c["forecast_month"]))["forecast_value"].astype(float)
        p = pri[pri["_key"] == key] if not pri.empty else pri
        prior_path = (
            p.set_index(pd.to_datetime(p["forecast_month"]))["forecast_value"].astype(float)
            if not p.empty else pd.Series(dtype=float)
        )
        refs = set(product.reference_keys)
        if refs and not pri.empty:
            rp = pri[pri["_key"].isin(refs)]
            if not rp.empty:
                ref_path = rp.groupby(pd.to_datetime(rp["forecast_month"]))["forecast_value"].sum().astype(float)
                own_src = (set(p["training_history_source"].dropna().astype(str))
                           if "training_history_source" in p.columns and not p.empty else set())
                if TRANSITION_BLENDED in own_src:
                    # the successor's own path was trained on blended legacy+successor history, so it
                    # already IS the family forecast; the legacy's last path only fills months the
                    # successor has never been forecast for
                    fill = ref_path[~ref_path.index.isin(prior_path.index)]
                    prior_path = pd.concat([prior_path, fill]).sort_index()
                else:
                    # separate legacy and successor forecasts (before the cutover, whatever their run
                    # ids): the family's prior is their SUM
                    prior_path = prior_path.add(ref_path, fill_value=0.0).sort_index()
        a = act[act["_key"].isin({key} | refs)] if not act.empty else act
        act_series = (
            a.groupby(pd.to_datetime(a["month_start"]))["actuals"].sum().astype(float)
            if not a.empty else pd.Series(dtype=float)
        )
        report.findings += screen_product(product, path, prior_path, act_series, t)
    if confidence is not None and not confidence.empty:
        conf = _norm(confidence)
        screened = set(cur["_key"]) if not cur.empty else set()
        for product in watchlist.products:
            if product.key not in screened:
                continue
            row = conf[conf["_key"] == product.key]
            if row.empty:
                continue
            tier = str(row["forecast_confidence_tier"].iloc[0])
            if tier in LOW_CONFIDENCE_TIERS:
                wape = row["forecast_confidence_wape"].iloc[0] if "forecast_confidence_wape" in row else None
                detail = f"recent stats accuracy tier {tier}"
                if wape is not None and pd.notna(wape):
                    detail += f" (trailing-3-month WAPE {float(wape):.0%})"
                report.findings.append(
                    Finding(product.product_code, product.bu_code, pd.NaT, CHECK_LOW_CONFIDENCE,
                            float("nan"), float("nan"), None, detail)
                )
    return report


def exit_code(report: ScreenReport, policy: str) -> int:
    """0 = publish may continue; EXIT_HELD = hold policy and something was flagged."""
    if policy == POLICY_HOLD and not report.ok:
        return EXIT_HELD
    return 0


def add_policy_argument(parser, flag: str = "--policy") -> None:
    parser.add_argument(
        flag,
        choices=POLICIES,
        default=POLICY_HOLD,
        help=(
            "hold (default): when a watch-list product is flagged, write the hold record and "
            f"exit {EXIT_HELD} so the publish waits for a reviewed release; "
            "warn: list the findings and let the publish continue; off: skip the screen."
        ),
    )


# --------------------------------------------------------------------------- publish hold
def read_hold(hold_file: Path) -> Optional[dict]:
    path = Path(hold_file)
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def open_hold(hold_file: Path) -> Optional[dict]:
    """The hold record if a publish is currently waiting for review, else None."""
    hold = read_hold(hold_file)
    return hold if hold and hold.get("status") == HOLD_STATUS_HELD else None


def _write_hold(hold_file: Path, hold: dict) -> None:
    path = Path(hold_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(hold, indent=2), encoding="utf-8")
    tmp.replace(path)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _user() -> str:
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001
        return "unknown"


def place_hold(hold_file: Path, report: ScreenReport, review_path: Path) -> dict:
    """Record that this run's publish waits for review (replaces any earlier hold)."""
    earlier = open_hold(hold_file)
    hold = {
        "status": HOLD_STATUS_HELD,
        "run_id": report.run_id,
        "held_at": _now(),
        "products_flagged": report.flagged_products,
        "findings": len(report.blocking),
        "review": str(review_path),
    }
    if earlier and earlier.get("run_id") != report.run_id:
        hold["replaces_open_hold_for"] = earlier.get("run_id")
    _write_hold(hold_file, hold)
    return hold


def place_error_hold(hold_file: Path, run_id: str, error: str, review_path: Path) -> dict:
    """The screen could not run: hold the publish anyway so nothing ships unchecked."""
    hold = {
        "status": HOLD_STATUS_HELD,
        "run_id": run_id,
        "held_at": _now(),
        "products_flagged": [],
        "findings": 0,
        "error": error,
        "review": str(review_path),
    }
    _write_hold(hold_file, hold)
    return hold


def supersede_hold(hold_file: Path, run_id: str) -> Optional[dict]:
    """A later run screened clean: an open hold on an older run no longer applies."""
    hold = open_hold(hold_file)
    if hold is None or hold.get("run_id") == run_id:
        return None
    hold.update(status=HOLD_STATUS_SUPERSEDED, superseded_at=_now(), superseded_by=run_id)
    _write_hold(hold_file, hold)
    return hold


class PublishHeldError(RuntimeError):
    """The publish is waiting for a reviewed release of a spike-screen hold."""


def check_publish_allowed(hold_file: Path, release_run_id: Optional[str] = None) -> Optional[dict]:
    """Called by the publish step before it writes anything. Raises while a hold is
    open unless the caller names exactly the held run. Returns that open hold (still
    open): the caller marks it released with :func:`mark_released` only AFTER the
    publish succeeds, so a failed publish (an Excel lock, say) keeps the hold."""
    hold = open_hold(hold_file)
    if hold is None:
        return None
    held_run = hold.get("run_id")
    if release_run_id != held_run:
        wrong = f" (--release-spike-hold named {release_run_id!r})" if release_run_id else ""
        raise PublishHeldError(
            f"PUBLISH HELD: run {held_run} flagged {len(hold.get('products_flagged', []))} watch-list "
            f"product(s) for review{wrong}. Review {hold.get('review')} and then publish with "
            f"--release-spike-hold {held_run}."
        )
    return hold


def mark_released(hold_file: Path, run_id: str) -> Optional[dict]:
    """Record the reviewed release (who and when) once the publish has succeeded."""
    hold = open_hold(hold_file)
    if hold is None or hold.get("run_id") != run_id:
        return None
    hold.update(status=HOLD_STATUS_RELEASED, released_at=_now(), released_by=_user())
    _write_hold(hold_file, hold)
    return hold


def release_command(run_id: str) -> str:
    return f"python -m scripts.sql.export_forecast_upload_csv --release-spike-hold {run_id}"


def hold_banner(hold: dict, review_text: str) -> str:
    bar = "=" * 78
    return "\n".join(
        [
            "",
            bar,
            (
                "PUBLISH HELD -- the spike screen could not run; check the forecast by hand"
                if hold.get("error")
                else f"PUBLISH HELD -- {len(hold.get('products_flagged', []))} watch-list product(s) need review"
            ),
            f"Run {hold.get('run_id')}: the forecast is loaded, but Stats_Model_Forecast.xlsx and the",
            "upload CSV were NOT updated. Marketing still sees the previous publish.",
            bar,
            review_text.rstrip(),
            bar,
            f"Review page: {hold.get('review')}",
            f"After review, publish with:  {release_command(str(hold.get('run_id')))}",
            bar,
            "",
        ]
    )


__all__: Iterable[str] = [
    "GATE_NAME",
    "POLICIES",
    "EXIT_HELD",
    "POLICY_HOLD",
    "POLICY_OFF",
    "POLICY_WARN",
    "Finding",
    "ScreenReport",
    "Thresholds",
    "WatchProduct",
    "Watchlist",
    "PublishHeldError",
    "check_publish_allowed",
    "mark_released",
    "exit_code",
    "hold_banner",
    "load_watchlist",
    "open_hold",
    "place_error_hold",
    "place_hold",
    "read_hold",
    "release_command",
    "published_path",
    "screen",
    "screen_product",
    "supersede_hold",
]
