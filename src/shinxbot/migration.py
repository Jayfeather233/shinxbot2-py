"""One-way, non-destructive import of legacy shinxbot2 configuration.

Sources can be a legacy working directory (the one containing ``config/`` and
``resource/``) or an AES-encrypted backup ZIP made by the C++ bot.  Existing
originals are never modified.  Unknown/non-default plugin data is preserved
under ``data/migration/unmapped`` instead of being silently dropped.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import pyzipper

from shinxbot.config import AppConfig
from shinxbot.errors import MigrationError
from shinxbot.paths import RuntimePaths
from shinxbot.storage import write_json


class LegacySource:
    def names(self) -> list[str]:
        raise NotImplementedError

    def read_bytes(self, name: str) -> bytes:
        raise NotImplementedError

    def copy_to(self, name: str, destination: Path) -> None:
        raise NotImplementedError


class DirectorySource(LegacySource):
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).expanduser().resolve()
        if not self.root.is_dir():
            raise MigrationError(f"旧版目录不存在：{self.root}")

    def names(self) -> list[str]:
        result = []
        for path in self.root.rglob("*"):
            if path.is_file() and not path.is_symlink():
                result.append(path.relative_to(self.root).as_posix())
        return sorted(result)

    def read_bytes(self, name: str) -> bytes:
        return (self.root / PurePosixPath(name)).read_bytes()

    def copy_to(self, name: str, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self.root / PurePosixPath(name), destination)


class ZipSource(LegacySource):
    def __init__(self, archive: str | Path, password: str = "") -> None:
        self.archive = Path(archive).expanduser().resolve()
        if not self.archive.is_file():
            raise MigrationError(f"备份文件不存在：{self.archive}")
        self.password = password
        try:
            self._zip = pyzipper.AESZipFile(self.archive)
        except Exception as exc:
            raise MigrationError(f"无法打开备份：{exc}") from exc
        if password:
            self._zip.setpassword(password.encode("utf-8"))
        self._names = []
        for info in self._zip.infolist():
            if info.is_dir() or info.filename.endswith("/"):
                continue
            name = info.filename
            if not self._safe_name(name):
                self._zip.close()
                raise MigrationError(f"备份包含不安全的条目路径：{name!r}")
            self._names.append(name)

    @staticmethod
    def _safe_name(name: str) -> bool:
        if not name or "\x00" in name or "\\" in name or name.startswith("/"):
            return False
        parts = name.split("/")
        if any(part in {"", ".", ".."} or ":" in part for part in parts):
            return False
        return True

    def names(self) -> list[str]:
        return list(self._names)

    def read_bytes(self, name: str) -> bytes:
        try:
            return self._zip.read(name)
        except Exception as exc:
            raise MigrationError(f"无法从备份读取 {name}: {exc}") from exc

    def copy_to(self, name: str, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self._zip.open(name) as source, destination.open("wb") as target:
                shutil.copyfileobj(source, target, length=1024 * 1024)
        except Exception as exc:
            raise MigrationError(f"无法从备份解压 {name}: {exc}") from exc

    def close(self) -> None:
        self._zip.close()


@dataclass
class MigrationReport:
    target_root: Path
    config_written: bool = False
    registry_written: bool = False
    groups_written: bool = False
    enabled: list[str] = field(default_factory=list)
    copied: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    unmapped: list[str] = field(default_factory=list)
    dry_run: bool = False

    def summary(self) -> str:
        lines = [
            f"{'[演练] ' if self.dry_run else ''}迁移目标：{self.target_root}",
            f"核心配置：{'将写入' if self.config_written else '未写入（已存在或跳过）'}",
            f"插件注册表：{'将写入' if self.registry_written else '未写入（已存在或跳过）'}",
            f"群插件策略：{'将写入' if self.groups_written else '未写入（无旧数据或已存在）'}",
            f"启用插件（{len(self.enabled)}）："
            + ("、".join(self.enabled) if self.enabled else "（无）"),
            f"已导入文件：{len(self.copied)}    保留未映射：{len(self.unmapped)}    跳过：{len(self.skipped)}",
        ]
        if self.unmapped:
            lines.append("未映射数据（已保留到 data/migration/unmapped）：")
            for name in self.unmapped[:20]:
                lines.append("  " + name)
            if len(self.unmapped) > 20:
                lines.append(f"  … 另有 {len(self.unmapped) - 20} 项")
        if self.warnings:
            lines.append("提示：")
            lines += ["  " + warning for warning in self.warnings[:20]]
        return "\n".join(lines)


_DATA_PLUGINS = {"warn_recorder", "informer", "op_gray", "cat"}
_LEGACY_FEATURE_RENAMES = {"forwarder": "msg_forwarder"}
_IGNORED_RESOURCE_PREFIXES = ("resource/download/", "resource/r_color/")
_BUILTIN_NAMES = {
    "NGgame",
    "auto114",
    "auto_approve",
    "bilidecode",
    "birthday",
    "cat",
    "dice",
    "forwardgenerator",
    "fudu",
    "gemini",
    "getJapaneseImage",
    "guessletter",
    "guessmap",
    "hhsh",
    "httpcats",
    "img",
    "img_fun",
    "informer",
    "luck",
    "memberchangef",
    "msg_forwarder",
    "nativeQuery",
    "nonogram",
    "ocr",
    "op_gray",
    "openai",
    "original",
    "randomReply",
    "random_color",
    "recall",
    "responder",
    "warn_recorder",
    "friendadd",
    "groupinvite",
    "memberchange",
    "poke",
    "talkative",
}
_EVENT_BUILTINS = {"friendadd", "groupinvite", "memberchange", "poke", "talkative"}
_FUNCTION_BUILTINS = _BUILTIN_NAMES - _EVENT_BUILTINS


def _decode_json(data: bytes, default: Any) -> Any:
    if not data:
        return default
    try:
        return json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return default


def _int_list(value: Any) -> list[int]:
    result: list[int] = []
    if isinstance(value, list):
        for item in value:
            try:
                number = int(item)
            except (TypeError, ValueError):
                continue
            if number > 0:
                result.append(number)
    return sorted(set(result))


def migrate_legacy(
    source: LegacySource,
    paths: RuntimePaths,
    *,
    overwrite: bool = False,
    copy_resources: bool = True,
    dry_run: bool = False,
) -> MigrationReport:
    report = MigrationReport(target_root=paths.root, dry_run=dry_run)
    target_root = paths.root.resolve()
    if isinstance(source, DirectorySource):
        source_root = source.root.resolve()
        if target_root == source_root or target_root.is_relative_to(source_root):
            raise MigrationError(
                "迁移目标不能是旧版目录本身或其子目录；请指定独立的新项目目录，原始数据不会被修改"
            )
    names = set(source.names())
    if "config" not in {name.split("/", 1)[0] for name in names}:
        raise MigrationError("来源中没有 config/，无法识别为 shinxbot2 数据")

    # ------------------------------------------------------------ core config
    config = AppConfig()
    if "config/port.txt" in names:
        try:
            raw = source.read_bytes("config/port.txt").decode("utf-8-sig", errors="replace")
            tokens = raw.split()
            if len(tokens) >= 3:
                api_port = int(tokens[0])
                listen_port = int(tokens[1])
                token = tokens[2]
                if not (1 <= api_port <= 65535 and 0 <= listen_port <= 65535):
                    raise ValueError("port out of range")
                config.onebot.api_base = f"http://127.0.0.1:{api_port}"
                config.onebot.listen_port = listen_port
                config.onebot.access_token = token
            else:
                report.warnings.append("config/port.txt 格式不完整，沿用默认连接设置")
        except (ValueError, IndexError) as exc:
            report.warnings.append(f"无法解析 config/port.txt：{exc}")
    if "config/core/op_list.json" in names:
        config.admin.operators = _int_list(
            _decode_json(source.read_bytes("config/core/op_list.json"), [])
        )
    if "config/core/recover.json" in names:
        recover = _decode_json(source.read_bytes("config/core/recover.json"), {})
        if isinstance(recover, dict) and isinstance(recover.get("commands"), list):
            config.recovery.commands = [
                str(item) for item in recover["commands"] if isinstance(item, (str, int, float))
            ]
    config_path = paths.config_file
    if not config_path.exists() or overwrite:
        report.config_written = True
        if not dry_run:
            paths.ensure_runtime_dirs()
            config.save(config_path)
    else:
        report.skipped.append("config/shinxbot.toml（已存在；如需覆盖加 --overwrite）")

    # ------------------------------------------------------- enabled plugins
    enabled: list[str] = []
    if "config/core/module_load.json" in names:
        module_load = _decode_json(source.read_bytes("config/core/module_load.json"), {})
        if isinstance(module_load, dict):
            functions = module_load.get("functions")
            events = module_load.get("events")
            fn_list = [str(x) for x in functions] if isinstance(functions, list) else []
            ev_list = [str(x) for x in events] if isinstance(events, list) else []
            if isinstance(functions, list) and fn_list:
                for item in fn_list:
                    if item in _EVENT_BUILTINS:
                        report.warnings.append(
                            f"module_load.functions 中的 {item!r} 是事件插件，已忽略"
                        )
                    else:
                        enabled.append(item)
            else:
                # Original C++ treated an empty enabled set as "load everything".
                enabled += sorted(_FUNCTION_BUILTINS)
            if isinstance(events, list) and ev_list:
                for item in ev_list:
                    if item in _FUNCTION_BUILTINS:
                        report.warnings.append(
                            f"module_load.events 中的 {item!r} 是功能插件，已忽略"
                        )
                    else:
                        enabled.append(item)
            else:
                enabled += sorted(_EVENT_BUILTINS)
    else:
        enabled = sorted(_BUILTIN_NAMES)
    seen: set[str] = set()
    cleaned: list[str] = []
    for name in enabled:
        if name in seen:
            continue
        seen.add(name)
        if name in _BUILTIN_NAMES:
            cleaned.append(name)
        else:
            report.warnings.append(f"旧 module_load 中的 {name!r} 不是默认 Python 插件，未自动启用")
    report.enabled = cleaned
    registry_path = paths.core_data_dir / "plugins.json"
    if not registry_path.exists() or overwrite:
        if not dry_run:
            write_json(
                registry_path,
                {"version": 1, "enabled": cleaned, "external": {}},
                pretty=True,
            )
        report.registry_written = True
    else:
        report.skipped.append("data/core/plugins.json（已存在）")

    # ------------------------------------------------- legacy group policies
    groups: dict[str, Any] = {}
    if "config/core/blocklist.json" in names:
        raw_policies = _decode_json(source.read_bytes("config/core/blocklist.json"), {})
        if isinstance(raw_policies, dict):
            for key, value in raw_policies.items():
                try:
                    gid = int(key)
                except (TypeError, ValueError):
                    report.warnings.append(f"blocklist.json 中无效的群号 {key!r} 已忽略")
                    continue
                if gid <= 0 or not isinstance(value, dict):
                    continue
                old_mode = value.get("mode", True)
                if isinstance(old_mode, bool):
                    mode = "blocklist" if old_mode else "whitelist"
                elif old_mode in {"blocklist", "whitelist"}:
                    mode = old_mode
                else:
                    mode = "blocklist"
                raw_block = value.get("block")
                raw_white = value.get("white")
                block = sorted(
                    {str(item) for item in raw_block if isinstance(item, str)}
                    if isinstance(raw_block, list)
                    else set()
                )
                white = sorted(
                    {str(item) for item in raw_white if isinstance(item, str)}
                    if isinstance(raw_white, list)
                    else set()
                )
                groups[str(gid)] = {"mode": mode, "block": block, "white": white}
        elif raw_policies:
            report.warnings.append("blocklist.json 格式无效，未迁移群策略")
    groups_path = paths.core_data_dir / "groups.json"
    if "config/core/blocklist.json" in names and (not groups_path.exists() or overwrite):
        report.groups_written = True
        if not dry_run:
            write_json(groups_path, groups, pretty=True)
    elif groups_path.exists():
        report.skipped.append("data/core/groups.json（已存在）")

    # ------------------------------------------------------ feature data map
    def _copy(name: str, destination: Path) -> None:
        resolved = destination.resolve()
        if not resolved.is_relative_to(target_root):
            raise MigrationError(f"迁移目标越界：{name!r} -> {resolved}")
        if destination.exists() and not overwrite:
            report.skipped.append(str(destination.relative_to(paths.root)))
            return
        if not dry_run:
            source.copy_to(name, destination)
        report.copied.append(str(destination.relative_to(paths.root)))

    for name in sorted(names):
        if name.startswith("config/features/"):
            rest = name[len("config/features/") :]
            parts = rest.split("/", 1)
            if len(parts) != 2 or not parts[1]:
                continue
            feature, relative = parts
            if feature == "gpt3_5":
                destination = paths.plugin_data_dir / "openai" / "gpt3_5" / relative
                _copy(name, destination)
            elif feature in _LEGACY_FEATURE_RENAMES or feature in (_BUILTIN_NAMES - {"gpt3_5"}):
                plugin = _LEGACY_FEATURE_RENAMES.get(feature, feature)
                if feature in _DATA_PLUGINS:
                    destination = paths.plugin_data_dir / plugin / relative
                else:
                    destination = paths.plugin_config_dir / plugin / relative
                _copy(name, destination)
            else:
                destination = (
                    paths.data_dir
                    / "migration"
                    / "unmapped"
                    / "config"
                    / "features"
                    / feature
                    / relative
                )
                if dry_run:
                    report.unmapped.append(name)
                else:
                    _copy(name, destination)
                    report.unmapped.append(name)
        elif name.startswith("config/gpt3_5/"):
            relative = name[len("config/gpt3_5/") :]
            destination = paths.plugin_data_dir / "openai" / "gpt3_5" / relative
            _copy(name, destination)
        elif name.startswith("resource/"):
            if not copy_resources:
                continue
            if name.startswith(_IGNORED_RESOURCE_PREFIXES):
                report.skipped.append(name)
                continue
            destination = paths.root / PurePosixPath(name)
            _copy(name, destination)
    # Avoid listing unmapped twice on dry runs.
    report.unmapped = sorted(set(report.unmapped))
    return report


def migrate_from_directory(
    legacy_root: str | Path,
    paths: RuntimePaths,
    **kwargs: Any,
) -> MigrationReport:
    return migrate_legacy(DirectorySource(legacy_root), paths, **kwargs)


def migrate_from_backup(
    archive: str | Path,
    password: str,
    paths: RuntimePaths,
    **kwargs: Any,
) -> MigrationReport:
    source = ZipSource(archive, password)
    try:
        return migrate_legacy(source, paths, **kwargs)
    finally:
        source.close()


__all__ = [
    "DirectorySource",
    "LegacySource",
    "MigrationReport",
    "ZipSource",
    "migrate_from_backup",
    "migrate_from_directory",
    "migrate_legacy",
]
