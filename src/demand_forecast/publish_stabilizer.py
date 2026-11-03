"""Whiplash publish stabilizer: the frozen recipe validated by the 2026-08 whiplash
campaign (docs/projects/active/whiplash_stabilization_202608.md, protocol ratified
2026-09-02, passed fresh cutoffs 2026-07 and 2026-08), as a production step.

What it does to one run's stage-3 output, before the phase-3 SQL load:

* finds the row the upload view publishes for each (product, bu, month)
  (BLEND > recommended > other, :func:`cycle.published_preference_rank`);
* pulls that row part-way back toward the previous cycle's published value:
  ``published = (1 - d_eff) * raw + d_eff * prior`` with the lin4 profile at
  d = 0.6 (weight on the prior 0.60 / 0.40 / 0.20 at horizons 1 / 2 / 3, zero
  from horizon 4 on);
* publishes raw for a SKU whose prior forecast of the just-closed month missed
  the actual by more than 50% (``|actual - prior| / max(|actual|, 1) > 0.5``),
  for the exempt series (Synthesis + Artizan casework / D200), for a SKU with
  no prior, and for SKUs whose anchor run is not trusted (bad-prior escape).

Design + Codex review: docs/projects/active/whiplash_production_design.md.
The recipe constants below were graded; changing any of them needs a new
validation round, not an edit.

Everything here is pure (frames in, frames out). Database reads, the anchor
query and persistence live in scripts/forecast/run_publish_stabilizer.py.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Optional

import numpy as np
import pandas as pd

from src.demand_forecast.cycle import (
    add_months,
    month_floor,
    months_between,
    parse_run_date,
    published_preference_rank,
)
from src.demand_forecast.data_prep import normalize_code

# --------------------------------------------------------------------------- #
# Frozen recipe (graded 2026-10-05 and 2026-11-02 — do not edit)
# --------------------------------------------------------------------------- #
STABILIZER_VERSION = "whiplash-2026-09-02"
BLEND_TAU = 0.30
DAMPING = 0.6
TRIGGER_THRESHOLD = 0.5
REQUIRED_MODEL_CONFIG = "adaptive_bucket_guarded"

# Audit reasons, in precedence order (first that applies wins).
REASON_DISABLED = "disabled"
REASON_HORIZON_MISMATCH = "horizon_mismatch"
REASON_IGNORED_PRIOR = "ignored_prior"
REASON_BEYOND_HORIZON = "beyond_horizon"
REASON_NO_PRIOR = "no_prior"
REASON_BAD_PRIOR = "bad_prior"
REASON_UNTRUSTED_PRIOR = "untrusted_prior"
REASON_EXEMPT = "exempt"
REASON_TRIGGER = "trigger"
REASON_DAMPED = "damped"

_REVISION_CAP = 5.0  # same 500% cap as the campaign's stability metric


def lin4_weight(horizon: int, d: float = DAMPING) -> float:
    """Weight on the prior published value at ``horizon`` (1 = first forecast
    month). Byte-for-byte the campaign's DECAY_PROFILES['lin4']."""
    return d * max(0.0, (4.0 - horizon) / 3.0)


def normalize_bu(value: object) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    return str(value).strip().upper()


@dataclass
class StabilizerResult:
    forecast: pd.DataFrame          # the stage-3 frame with published rows rewritten
    audit: pd.DataFrame             # one row per published (product, bu, month)
    summary: dict = field(default_factory=dict)


def select_published_rows(df: pd.DataFrame) -> pd.Series:
    """Boolean mask of the row ``vw_forecast_upload_monthly`` publishes for each
    (product, bu, forecast_month) of ONE run.

    Mirrors the view's ranked_in_run ORDER BY: when the run has more than one
    row for the month, BLEND (``%BLEND%`` on model_type) first, then
    recommended_model, then the rest; ties on source_row_number DESC (NULL in
    stage-3 output, so equal) then model_type ascending. A month with a single
    row publishes that row.
    """
    if df.empty:
        return pd.Series(dtype=bool, index=df.index)
    keys = _key_frame(df)
    n_rows = keys.groupby(["_prod", "_bu", "_fm"])["_prod"].transform("size")
    rank = [
        published_preference_rank(mt, rec) if n > 1 else 0
        for mt, rec, n in zip(df["model_type"], df.get("recommended_model", False), n_rows, strict=True)
    ]
    src = pd.to_numeric(df["source_row_number"], errors="coerce").fillna(0) if "source_row_number" in df else 0
    order = pd.DataFrame(
        {
            "_prod": keys["_prod"],
            "_bu": keys["_bu"],
            "_fm": keys["_fm"],
            "_rank": rank,
            "_src": src,
            "_mt": df["model_type"].astype(str),
        },
        index=df.index,
    ).sort_values(["_prod", "_bu", "_fm", "_rank", "_src", "_mt"], ascending=[True, True, True, True, False, True])
    first = order.drop_duplicates(["_prod", "_bu", "_fm"], keep="first").index
    return pd.Series(df.index.isin(first), index=df.index)


