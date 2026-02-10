import os
import tempfile
import unittest
from pathlib import Path

from src.demand_forecast.config import load_app_config, load_sql_defaults


class TestConfigLayering(unittest.TestCase):
    def test_base_and_pipeline_defaults_load(self) -> None:
        cfg = load_app_config(environment="dev", local_sql_path=Path("__missing__.json"))
        self.assertEqual(cfg.sql.database, "Forecast_Database")
        self.assertEqual(cfg.paths.data_processed, "data/processed")
        self.assertEqual(cfg.pipeline.forecast_horizon, 12)
        self.assertEqual(cfg.pipeline.rocv.default_splits, 3)

    def test_environment_yaml_overrides_base(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp)
            (cfg_dir / "base.yaml").write_text(
                "sql:\n"
                "  database: BaseDb\n"
                "  driver: BaseDriver\n"
                "paths:\n"
                "  data_root: data\n"
                "  data_raw: data/raw\n"
                "  data_interim: data/interim\n"
                "  data_processed: data/processed\n"
                "  outputs_root: outputs\n",
                encoding="utf-8",
            )
            (cfg_dir / "pipeline_defaults.yaml").write_text("forecast_horizon: 12\n", encoding="utf-8")
            (cfg_dir / "qa.yaml").write_text("sql:\n  database: QaDb\n", encoding="utf-8")
            cfg = load_app_config(environment="qa", config_dir=cfg_dir, local_sql_path=cfg_dir / ".missing.json")
            self.assertEqual(cfg.sql.database, "QaDb")
            self.assertEqual(cfg.sql.driver, "BaseDriver")

    def test_env_var_overrides_yaml(self) -> None:
        prev = os.environ.get("DEMAND_FORECAST_SQL_DATABASE")
        os.environ["DEMAND_FORECAST_SQL_DATABASE"] = "EnvDb"
        try:
            cfg = load_app_config(environment="dev", local_sql_path=Path("__missing__.json"))
            self.assertEqual(cfg.sql.database, "EnvDb")
        finally:
            if prev is None:
                os.environ.pop("DEMAND_FORECAST_SQL_DATABASE", None)
            else:
                os.environ["DEMAND_FORECAST_SQL_DATABASE"] = prev

    def test_local_sql_json_overrides_server_database_driver(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp)
            local_json = cfg_dir / "sql_connection.json"
            (cfg_dir / "base.yaml").write_text(
                "sql:\n"
                "  server: base-server\n"
                "  database: base-db\n"
                "  driver: base-driver\n"
                "paths:\n"
                "  data_root: data\n"
                "  data_raw: data/raw\n"
                "  data_interim: data/interim\n"
                "  data_processed: data/processed\n"
                "  outputs_root: outputs\n",
                encoding="utf-8",
            )
            (cfg_dir / "pipeline_defaults.yaml").write_text("forecast_horizon: 12\n", encoding="utf-8")
            local_json.write_text(
                '{\n  "server": "local-server",\n  "database": "local-db",\n  "driver": "local-driver"\n}\n',
                encoding="utf-8",
            )
            sql = load_sql_defaults(environment="dev", config_dir=cfg_dir, local_sql_path=local_json)
            self.assertEqual(sql.server, "local-server")
            self.assertEqual(sql.database, "local-db")
            self.assertEqual(sql.driver, "local-driver")


if __name__ == "__main__":
    unittest.main()
