"""Typed application configuration (``config/shinxbot.toml``).

Environment variables use the ``SHINXBOT_`` prefix and ``__`` for nesting,
for example ``SHINXBOT_ONEBOT__API_BASE`` or ``SHINXBOT_ADMIN__OPERATORS='[1,2]'``.
Plugin-specific configuration lives under ``config/plugins/<name>/``.
"""

from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import tomli_w
from pydantic import BaseModel, ConfigDict, Field, field_validator

from shinxbot.errors import ConfigError
from shinxbot.paths import RuntimePaths


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class OneBotConfig(StrictModel):
    api_base: str = "http://127.0.0.1:3001"
    access_token: str = ""
    # Optional shared secret required on incoming event POSTs. When set, the
    # sender must present `Authorization: Bearer <token>` or X-ShinxBot-Token.
    event_token: str = ""
    # Loopback by default: only a local OneBot process can submit events. Set
    # 0.0.0.0 explicitly (and configure event_token) for cross-host delivery.
    listen_host: str = "127.0.0.1"
    listen_port: int = Field(default=8080, ge=0, le=65535)
    request_timeout: float = Field(default=600.0, gt=0)
    # File uploads to QQ can legitimately take many minutes (e.g. /backup).
    # They use this separate budget instead of the normal API timeout.
    file_transfer_timeout_seconds: float = Field(default=1800.0, gt=0)

    @field_validator("api_base")
    @classmethod
    def _strip_api_base(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not value.startswith(("http://", "https://")):
            raise ValueError("onebot.api_base must start with http:// or https://")
        return value


class BotConfig(StrictModel):
    timezone: str = "Asia/Shanghai"
    name: str = "shinxbot"

    @field_validator("timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone: {value}") from exc
        return value


class AdminConfig(StrictModel):
    operators: list[int] = Field(default_factory=list)

    @field_validator("operators")
    @classmethod
    def _positive_ids(cls, value: list[int]) -> list[int]:
        result = []
        for item in value:
            number = int(item)
            if number <= 0:
                raise ValueError("operator ids must be positive integers")
            result.append(number)
        return sorted(set(result))


class RecoveryConfig(StrictModel):
    enabled: bool = True
    timeout_hours: float = Field(default=8.0, gt=0)
    check_interval_seconds: float = Field(default=60.0, gt=0)
    commands: list[str] = Field(default_factory=list)


class BackupConfig(StrictModel):
    enabled: bool = True
    password: str = ""  # empty means "use the bot QQ number", matching C++ behaviour
    include_config: bool = True


class PluginsConfig(StrictModel):
    allow_file_git_urls: bool = False
    git_timeout_seconds: float = Field(default=180.0, gt=0)
    # Cooperative per-handler guard for async plugin waits. It cannot
    # pre-empt synchronous CPU loops; those need process isolation.
    # Set 0 to disable globally; a plugin may override or disable it itself.
    handler_timeout_seconds: float = Field(default=120.0, ge=0)


class AppConfig(StrictModel):
    bot: BotConfig = Field(default_factory=BotConfig)
    onebot: OneBotConfig = Field(default_factory=OneBotConfig)
    admin: AdminConfig = Field(default_factory=AdminConfig)
    recovery: RecoveryConfig = Field(default_factory=RecoveryConfig)
    backup: BackupConfig = Field(default_factory=BackupConfig)
    plugins: PluginsConfig = Field(default_factory=PluginsConfig)

    def to_toml_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(tomli_w.dumps(self.to_toml_dict()).encode("utf-8"))


_ENV_TYPES: dict[str, Any] = {
    "onebot.listen_port": int,
    "onebot.request_timeout": float,
    "onebot.file_transfer_timeout_seconds": float,
    "admin.operators": list,
    "recovery.enabled": bool,
    "recovery.timeout_hours": float,
    "recovery.check_interval_seconds": float,
    "recovery.commands": list,
    "backup.enabled": bool,
    "plugins.allow_file_git_urls": bool,
    "plugins.git_timeout_seconds": float,
    "plugins.handler_timeout_seconds": float,
}


def _coerce_env(key: str, raw: str) -> Any:
    expected = _ENV_TYPES.get(key)
    if expected is bool:
        normalized = raw.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
        raise ValueError("expected a boolean (true/false, 1/0, yes/no, on/off)")
    if expected is int:
        try:
            return int(raw)
        except ValueError:
            raise ValueError("expected an integer") from None
    if expected is float:
        try:
            return float(raw)
        except ValueError:
            raise ValueError("expected a number") from None
    if expected is list:
        if key == "recovery.commands":
            try:
                value = json.loads(raw)
            except json.JSONDecodeError:
                return [part.strip() for part in raw.split(",") if part.strip()]
            if not isinstance(value, list):
                raise ValueError("expected a JSON array")
            return [str(item) for item in value]
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            raise ValueError("expected a JSON array") from None
        if not isinstance(value, list):
            raise ValueError("expected a JSON array")
        if key == "admin.operators":
            try:
                return [int(item) for item in value]
            except (TypeError, ValueError):
                raise ValueError("expected a JSON array of integers") from None
        return value
    return raw


def load_config(paths: RuntimePaths) -> AppConfig:
    data: dict[str, Any] = {}
    if paths.config_file.exists():
        try:
            data = tomllib.loads(paths.config_file.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ConfigError(f"无法读取配置 {paths.config_file}: {exc}") from exc
    for env_key, raw in os.environ.items():
        if not env_key.startswith("SHINXBOT_"):
            continue
        parts = env_key[len("SHINXBOT_") :].lower().split("__")
        if len(parts) != 2:
            continue
        section, field = parts
        if section not in AppConfig.model_fields or field not in getattr(
            AppConfig.model_fields[section].annotation, "model_fields", {}
        ):
            continue
        try:
            data.setdefault(section, {})[field] = _coerce_env(f"{section}.{field}", raw)
        except Exception as exc:
            # Never echo the raw value: it may be a token.
            raise ConfigError(f"环境变量 {env_key} 无效：{exc}") from exc
    try:
        return AppConfig.model_validate(data)
    except Exception as exc:  # pydantic.ValidationError; keep message short
        raise ConfigError(f"配置校验失败: {exc}") from exc


def default_config() -> AppConfig:
    return AppConfig()


def init_config(
    paths: RuntimePaths, config: AppConfig | None = None, *, force: bool = False
) -> bool:
    """Write a starter config. Returns False if it already exists."""

    if paths.config_file.exists() and not force:
        return False
    (config or default_config()).save(paths.config_file)
    return True


__all__ = [
    "AdminConfig",
    "AppConfig",
    "BackupConfig",
    "BotConfig",
    "OneBotConfig",
    "PluginsConfig",
    "RecoveryConfig",
    "default_config",
    "init_config",
    "load_config",
]
