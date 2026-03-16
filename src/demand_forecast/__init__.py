"""Demand forecast shared package.

Provides reusable utilities consumed by script entrypoints in `scripts/`.
"""

from .config import (
    AppConfig,
    SqlConnectionConfig,
    load_app_config,
    load_sql_defaults,
)
from .data_prep import (
    aggregate_monthly_duplicates,
    coerce_month_start,
    load_summary_report,
    merge_summary_regressors,
    normalize_code,
)
from .exog import (
    build_feature_frame,
    build_future_frame,
    filter_pipeline_product,
    filter_summary_product,
    load_pipeline_history,
    load_sf_product_reference,
    month_start,
    normalize_key,
    parse_close_date,
    parse_snapshot_month,
)
from .metrics import (
    assign_recency_weights,
    compute_wape,
    month_diff,
    rolling_origin_cv_sba,
    safe_mae,
    safe_mae_finite,
    safe_nanmean,
    safe_rmse,
    sba_forecast_value,
    weighted_mae,
)
from .paths import REPO_ROOT
from .runtime_paths import (
    create_run_dir,
    publish_to_processed,
    resolve_input_file,
    resolve_optional_input_file,
)

__all__ = [
    "REPO_ROOT",
    "aggregate_monthly_duplicates",
    "coerce_month_start",
    "load_summary_report",
    "merge_summary_regressors",
    "normalize_code",
    "assign_recency_weights",
    "compute_wape",
    "month_diff",
    "rolling_origin_cv_sba",
    "safe_mae",
    "safe_mae_finite",
    "safe_nanmean",
    "safe_rmse",
    "sba_forecast_value",
    "weighted_mae",
    "build_feature_frame",
    "build_future_frame",
    "filter_pipeline_product",
    "filter_summary_product",
    "load_pipeline_history",
    "load_sf_product_reference",
    "month_start",
    "normalize_key",
    "parse_close_date",
    "parse_snapshot_month",
    "create_run_dir",
    "publish_to_processed",
    "resolve_input_file",
    "resolve_optional_input_file",
    "AppConfig",
    "SqlConnectionConfig",
    "load_app_config",
    "load_sql_defaults",
]