def _key_frame(df: pd.DataFrame) -> pd.DataFrame:
    prod_col = "product_id" if "product_id" in df.columns else "product_code"
    bu_col = "bu_id" if "bu_id" in df.columns else "bu_code"
    return pd.DataFrame(
        {
            "_prod": [normalize_code(v) for v in df[prod_col]],
            "_bu": [normalize_bu(v) for v in df[bu_col]],
            "_fm": pd.to_datetime(df["forecast_month"]).dt.to_period("M").dt.to_timestamp(),
        },
        index=df.index,
    )


def _relative_revision(new: pd.Series, prior: pd.Series) -> pd.Series:
    denom = prior.abs().where(prior.abs() > 1e-9)
    return ((new - prior).abs() / denom).clip(upper=_REVISION_CAP)


def stabilize(
    forecast: pd.DataFrame,
    prior: pd.DataFrame,
    actuals_closed: dict[tuple[str, str], float],
    exempt: set[tuple[str, str]],
    anchor_untrusted: Optional[dict[str, str]] = None,
    *,
    enabled: bool = True,
    ignore_prior: bool = False,
    run_id: Optional[str] = None,
) -> StabilizerResult:
    """Apply the frozen recipe to one run's stage-3 frame.

    forecast: stage-3 ``forecast_library`` rows (product_id, bu_id,
        forecast_month, forecast_value, model_type, recommended_model,
        horizon_months_ahead, training_end, run_id).
    prior: the previous cycle's PUBLISHED values, already reduced to one row per
        (product, bu, month) of the anchor run: columns product_code, bu_code,
        forecast_month, forecast_value, run_id, model_type.
    actuals_closed: actual for the just-closed month per normalized
        (product, bu). A catalog SKU with no row counts as 0 (the campaign's
        actuals workbook is a full grid with explicit zeros).
    exempt: normalized (product, bu) that always publish raw.
    anchor_untrusted: anchor run_id -> REASON_BAD_PRIOR / REASON_UNTRUSTED_PRIOR;
        rows anchored on such a run publish raw.
    """
    anchor_untrusted = anchor_untrusted or {}
    out = forecast.copy()
    keys = _key_frame(out)
    pub_mask = select_published_rows(out)
    rid = run_id or (str(out["run_id"].iloc[0]) if len(out) else None)

    pub = out.loc[pub_mask].copy()
    pk = keys.loc[pub_mask]
    pub["_prod"], pub["_bu"], pub["_fm"] = pk["_prod"], pk["_bu"], pk["_fm"]
    pub["raw_value"] = pd.to_numeric(pub["forecast_value"], errors="coerce")

    # ---- horizon / cycle guard (fail closed: whole run raw) -------------------
    run_mismatch = None
    last_closed: Optional[pd.Timestamp] = None
    te = pd.to_datetime(pub["training_end"]).dt.to_period("M").dt.to_timestamp().dropna().unique() if len(pub) else []
    run_date = parse_run_date(rid)
    if len(te) != 1:
        run_mismatch = f"training_end not unique across published rows ({len(te)} values)"
    elif run_date is None:
        run_mismatch = f"run_id {rid!r} has no parseable cycle date"
    else:
        last_closed = pd.Timestamp(te[0])
        expected = add_months(month_floor(run_date), -1)
        if last_closed.date() != expected:
            run_mismatch = (f"last closed month {last_closed.date()} != cycle month - 1 ({expected}); "
                            "actuals not refreshed for this cycle?")
    # Horizon = months after the last closed month, from dates: what the campaign
    # graded. Stage 3's horizon_months_ahead is a per-series row counter, so a
    # series with gaps (e.g. 4-000-0624/D100 in RUN_20261102_114046Z, 8 of 12
    # months) disagrees with it; those rows are reported, never trusted.
    horizon_disagreements = 0
    if last_closed is not None:
        pub["horizon"] = [months_between(fm.date(), last_closed.date()) for fm in pub["_fm"]]
        if "horizon_months_ahead" in pub.columns:
            horizon_disagreements = int(
                (pub["horizon"] != pd.to_numeric(pub["horizon_months_ahead"], errors="coerce")).sum()
            )
    else:
        pub["horizon"] = pd.to_numeric(pub.get("horizon_months_ahead"), errors="coerce")

    # ---- prior (anchor) --------------------------------------------------------
    pr = prior.copy()
    if len(pr):
        pk2 = _key_frame(pr)
        pr = pd.DataFrame(
            {
                "_prod": pk2["_prod"],
                "_bu": pk2["_bu"],
                "_fm": pk2["_fm"],
                "prior_value": pd.to_numeric(pr["forecast_value"], errors="coerce"),
                "prior_run_id": pr["run_id"].astype(str).str.strip(),
                "prior_model_type": pr.get("model_type", pd.Series([None] * len(pr), index=pr.index)),
            }
        )
        dup = pr.duplicated(["_prod", "_bu", "_fm"], keep=False)
        if dup.any():
            raise ValueError(f"prior has {int(dup.sum())} duplicate (product, bu, month) rows; "
                             "reduce it to the anchor run's published row first")
    else:
        pr = pd.DataFrame(columns=["_prod", "_bu", "_fm", "prior_value", "prior_run_id", "prior_model_type"])
    pub = pub.merge(pr, on=["_prod", "_bu", "_fm"], how="left")
    pub["prior_value"] = pd.to_numeric(pub["prior_value"], errors="coerce").astype(float)

    # ---- trigger: prior forecast of the just-closed month vs its actual -------
    triggered: set[tuple[str, str]] = set()
    trigger_cohort = 0
    current_keys = set(zip(pub["_prod"], pub["_bu"], strict=True))
    if last_closed is not None and len(pr):
        closed = pr[pr["_fm"] == last_closed]
        for p, b, pv in zip(closed["_prod"], closed["_bu"], closed["prior_value"], strict=True):
            # cohort = SKUs this run publishes (a dropped SKU must not dilute the rate)
            if pd.isna(pv) or (p, b) not in current_keys:
                continue
            trigger_cohort += 1
            actual = float(actuals_closed.get((p, b), 0.0))
            if abs(actual - float(pv)) / max(abs(actual), 1.0) > TRIGGER_THRESHOLD:
                triggered.add((p, b))

    # ---- d_eff + reason per published row ------------------------------------
    d_eff, reasons = [], []
    for p, b, h, prior_value, prior_run in zip(
        pub["_prod"], pub["_bu"], pub["horizon"], pub["prior_value"], pub["prior_run_id"], strict=True
    ):
        k = (p, b)
        if not enabled:
            r = REASON_DISABLED
        elif run_mismatch is not None:
            r = REASON_HORIZON_MISMATCH
        elif ignore_prior:
            r = REASON_IGNORED_PRIOR
        elif pd.isna(h) or lin4_weight(int(h)) <= 0.0:
            r = REASON_BEYOND_HORIZON  # h >= 4: lin4 weight is 0, nothing to anchor
        elif pd.isna(prior_value):
            r = REASON_NO_PRIOR
        elif prior_run in anchor_untrusted:
            r = anchor_untrusted[prior_run]
        elif k in exempt:
            r = REASON_EXEMPT
        elif k in triggered:
            r = REASON_TRIGGER
        else:
            r = REASON_DAMPED
        reasons.append(r)
        d_eff.append(lin4_weight(int(h)) if r == REASON_DAMPED else 0.0)
    pub["d_eff"] = d_eff
    pub["reason"] = reasons
    pub["published_value"] = np.where(
        pub["reason"] == REASON_DAMPED,
        (1.0 - pub["d_eff"]) * pub["raw_value"] + pub["d_eff"] * pub["prior_value"],
        pub["raw_value"],
    )

    # ---- write back onto the published rows only ------------------------------
    idx = out.index[pub_mask]
    offset = pub["published_value"].to_numpy() - pub["raw_value"].to_numpy()
    out.loc[idx, "forecast_value"] = pub["published_value"].to_numpy()
    for ci in ("lower_ci", "upper_ci"):
        if ci in out.columns:
            # recentred raw-model interval, NOT calibrated for the damped point
            out.loc[idx, ci] = pd.to_numeric(out.loc[idx, ci], errors="coerce").to_numpy() + offset

    audit = pd.DataFrame(
        {
            "run_id": rid,
            "product_code": out.loc[idx, "product_id" if "product_id" in out else "product_code"].to_numpy(),
            "bu_code": out.loc[idx, "bu_id" if "bu_id" in out else "bu_code"].to_numpy(),
            "forecast_month": pub["_fm"].dt.date.to_numpy(),
            "horizon": pd.to_numeric(pub["horizon"], errors="coerce").to_numpy(),
            "model_type": pub["model_type"].to_numpy(),
            "raw_value": pub["raw_value"].to_numpy(),
            "prior_value": pub["prior_value"].to_numpy(),
            "prior_run_id": pub["prior_run_id"].to_numpy(),
            "d_eff": pub["d_eff"].to_numpy(),
            "published_value": pub["published_value"].to_numpy(),
            "reason": pub["reason"].to_numpy(),
            "stabilizer_version": STABILIZER_VERSION,
        }
    )

    # ---- summary (report-only monitoring) -------------------------------------
    h13 = pub[(pd.to_numeric(pub["horizon"], errors="coerce") <= 3) & pub["prior_value"].notna()]
    rev_raw = _relative_revision(h13["raw_value"], h13["prior_value"]).dropna()
    rev_pub = _relative_revision(h13["published_value"], h13["prior_value"]).dropna()
    first_month = pub.sort_values("_fm").drop_duplicates(["_prod", "_bu"])
    matched = first_month[first_month["prior_model_type"].notna()]
    flips = int((matched["model_type"].astype(str).str.upper()
                 != matched["prior_model_type"].astype(str).str.upper()).sum())
    med_raw = float(rev_raw.median()) if len(rev_raw) else None
    med_pub = float(rev_pub.median()) if len(rev_pub) else None
    summary = {
        "run_id": rid,
        "stabilizer_version": STABILIZER_VERSION,
        "enabled": enabled,
        "run_mismatch": run_mismatch,
        "last_closed_month": str(last_closed.date()) if last_closed is not None else None,
        "horizon_column_disagreements": horizon_disagreements,
        "published_rows": int(len(pub)),
        "series": int(pub[["_prod", "_bu"]].drop_duplicates().shape[0]),
        "reasons": {k: int(v) for k, v in pub["reason"].value_counts().sort_index().items()},
        "trigger_cohort": trigger_cohort,
        "trigger_fired": len(triggered),
        "trigger_fire_rate": (len(triggered) / trigger_cohort) if trigger_cohort else None,
        "h13_median_abs_revision_raw": med_raw,
        "h13_median_abs_revision_published": med_pub,
        "h13_revision_reduction": (1.0 - med_pub / med_raw) if med_raw and med_pub is not None else None,
        "series_flip_rate_matched": (flips / len(matched)) if len(matched) else None,
        "series_without_prior": int(first_month["prior_model_type"].isna().sum()),
        "anchor_runs": sorted({r for r in pub["prior_run_id"].dropna().unique()}),
        "anchor_runs_untrusted": dict(sorted(anchor_untrusted.items())),
    }
    return StabilizerResult(forecast=out, audit=audit, summary=summary)


