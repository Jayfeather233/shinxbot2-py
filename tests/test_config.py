from __future__ import annotations

from pathlib import Path

from shinxbot.config import AppConfig, load_config
from shinxbot.paths import RuntimePaths


def test_transfer_budget_and_plugin_timeout_defaults():
    config = AppConfig()
    assert config.onebot.file_transfer_timeout_seconds == 1800.0
    assert config.plugins.handler_timeout_seconds == 120.0
    config.plugins.handler_timeout_seconds = 0
    assert config.plugins.handler_timeout_seconds == 0


def test_roundtrip_and_env_override(tmp_path: Path, monkeypatch):
    paths = RuntimePaths.at(tmp_path)
    config = AppConfig()
    config.onebot.listen_port = 9999
    config.onebot.api_base = "http://127.0.0.1:3333/"
    config.admin.operators = [200, 100, 100]
    config.save(paths.config_file)
    assert config.onebot.api_base == "http://127.0.0.1:3333"
    assert config.admin.operators == [100, 200]
    loaded = load_config(paths)
    assert loaded.onebot.listen_port == 9999
    assert loaded.onebot.api_base == "http://127.0.0.1:3333"
    assert loaded.admin.operators == [100, 200]
    monkeypatch.setenv("SHINXBOT_ONEBOT__LISTEN_PORT", "1234")
    monkeypatch.setenv("SHINXBOT_ADMIN__OPERATORS", "[1, 2]")
    monkeypatch.setenv("SHINXBOT_RECOVERY__ENABLED", "false")
    overridden = load_config(paths)
    assert overridden.onebot.listen_port == 1234
    assert overridden.admin.operators == [1, 2]
    assert overridden.recovery.enabled is False
