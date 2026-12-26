"""Filesystem layout.

All paths are relative to one bot root (normally the current working
directory), so a deployment can be relocated as a single directory.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class RuntimePaths:
    root: Path

    @classmethod
    def at(cls, root: str | Path | None = None) -> RuntimePaths:
        return cls(Path(root or Path.cwd()).expanduser().resolve())

    @property
    def config_dir(self) -> Path:
        return self.root / "config"

    @property
    def config_file(self) -> Path:
        return self.config_dir / "shinxbot.toml"

    @property
    def data_dir(self) -> Path:
        return self.root / "data"

    @property
    def resource_dir(self) -> Path:
        return self.root / "resource"

    @property
    def log_dir(self) -> Path:
        return self.root / "log"

    @property
    def backup_dir(self) -> Path:
        return self.root / "backup"

    @property
    def plugin_dir(self) -> Path:
        return self.root / "plugins"

    @property
    def core_data_dir(self) -> Path:
        return self.data_dir / "core"

    @property
    def plugin_config_dir(self) -> Path:
        return self.config_dir / "plugins"

    @property
    def plugin_data_dir(self) -> Path:
        return self.data_dir / "plugins"

    def ensure_runtime_dirs(self) -> None:
        for directory in (
            self.config_dir,
            self.data_dir,
            self.resource_dir,
            self.log_dir,
            self.backup_dir,
            self.plugin_dir,
            self.plugin_config_dir,
            self.plugin_data_dir,
            self.core_data_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)


__all__ = ["RuntimePaths"]
