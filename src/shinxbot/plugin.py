"""Public plugin SDK: subclass :class:`Plugin`, expose ``PLUGIN = YourPlugin``."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from shinxbot.log import BotLog
from shinxbot.models import HelpLevel, Message, MsgMeta
from shinxbot.storage import read_json, write_json

if TYPE_CHECKING:
    from shinxbot.runtime import BotRuntime


class PluginLogger:
    def __init__(self, log: BotLog, source: str) -> None:
        self._log = log
        self._source = source

    def info(self, message: str) -> None:
        self._log.info(str(message), source=self._source)

    def warning(self, message: str) -> None:
        self._log.warning(str(message), source=self._source)

    warn = warning

    def error(self, message: str) -> None:
        self._log.error(str(message), source=self._source)


class PluginContext:
    """Everything a plugin may use, scoped to one plugin instance.

    Paths
    -----
    config_dir   ./config/plugins/<name>/       user-editable settings
    data_dir     ./data/plugins/<name>/         mutable runtime state
    resource_dir ./resource/<asset>/            media/assets for this plugin
    resource_root ./resource/                   shared resources (and ./resource/download)

    All background work must be created through :meth:`spawn` / :meth:`every`
    so it is cancelled automatically when the plugin is disabled or reloaded.
    """

    def __init__(
        self,
        runtime: BotRuntime,
        name: str,
        *,
        asset_name: str | None = None,
        staged: bool = True,
    ) -> None:
        self.runtime = runtime
        self.name = name
        self.bot = runtime.bot
        self.http = runtime.http
        self.logger = PluginLogger(runtime.log, name)
        self.root = runtime.paths.root
        self.config_dir = runtime.paths.plugin_config_dir / name
        self.data_dir = runtime.paths.plugin_data_dir / name
        self.resource_root = runtime.paths.resource_dir
        self.resource_dir = self.resource_root / (asset_name or name)
        self.download_dir = self.resource_root / "download"
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._tasks: set[asyncio.Task[Any]] = set()
        self._backup_registrations: list[tuple[Path, str, str]] = []
        self._progress_registrations: list[Any] = []
        self._staged = staged
        self._closed = False

    # ------------------------------------------------------------------ paths
    def config_path(self, *parts: str) -> Path:
        return self.config_dir.joinpath(*parts)

    def data_path(self, *parts: str) -> Path:
        return self.data_dir.joinpath(*parts)

    def asset_path(self, *parts: str) -> Path:
        return self.resource_dir.joinpath(*parts)

    def load_config(self, default: Any, filename: str = "config.json") -> Any:
        """Load a JSON config; create it from ``default`` when missing."""

        return read_json(self.config_dir / filename, default, create_default=True)

    def save_config(self, data: Any, filename: str = "config.json", *, pretty: bool = True) -> None:
        write_json(self.config_dir / filename, data, pretty=pretty)

    def load_data(self, filename: str, default: Any = None, *, create: bool = False) -> Any:
        return read_json(self.data_dir / filename, default, create_default=create)

    def save_data(self, filename: str, data: Any, *, pretty: bool = True) -> None:
        write_json(self.data_dir / filename, data, pretty=pretty)

    # ----------------------------------------------------------- lifecycle
    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError(f"plugin context {self.name!r} is closed")

    def spawn(self, awaitable: Awaitable[Any], *, name: str | None = None) -> asyncio.Task[Any]:
        self._ensure_open()
        task = asyncio.create_task(awaitable, name=name or f"plugin:{self.name}")
        self._tasks.add(task)

        def _discard(done: asyncio.Task[Any]) -> None:
            self._tasks.discard(done)
            if done.cancelled():
                return
            try:
                exc = done.exception()
            except asyncio.CancelledError:
                return
            if exc is not None:
                # Timer/task errors are reported through the runtime's hook.
                self.runtime.report_task_exception(self.name, exc)

        task.add_done_callback(_discard)
        return task

    def every(
        self,
        interval: float,
        callback: Callable[[], Any] | Callable[[], Awaitable[Any]],
        *,
        immediate: bool = False,
        name: str | None = None,
    ) -> asyncio.Task[Any]:
        """Run ``callback`` periodically until the plugin is unloaded.

        Callback exceptions are logged and reported to all operators like the
        original Timer thread; they do not kill the loop.
        """

        self._ensure_open()
        if interval <= 0:
            raise ValueError("interval must be positive")

        async def _runner() -> None:
            try:
                if immediate:
                    await self._invoke(callback)
                while not self._closed:
                    await asyncio.sleep(interval)
                    if self._closed:
                        break
                    await self._invoke(callback)
            except asyncio.CancelledError:
                raise

        return self.spawn(_runner(), name=name or f"timer:{self.name}")

    async def _invoke(self, callback: Callable[[], Any]) -> None:
        try:
            result = callback()
            if inspect.isawaitable(result):
                await result
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            # A plugin callback that raises CancelledError on its own should
            # not silently kill its timer loop.
            self.runtime.report_task_exception(self.name, RuntimeError("task cancelled"))
        except Exception as exc:
            self.runtime.report_task_exception(self.name, exc)

    async def cancel_tasks(self) -> None:
        current = asyncio.current_task()
        tasks = [task for task in list(self._tasks) if task is not current]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self.cancel_tasks()
        self.runtime.backup.remove_owner(self.name)
        self.runtime.progress.clear_owner(self.name)
        self._backup_registrations.clear()
        self._progress_registrations.clear()

    async def discard(self) -> None:
        """Tear down a candidate that never became active.

        Never touches runtime registries: those may still be owned by the
        previously active instance of the same plugin during a reload.
        """

        self._closed = True
        await self.cancel_tasks()
        self._backup_registrations.clear()
        self._progress_registrations.clear()

    # -------------------------------------------------------------- services
    def backup_add(self, path: str | Path, *, rele_path: str = "", password: str = "") -> None:
        """Register a file/directory that ``/backup`` should include."""

        self._ensure_open()
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = self.root / candidate
        registration = (candidate, rele_path, password)
        if self._staged:
            self._backup_registrations.append(registration)
        else:
            self.runtime.backup.add(self.name, *registration)

    def _activate(self) -> None:
        self._staged = False
        for bar in self._progress_registrations:
            self.runtime.progress.register(self.name, bar)
        self._progress_registrations.clear()
        for path, rele_path, password in self._backup_registrations:
            self.runtime.backup.add(self.name, path, rele_path, password)
        self._backup_registrations.clear()

    def progress_register(self, desc: str, progress: float = 0.0) -> Any:
        from shinxbot.progress import BarInfo

        bar = BarInfo(progress, desc)
        if self._staged:
            self._progress_registrations.append(bar)
        else:
            self.runtime.progress.register(self.name, bar)
        return bar

    def progress_unregister(self, bar: Any) -> None:
        for index, staged in enumerate(self._progress_registrations):
            if staged is bar:
                self._progress_registrations.pop(index)
                return
        self.runtime.progress.unregister(bar)


class Plugin:
    """Base class for all function and event plugins.

    Only override the hooks you need.  ``on_message`` is called for every
    message that is not consumed by a core administrator command (including
    internal messages); the plugin decides whether it is interested.
    ``on_event`` is called for OneBot ``request``/``notice`` events.
    """

    name: ClassVar[str] = ""
    version: ClassVar[str] = "1.0.0"
    description: ClassVar[str] = ""
    kind: ClassVar[str] = "function"
    default_enabled: ClassVar[bool] = True
    #: directory name below ./resource; ``None`` means the plugin name.
    resource_name: ClassVar[str | None] = None
    #: Per-handler async timeout override in seconds. ``None`` uses
    #: ``[plugins].handler_timeout_seconds``; 0 (or a negative value) disables
    #: that guard for this plugin's own long-running operations.
    handler_timeout_seconds: ClassVar[float | None] = None

    def __init__(self, ctx: PluginContext) -> None:
        self.ctx = ctx

    async def setup(self) -> None:
        """Optional asynchronous initialisation."""

    async def teardown(self) -> None:
        """Optional cleanup; tracked tasks are cancelled before this method runs."""

    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        """Handle (or ignore) an ordinary/internal message."""

    async def on_event(self, event: dict[str, Any]) -> None:
        """Handle (or ignore) a OneBot request/notice event."""

    async def help(self, meta: MsgMeta | None, level: HelpLevel = HelpLevel.PUBLIC_ONLY) -> str:
        return ""

    async def reload_state(self, meta: MsgMeta | None) -> bool:
        """Re-read configuration/state in place. Return False if unsupported."""

        return False


__all__ = [
    "BotLog",
    "HelpLevel",
    "Message",
    "MsgMeta",
    "Plugin",
    "PluginContext",
    "PluginLogger",
]
