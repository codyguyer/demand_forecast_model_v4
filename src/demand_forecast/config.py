from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from .paths import CONFIG_DIR, REPO_ROOT


@dataclass(frozen=True)
class SqlConnectionConfig:
    server: Optional[str] = None
    database: str = "Forecast_Database"
    driver: str = "ODBC Driver 17 for SQL Server"
    manifest: str = "db_architecture/source_manifest.json"

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "SqlConnectionConfig":
        return cls(
            server=_to_optional_str(raw.get("server")),
            database=str(raw.get("database", "Forecast_Database")).strip(),
            driver=str(raw.get("driver", "ODBC Driver 17 for SQL Server")).strip(),
            manifest=str(raw.get("manifest", "db_architecture/source_manifest.json")).strip(),
        )


@dataclass(frozen=True)
class PathsConfig:
    data_root: str = "data"
    data_raw: str = "data/raw"
    data_interim: str = "data/interim"
    data_processed: str = "data/processed"
    outputs_root: str = "outputs"

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "PathsConfig":
        return cls(
            data_root=_to_required_str(raw, "data_root", "data"),
            data_raw=_to_required_str(raw, "data_raw", "data/raw"),
            data_interim=_to_required_str(raw, "data_interim", "data/interim"),
            data_processed=_to_required_str(raw, "data_processed", "data/processed"),
            outputs_root=_to_required_str(raw, "outputs_root", "outputs"),
        )


@dataclass(frozen=True)
class RocvConfig:
    horizon: int = 1
    minimum_observations: int = 24
    default_splits: int = 3

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "RocvConfig":
        return cls(
            horizon=_to_int(raw, "horizon", 1),
            minimum_observations=_to_int(raw, "minimum_observations", 24),
            default_splits=_to_int(raw, "default_splits", 3),
        )


@dataclass(frozen=True)
class ModelSelectionConfig:
    mae_tolerance: float = 0.20
    rmse_tolerance: float = 0.20
    rocv_hard_multiplier: float = 1.50

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "ModelSelectionConfig":
        return cls(
            mae_tolerance=_to_float(raw, "mae_tolerance", 0.20),
            rmse_tolerance=_to_float(raw, "rmse_tolerance", 0.20),
            rocv_hard_multiplier=_to_float(raw, "rocv_hard_multiplier", 1.50),
        )


@dataclass(frozen=True)
class PipelineDefaultsConfig:
    forecast_horizon: int = 12
    test_horizon: int = 12
    minimum_observations_total: int = 30
    rocv: RocvConfig = RocvConfig()
    model_selection: ModelSelectionConfig = ModelSelectionConfig()

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "PipelineDefaultsConfig":
        return cls(
            forecast_horizon=_to_int(raw, "forecast_horizon", 12),
            test_horizon=_to_int(raw, "test_horizon", 12),
            minimum_observations_total=_to_int(raw, "minimum_observations_total", 30),
            rocv=RocvConfig.from_dict(_as_dict(raw.get("rocv"))),
            model_selection=ModelSelectionConfig.from_dict(_as_dict(raw.get("model_selection"))),
        )


@dataclass(frozen=True)
class AppConfig:
    environment: str
    sql: SqlConnectionConfig
    paths: PathsConfig
    pipeline: PipelineDefaultsConfig


def load_sql_connection_from_file(path: Path) -> SqlConnectionConfig:
    payload = _load_json_file(path)
    return SqlConnectionConfig.from_dict(payload)


def load_default_sql_connection() -> SqlConnectionConfig:
    return load_sql_defaults()


def load_sql_defaults(
    environment: Optional[str] = None,
    config_dir: Path = CONFIG_DIR,
    local_sql_path: Optional[Path] = None,
) -> SqlConnectionConfig:
    app_cfg = load_app_config(
        environment=environment,
        config_dir=config_dir,
        local_sql_path=local_sql_path,
    )
    return app_cfg.sql


def load_app_config(
    environment: Optional[str] = None,
    config_dir: Path = CONFIG_DIR,
    local_sql_path: Optional[Path] = None,
) -> AppConfig:
    env_name = (environment or os.getenv("DEMAND_FORECAST_ENV", "dev")).strip() or "dev"

    base_path = config_dir / "base.yaml"
    base_cfg = _load_yaml_file(base_path)

    pipeline_path = config_dir / "pipeline_defaults.yaml"
    pipeline_cfg = _load_yaml_file(pipeline_path) if pipeline_path.exists() else {}
    if "pipeline" not in base_cfg and pipeline_cfg:
        base_cfg["pipeline"] = pipeline_cfg

    env_path = config_dir / f"{env_name}.yaml"
    env_cfg = _load_yaml_file(env_path) if env_path.exists() else {}

    merged_cfg = _deep_merge(base_cfg, env_cfg)
    merged_cfg = _apply_env_overrides(merged_cfg)
    merged_cfg = _apply_local_sql_override(merged_cfg, local_sql_path or (REPO_ROOT / ".local" / "sql_connection.json"))

    return AppConfig(
        environment=env_name,
        sql=SqlConnectionConfig.from_dict(_as_dict(merged_cfg.get("sql"))),
        paths=PathsConfig.from_dict(_as_dict(merged_cfg.get("paths"))),
        pipeline=PipelineDefaultsConfig.from_dict(_as_dict(merged_cfg.get("pipeline"))),
    )