def load_exempt_series(path) -> set[tuple[str, str]]:
    """(normalized product, bu) pairs that always publish raw; CSV columns
    product_code, bu_code (extra columns ignored)."""
    df = pd.read_csv(path, dtype=str)
    return {(normalize_code(p), normalize_bu(b)) for p, b in zip(df["product_code"], df["bu_code"], strict=True)}


def classify_anchor_run(
    run_id: str,
    gate_notes: Optional[dict],
    published: bool,
    incident_runs: set[str],
    trusted_pre_feature_runs: set[str],
) -> Optional[str]:
    """Bad-prior escape for one anchor run. Returns None when the run may anchor,
    else REASON_BAD_PRIOR / REASON_UNTRUSTED_PRIOR.

    * manual incident registry -> bad (always wins);
    * post-feature run (it wrote an ``input_gates`` record): bad if that record
      lists a failed input check or a blocking override; untrusted if its
      values were never exported to marketing (held and not released, or the
      export skipped);
    * pre-feature run (no record): untrusted unless explicitly trust-reviewed
      into ``trusted_pre_feature_runs``.
    A configured 'warn' policy is NOT an incident (Codex review 2026-11-02 #4).
    """
    if run_id in incident_runs:
        return REASON_BAD_PRIOR
    if gate_notes is None:
        return None if run_id in trusted_pre_feature_runs else REASON_UNTRUSTED_PRIOR
    if gate_notes.get("failed_checks") or gate_notes.get("blocking_overrides"):
        return REASON_BAD_PRIOR
    if gate_notes.get("_record_status", "SUCCESS") != "SUCCESS":
        # written RUNNING before the load and never confirmed: the attempt that left
        # this record is not provably the one whose rows are loaded
        return REASON_UNTRUSTED_PRIOR
    if not published:
        return REASON_UNTRUSTED_PRIOR
    return None


def previous_cycle_month(run_id: str) -> Optional[date]:
    d = parse_run_date(run_id)
    return add_months(month_floor(d), -1) if d else None
