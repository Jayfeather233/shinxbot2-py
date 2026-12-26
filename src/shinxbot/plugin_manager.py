"""Plugin discovery, hot lifecycle management and Git installation."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import os
import re
import shutil
import signal
import stat
import sys
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

from shinxbot.errors import PluginError
from shinxbot.models import CommandResult
from shinxbot.plugin import Plugin, PluginContext
from shinxbot.storage import read_json, write_json

if TYPE_CHECKING:
    from shinxbot.runtime import BotRuntime

_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_SCP_GIT_RE = re.compile(r"^git@[A-Za-z0-9.-]+:[A-Za-z0-9_./-]+$")


def _remove_tree(path: Path) -> None:
    """Remove a directory tree, including read-only Git objects on Windows."""

    def _on_error(function: Any, name: str, exc: BaseException) -> None:
        if not isinstance(exc, PermissionError):
            raise exc
        os.chmod(name, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        function(name)

    shutil.rmtree(path, onexc=_on_error)


@dataclass(slots=True)
class PluginSource:
    name: str
    entry: Path
    origin: str  # "builtin" | "external"
    is_package: bool
    url: str = ""


@dataclass(slots=True)
class LoadedPlugin:
    name: str
    plugin: Plugin
    ctx: PluginContext
    module: types.ModuleType
    module_name: str
    source: PluginSource


@dataclass(slots=True)
class PluginStatus:
    name: str
    origin: str
    available: bool
    enabled: bool
    active: bool
    error: str = ""


@dataclass
class PluginManager:
    runtime: BotRuntime
    active: dict[str, LoadedPlugin] = field(default_factory=dict)
    sources: dict[str, PluginSource] = field(default_factory=dict)
    enabled: list[str] = field(default_factory=list)
    external: dict[str, dict[str, str]] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    _generation: int = 0

    # ------------------------------------------------------------- registry
    @property
    def registry_file(self) -> Path:
        return self.runtime.paths.core_data_dir / "plugins.json"

    def _load_registry(self) -> bool:
        path = self.registry_file
        if not path.exists():
            return False
        try:
            data = read_json(path, {})
        except ValueError as exc:
            self.runtime.log.error(f"cannot read plugin registry: {exc}")
            return False
        self.enabled = [str(item) for item in data.get("enabled", [])]
        self.external = {
            str(key): dict(value)
            for key, value in data.get("external", {}).items()
            if isinstance(value, dict)
        }
        return True

    def _save_registry(self) -> None:
        write_json(
            self.registry_file,
            {
                "version": 1,
                "enabled": self.enabled,
                "external": self.external,
            },
            pretty=True,
        )

    # ------------------------------------------------------------ discovery
    def _builtin_root(self) -> Path:
        import shinxbot_plugins

        return Path(shinxbot_plugins.__file__).resolve().parent

    def refresh_sources(self) -> dict[str, PluginSource]:
        sources: dict[str, PluginSource] = {}
        root = self._builtin_root()
        if root.is_dir():
            for child in sorted(root.iterdir()):
                if not child.is_dir() or child.name.startswith(("_", ".")):
                    continue
                entry = child / "__init__.py"
                if not entry.is_file():
                    single = child / "plugin.py"
                    if single.is_file():
                        entry = single
                    else:
                        continue
                sources[child.name] = PluginSource(child.name, entry, "builtin", True)
        external_root = self.runtime.paths.plugin_dir
        if external_root.is_dir():
            for child in sorted(external_root.iterdir()):
                if child.name.startswith((".", "_", "__")):
                    continue
                source: PluginSource | None = None
                if child.is_dir():
                    init = child / "__init__.py"
                    single = child / "plugin.py"
                    if init.is_file():
                        source = PluginSource(child.name, init, "external", True)
                    elif single.is_file():
                        source = PluginSource(child.name, single, "external", False)
                elif child.is_file() and child.suffix == ".py":
                    source = PluginSource(child.stem, child, "external", False)
                if source is None:
                    continue
                if source.name in sources:
                    self.runtime.log.warning(
                        f"external plugin {source.name!r} conflicts with a built-in plugin; ignored"
                    )
                    continue
                meta = self.external.get(source.name, {})
                source.url = str(meta.get("url", ""))
                sources[source.name] = source
        self.sources = sources
        return sources

    def list_status(self) -> list[PluginStatus]:
        sources = self.refresh_sources()
        names = sorted(set(sources) | set(self.active) | set(self.enabled))
        result = []
        for name in names:
            source = sources.get(name)
            result.append(
                PluginStatus(
                    name=name,
                    origin=source.origin
                    if source
                    else self.external.get(name, {}).get("origin", "missing"),
                    available=source is not None,
                    enabled=name in self.enabled,
                    active=name in self.active,
                    error=self.errors.get(name, ""),
                )
            )
        return result

    def kind_of(self, name: str) -> str | None:
        """Return ``function``/``event`` for an installed plugin without enabling it."""

        loaded = self.active.get(name)
        if loaded is not None:
            return str(getattr(type(loaded.plugin), "kind", "function"))
        source = self.refresh_sources().get(name)
        if source is None:
            return None
        module: types.ModuleType | None = None
        module_name = ""
        try:
            module, module_name = self._import_module(source)
            cls = getattr(module, "PLUGIN", None)
            return str(getattr(cls, "kind", "function")) or "function"
        except Exception:
            return None
        finally:
            if module is not None and module_name:
                self._drop_module(module_name)

    # ------------------------------------------------------------- loading
    def _safe_identifier(self, value: str) -> str:
        return re.sub(r"[^A-Za-z0-9_]", "_", value)

    def _import_module(self, source: PluginSource) -> tuple[types.ModuleType, str]:
        self._generation += 1
        # Python's timestamp-based .pyc validation can reuse stale bytecode when
        # a file is rewritten in the same second with the same size. Hot reload
        # must always execute the bytes currently on disk, so drop this
        # plugin's bytecode cache before importing a fresh module instance.
        package_dir = source.entry.parent
        for cache_dir in package_dir.rglob("__pycache__"):
            if cache_dir.is_dir():
                for cached in cache_dir.glob("*.pyc"):
                    with contextlib.suppress(OSError):
                        cached.unlink()
        importlib.invalidate_caches()
        module_name = (
            f"_shinxbot_plugin_{source.origin}_{self._safe_identifier(source.name)}_"
            f"{self._generation}"
        )
        kwargs: dict[str, Any] = {}
        if source.is_package:
            kwargs["submodule_search_locations"] = [str(source.entry.parent)]
        spec = importlib.util.spec_from_file_location(module_name, source.entry, **kwargs)
        if spec is None or spec.loader is None:
            raise PluginError(f"cannot import plugin module from {source.entry}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            self._drop_module(module_name)
            raise
        plugin_cls = getattr(module, "PLUGIN", None)
        if not isinstance(plugin_cls, type) or not issubclass(plugin_cls, Plugin):
            self._drop_module(module_name)
            raise PluginError(f"{source.entry} must export PLUGIN as a shinxbot.Plugin subclass")
        return module, module_name

    @staticmethod
    def _drop_module(module_name: str) -> None:
        for key in [
            key for key in sys.modules if key == module_name or key.startswith(module_name + ".")
        ]:
            sys.modules.pop(key, None)

    async def _instantiate(self, source: PluginSource) -> LoadedPlugin:
        ctx: PluginContext | None = None
        try:
            module, module_name = self._import_module(source)
        except Exception as exc:
            raise PluginError(f"import failed: {exc}") from exc
        try:
            plugin_cls: type[Plugin] = module.PLUGIN
            declared_name = getattr(plugin_cls, "name", "")
            if declared_name and declared_name != source.name:
                raise PluginError(
                    f"PLUGIN.name={declared_name!r} does not match plugin id {source.name!r}"
                )
            asset_name = getattr(plugin_cls, "resource_name", None) or source.name
            ctx = PluginContext(self.runtime, source.name, asset_name=asset_name, staged=True)
            plugin = plugin_cls(ctx)
            await plugin.setup()
            return LoadedPlugin(source.name, plugin, ctx, module, module_name, source)
        except BaseException as exc:
            if ctx is not None:
                with contextlib.suppress(BaseException):
                    await ctx.discard()
            self._drop_module(module_name)
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise PluginError(str(exc) or type(exc).__name__) from exc

    async def _teardown(self, loaded: LoadedPlugin) -> None:
        try:
            await loaded.ctx.cancel_tasks()
            await loaded.plugin.teardown()
        except Exception as exc:
            self.runtime.log.error(f"plugin {loaded.name} teardown error: {exc!r}")
        finally:
            try:
                await loaded.ctx.shutdown()
            finally:
                self._drop_module(loaded.module_name)

    async def load_enabled(self) -> None:
        self.refresh_sources()
        existed = self._load_registry()
        if not existed:
            self.enabled = []
            for name, source in self.sources.items():
                if source.origin == "builtin":
                    # Built-ins default to enabled; a failed import is recorded
                    # by load_enabled below and does not prevent other plugins
                    # from starting.
                    self.enabled.append(name)
            self._save_registry()
        for name in list(self.enabled):
            if name not in self.sources:
                self.runtime.log.warning(f"enabled plugin {name!r} is not installed")
                continue
            try:
                loaded = await self._instantiate(self.sources[name])
            except Exception as exc:
                self.errors[name] = str(exc)
                self.runtime.log.error(f"plugin {name} failed to load: {exc}")
                continue
            self.active[name] = loaded
            loaded.ctx._activate()
            self.errors.pop(name, None)
            self.runtime.log.info(f"Loaded {loaded.source.origin} plugin: {name}")

    async def stop_all(self) -> None:
        for name in list(self.active):
            loaded = self.active.pop(name)
            await self._teardown(loaded)

    # ------------------------------------------------------------- commands
    async def enable(self, name: str) -> CommandResult:
        self.refresh_sources()
        if name in self.active:
            return CommandResult(
                False, f"插件 {name} 已启用；如需重载代码请用 /plugin reload {name}"
            )
        source = self.sources.get(name)
        if source is None:
            return CommandResult(False, f"未找到插件：{name}（使用 /plugin list 查看可用插件）")
        try:
            loaded = await self._instantiate(source)
        except Exception as exc:
            self.errors[name] = str(exc)
            self.runtime.log.error(f"plugin {name} failed to load: {exc}")
            return CommandResult(False, f"启用插件 {name} 失败：{exc}")
        self.active[name] = loaded
        loaded.ctx._activate()
        if name not in self.enabled:
            self.enabled.append(name)
        self._save_registry()
        self.errors.pop(name, None)
        self.runtime.log.info(f"Enabled plugin: {name}")
        return CommandResult(True, f"已启用插件：{name}")

    async def disable(self, name: str) -> CommandResult:
        if name not in self.active and name not in self.enabled and name not in self.sources:
            return CommandResult(False, f"未找到插件：{name}")
        loaded = self.active.pop(name, None)
        changed = False
        if loaded is not None:
            await self._teardown(loaded)
            changed = True
        if name in self.enabled:
            self.enabled.remove(name)
            changed = True
            self._save_registry()
        self.errors.pop(name, None)
        if changed:
            self.runtime.log.info(f"Disabled plugin: {name}")
            return CommandResult(True, f"已停用插件：{name}")
        return CommandResult(False, f"插件未启用：{name}")

    async def reload_code(self, name: str) -> CommandResult:
        self.refresh_sources()
        old = self.active.get(name)
        if old is None:
            return CommandResult(False, f"插件未启用：{name}")
        source = self.sources.get(name)
        if source is None:
            return CommandResult(False, f"未找到插件源：{name}")
        try:
            new = await self._instantiate(source)
        except Exception as exc:
            self.errors[name] = str(exc)
            self.runtime.log.error(f"plugin {name} reload failed (old version kept): {exc}")
            return CommandResult(False, f"重载插件 {name} 失败，旧版本仍在运行：{exc}")
        self.active[name] = new
        await self._teardown(old)
        # Activate only after the old instance released its same-name backup
        # and progress registrations; the new candidate was staged meanwhile.
        new.ctx._activate()
        self.errors.pop(name, None)
        self.runtime.log.info(f"Hot-reloaded plugin: {name}")
        return CommandResult(True, f"已热重载插件：{name}")

    async def reload_state(self, name: str, meta: Any = None) -> CommandResult:
        loaded = self.active.get(name)
        if loaded is None:
            return CommandResult(False, f"插件未启用：{name}")
        try:
            ok = await loaded.plugin.reload_state(meta)
        except Exception as exc:
            self.runtime.log.error(f"plugin {name} state reload failed: {exc!r}")
            return CommandResult(False, f"重载 {name} 配置失败：{exc}")
        if ok:
            return CommandResult(True, f"已重载 {name} 配置/状态")
        return CommandResult(True, f"{name} skipped (stateless or unsupported)")

    # ---------------------------------------------------------- Git plugins
    def _validate_git_url(self, url: str) -> None:
        url = url.strip()
        if not url or any(ch in url for ch in "\r\n\x00"):
            raise PluginError("无效的 Git 地址")
        if _SCP_GIT_RE.match(url):
            return
        parsed = urlsplit(url)
        if parsed.scheme in {"https", "http", "ssh", "git"} and parsed.netloc:
            return
        if parsed.scheme == "file":
            if not self.runtime.config.plugins.allow_file_git_urls:
                raise PluginError("出于安全考虑，默认不允许 file:// Git 地址")
            return
        raise PluginError("仅支持 http(s)/ssh/git 的 Git 地址")

    @staticmethod
    def _derive_alias(url: str) -> str:
        path = url.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
        if path.endswith(".git"):
            path = path[:-4]
        path = unquote(path)
        return path

    async def _run_git(self, args: list[str], *, cwd: Path | None = None) -> tuple[int, str]:
        env = dict(os.environ)
        env.setdefault("GIT_TERMINAL_PROMPT", "0")
        try:
            process = await asyncio.create_subprocess_exec(
                "git",
                *args,
                cwd=str(cwd) if cwd else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
                start_new_session=(os.name != "nt"),
            )
        except OSError as exc:
            return 127, f"cannot start git: {exc}"

        async def _terminate() -> None:
            if process.returncode is not None:
                return
            try:
                if os.name != "nt":
                    # Also reap helpers spawned by git (ssh, credential helpers).
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            except (ProcessLookupError, OSError):
                pass
            with contextlib.suppress(Exception):
                await process.wait()

        try:
            stdout, _ = await asyncio.wait_for(
                process.communicate(), timeout=self.runtime.config.plugins.git_timeout_seconds
            )
        except TimeoutError:
            await _terminate()
            return 124, "git command timed out"
        except asyncio.CancelledError:
            await _terminate()
            raise
        output = stdout.decode("utf-8", errors="replace")
        return process.returncode or 0, output

    async def install_git(self, url: str, alias: str | None = None) -> CommandResult:
        url = url.strip()
        try:
            self._validate_git_url(url)
        except PluginError as exc:
            return CommandResult(False, f"安装失败：{exc}")
        name = (alias or self._derive_alias(url)).strip()
        if not name or not _ALIAS_RE.match(name) or ".." in name:
            return CommandResult(False, "安装失败：插件名称只能包含字母、数字、下划线、点和连字符")
        self.refresh_sources()
        if name in self.sources or name in self.external:
            return CommandResult(
                False, f"安装失败：插件 {name} 已存在（更新请用 /plugin update {name}）"
            )
        plugin_dir = self.runtime.paths.plugin_dir.resolve()
        destination = (plugin_dir / name).resolve()
        if destination.parent != plugin_dir or destination.exists():
            return CommandResult(False, f"安装失败：目标路径不可用：{destination}")
        plugin_dir.mkdir(parents=True, exist_ok=True)
        self.runtime.log.info(f"installing plugin from Git: {url} -> {destination}")
        try:
            rc, output = await self._run_git(["clone", "--depth", "1", "--", url, str(destination)])
        except BaseException as exc:
            if destination.exists() and destination.parent == plugin_dir:
                with contextlib.suppress(OSError):
                    _remove_tree(destination)
            if isinstance(exc, asyncio.CancelledError):
                raise
            return CommandResult(False, f"安装失败：{type(exc).__name__}: {exc}")
        if rc != 0:
            if destination.exists() and destination.parent == plugin_dir:
                with contextlib.suppress(OSError):
                    _remove_tree(destination)
            tail = "\n".join(output.strip().splitlines()[-4:])
            self.runtime.log.error(f"git clone failed ({rc}): {output.strip()}")
            return CommandResult(False, f"克隆失败，请检查 Git 地址和网络连接：{tail}")
        self.external[name] = {"url": url, "origin": "external"}
        self._save_registry()
        self.refresh_sources()
        if name not in self.sources:
            return CommandResult(
                False,
                f"仓库已克隆到 plugins/{name}，但未发现 Python 插件入口（plugin.py 或 __init__.py）",
            )
        enabled = await self.enable(name)
        if enabled.ok:
            return CommandResult(True, f"插件 {name} 安装并启用成功")
        return CommandResult(False, f"插件 {name} 已安装，但启用失败：{enabled.message}")

    async def update_git(self, name: str) -> CommandResult:
        meta = self.external.get(name)
        if meta is None:
            return CommandResult(False, f"更新失败：{name} 不是通过 Git 安装的外部插件")
        plugin_dir = self.runtime.paths.plugin_dir.resolve()
        destination = (plugin_dir / name).resolve()
        if destination.parent != plugin_dir or not destination.is_dir():
            return CommandResult(False, f"更新失败：插件目录不存在：{name}")
        rc, output = await self._run_git(["pull", "--ff-only"], cwd=destination)
        if rc != 0:
            tail = "\n".join(output.strip().splitlines()[-4:])
            return CommandResult(False, f"更新 {name} 失败：{tail}")
        if (destination / ".gitmodules").exists():
            rc_sub, sub_output = await self._run_git(
                ["submodule", "update", "--init", "--recursive"], cwd=destination
            )
            if rc_sub != 0:
                tail = "\n".join(sub_output.strip().splitlines()[-4:])
                return CommandResult(False, f"更新 {name} 的子模块失败：{tail}")
        if name in self.active:
            return await self.reload_code(name)
        return CommandResult(True, f"已更新插件 {name}（当前未启用）")

    async def uninstall(self, name: str) -> CommandResult:
        if name not in self.external:
            return CommandResult(False, f"只能卸载通过 Git 安装的外部插件：{name}")
        if name in self.active or name in self.enabled:
            await self.disable(name)
        plugin_dir = self.runtime.paths.plugin_dir.resolve()
        destination = (plugin_dir / name).resolve()
        if destination.parent == plugin_dir and destination.exists():
            _remove_tree(destination)
        self.external.pop(name, None)
        self._save_registry()
        self.refresh_sources()
        return CommandResult(True, f"已卸载外部插件：{name}")


__all__ = ["LoadedPlugin", "PluginManager", "PluginSource", "PluginStatus"]