def _load_json_file(path: Path) -> Dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"Expected object in JSON config: {path}")
    return payload


def _load_yaml_file(path: Path) -> Dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore

        payload = yaml.safe_load(text) or {}
        if not isinstance(payload, dict):
            raise ValueError(f"Expected object in YAML config: {path}")
        return payload
    except ModuleNotFoundError:
        return _parse_minimal_yaml(text)


def _parse_minimal_yaml(text: str) -> Dict[str, Any]:
    root: Dict[str, Any] = {}
    stack: list[tuple[int, Dict[str, Any]]] = [(-1, root)]

    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue

        indent = len(line) - len(line.lstrip(" "))
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()

        current = stack[-1][1]
        stripped = line.strip()
        if ":" not in stripped:
            raise ValueError(f"Invalid YAML line: {raw_line}")

        key, raw_value = stripped.split(":", 1)
        key = key.strip()
        raw_value = raw_value.strip()
        if not key:
            raise ValueError(f"Invalid YAML key in line: {raw_line}")

        if raw_value == "":
            child: Dict[str, Any] = {}
            current[key] = child
            stack.append((indent, child))
        else:
            current[key] = _parse_yaml_scalar(raw_value)

    return root


def _parse_yaml_scalar(raw: str) -> Any:
    if raw in {"null", "Null", "NULL", "~"}:
        return None
    if raw in {"true", "True", "TRUE"}:
        return True
    if raw in {"false", "False", "FALSE"}:
        return False
    if re.fullmatch(r"-?\d+", raw):
        return int(raw)
    if re.fullmatch(r"-?\d+\.\d+", raw):
        return float(raw)
    if (raw.startswith('"') and raw.endswith('"')) or (raw.startswith("'") and raw.endswith("'")):
        return raw[1:-1]
    return raw


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(value, Mapping):
            merged[key] = _deep_merge(dict(merged[key]), dict(value))
        else:
            merged[key] = value
    return merged


def _apply_env_overrides(cfg: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(cfg)
    sql_cfg = _as_dict(merged.get("sql"))
    paths_cfg = _as_dict(merged.get("paths"))

    sql_env_map = {
        "DEMAND_FORECAST_SQL_SERVER": "server",
        "DEMAND_FORECAST_SQL_DATABASE": "database",
        "DEMAND_FORECAST_SQL_DRIVER": "driver",
        "DEMAND_FORECAST_SQL_MANIFEST": "manifest",
    }
    path_env_map = {
        "DEMAND_FORECAST_DATA_ROOT": "data_root",
        "DEMAND_FORECAST_DATA_RAW": "data_raw",
        "DEMAND_FORECAST_DATA_INTERIM": "data_interim",
        "DEMAND_FORECAST_DATA_PROCESSED": "data_processed",
        "DEMAND_FORECAST_OUTPUTS_ROOT": "outputs_root",
    }

    for env_key, cfg_key in sql_env_map.items():
        val = _to_optional_str(os.getenv(env_key))
        if val is not None:
            sql_cfg[cfg_key] = val

    for env_key, cfg_key in path_env_map.items():
        val = _to_optional_str(os.getenv(env_key))
        if val is not None:
            paths_cfg[cfg_key] = val

    merged["sql"] = sql_cfg
    merged["paths"] = paths_cfg
    return merged


def _apply_local_sql_override(cfg: Dict[str, Any], path: Path) -> Dict[str, Any]:
    merged = dict(cfg)
    if not path.exists():
        return merged

    try:
        local = _load_json_file(path)
    except Exception:
        return merged

    sql_cfg = _as_dict(merged.get("sql"))
    for key in ("server", "database", "driver"):
        val = _to_optional_str(local.get(key))
        if val is not None:
            sql_cfg[key] = val
    merged["sql"] = sql_cfg
    return merged


def _to_optional_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _to_required_str(raw: Dict[str, Any], key: str, default: str) -> str:
    value = _to_optional_str(raw.get(key, default))
    if value is None:
        raise ValueError(f"Missing required config value: {key}")
    return value


def _to_int(raw: Dict[str, Any], key: str, default: int) -> int:
    val = raw.get(key, default)
    try:
        return int(val)
    except Exception as ex:
        raise ValueError(f"Invalid integer config for '{key}': {val}") from ex


def _to_float(raw: Dict[str, Any], key: str, default: float) -> float:
    val = raw.get(key, default)
    try:
        return float(val)
    except Exception as ex:
        raise ValueError(f"Invalid float config for '{key}': {val}") from ex


def _as_dict(value: Any) -> Dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}
