"""Bot runtime orchestration: transport, dispatch, plugins and core services."""

from __future__ import annotations

import asyncio
import contextlib
import json
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from shinxbot.backup import BackupRegistry
from shinxbot.bot import BotFacade
from shinxbot.config import AppConfig
from shinxbot.cq import expand_string_to_message_array, message_array_to_string
from shinxbot.errors import OneBotError
from shinxbot.http import HttpClient
from shinxbot.log import BotLog
from shinxbot.models import Message, MsgMeta
from shinxbot.onebot import OneBotAPI, OneBotServer
from shinxbot.paths import RuntimePaths
from shinxbot.plugin_manager import PluginManager
from shinxbot.progress import ProgressRegistry
from shinxbot.storage import read_json, write_json

# True while code is running on behalf of an event dispatch (including child
# tasks created from a handler, which inherit the context). Re-entrant
# inject_message() calls in that context are processed directly instead of
# queueing behind the event that is waiting for them.
_in_dispatch: ContextVar[bool] = ContextVar("shinxbot_in_dispatch", default=False)
# Plugin instances currently entered by this task (including nested injected
# events). A plugin may re-enter itself during dispatch; its normal on_message
# work stays single-flight so state updates for that plugin remain ordered.
_held_plugins: ContextVar[frozenset[int]] = ContextVar("shinxbot_held_plugins", default=frozenset())


def _task_being_cancelled() -> bool:
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


@dataclass
class GroupPolicy:
    """Per-group plugin filter, mirroring C++ blockItem's mode switching."""

    mode: str = "blocklist"  # or "whitelist"
    block: set[str] = field(default_factory=set)
    white: set[str] = field(default_factory=set)

    def is_blocked(self, plugin_name: str) -> bool:
        if self.mode == "blocklist":
            return plugin_name in self.block
        return plugin_name not in self.white

    def add_block(self, name: str) -> None:
        self.block.add(name)
        self.mode = "blocklist"

    def remove_block(self, name: str) -> None:
        self.block.discard(name)
        self.mode = "blocklist"

    def add_white(self, name: str) -> None:
        self.white.add(name)
        self.mode = "whitelist"

    def remove_white(self, name: str) -> None:
        self.white.discard(name)
        self.mode = "whitelist"

    def clear(self) -> None:
        self.block.clear()
        self.white.clear()
        self.mode = "blocklist"

    def to_json(self) -> dict[str, Any]:
        return {"mode": self.mode, "block": sorted(self.block), "white": sorted(self.white)}

    @classmethod
    def from_json(cls, data: Any) -> GroupPolicy:
        if not isinstance(data, dict):
            return cls()
        mode = data.get("mode")
        if isinstance(mode, bool):
            mode = "blocklist" if mode else "whitelist"
        if mode not in {"blocklist", "whitelist"}:
            mode = "blocklist"
        return cls(
            mode=mode,
            block={str(item) for item in data.get("block", []) if isinstance(item, str)},
            white={str(item) for item in data.get("white", []) if isinstance(item, str)},
        )


class BotRuntime:
    def __init__(self, paths: RuntimePaths, config: AppConfig) -> None:
        self.paths = paths
        self.config = config
        self.timezone = ZoneInfo(config.bot.timezone)
        self.log = BotLog(paths, timezone=config.bot.timezone)
        self.http = HttpClient(self.log, default_timeout=config.onebot.request_timeout)
        self.api = OneBotAPI(
            config.onebot.api_base,
            config.onebot.access_token,
            timeout=config.onebot.request_timeout,
            log=self.log,
        )
        self.progress = ProgressRegistry()
        self.backup = BackupRegistry(self.log)
        self.bot = BotFacade(self)
        self.manager = PluginManager(self)
        self.bot_qq = 0
        self.bot_enabled = True
        self.group_policies: dict[int, GroupPolicy] = {}
        self.server: OneBotServer | None = None
        self._queue: asyncio.Queue[tuple[dict[str, Any], asyncio.Future[None], frozenset[str]]] = (
            asyncio.Queue()
        )
        self._worker_task: asyncio.Task[None] | None = None
        self._event_tasks: set[asyncio.Task[None]] = set()
        self._plugin_locks: dict[int, asyncio.Lock] = {}
        self._busy_plugins: set[int] = set()
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._notification_tasks: set[asyncio.Task[Any]] = set()
        # Recent message id -> (type, group_id, user_id), bounded. NapCat needs
        # a target id for mark_msg_as_read even though C++ sent only message_id.
        self._message_targets: dict[int, tuple[str, int, int]] = {}
        self._started = False
        self._last_heartbeat: float | None = None
        self._recovering = False
        from shinxbot.commands import CommandRouter

        self.commands = CommandRouter(self)

    # --------------------------------------------------------------- helpers
    @property
    def policy_file(self) -> Path:
        return self.paths.core_data_dir / "groups.json"

    def _load_policies(self) -> None:
        try:
            data = read_json(self.policy_file, {})
        except ValueError as exc:
            self.log.error(f"cannot read group policies: {exc}")
            data = {}
        self.group_policies = {}
        if isinstance(data, dict):
            for key, value in data.items():
                try:
                    self.group_policies[int(key)] = GroupPolicy.from_json(value)
                except (TypeError, ValueError):
                    continue

    def save_policies(self) -> None:
        write_json(
            self.policy_file,
            {str(gid): policy.to_json() for gid, policy in sorted(self.group_policies.items())},
            pretty=True,
        )

    def policy(self, group_id: int) -> GroupPolicy:
        return self.group_policies.setdefault(int(group_id), GroupPolicy())

    def is_plugin_blocked(self, group_id: int, plugin_name: str) -> bool:
        policy = self.group_policies.get(int(group_id))
        return policy.is_blocked(plugin_name) if policy is not None else False

    def now(self) -> datetime:
        return datetime.now(self.timezone)

    def message_target(self, message_id: int) -> tuple[str, int, int] | None:
        return self._message_targets.get(message_id)

    # ------------------------------------------------------------ exceptions
    def report_task_exception(self, name: str, exc: BaseException) -> None:
        message = f"Timer Throw an exception: {exc}"
        self.log.error(message, source=name)
        if not self._started:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self.bot.send_all_op(message))
        self._notification_tasks.add(task)
        task.add_done_callback(self._notification_tasks.discard)

    async def _send_plugin_error(self, meta: MsgMeta, text: str, name: str) -> None:
        self.log.error(name + ": " + text)
        try:
            await self.bot.send("Throw an exception: " + text, meta)
        except Exception as exc:
            self.log.error(f"failed to report plugin error to chat: {exc}")

    # --------------------------------------------------------------- startup
    async def _fetch_login_info(self) -> None:
        attempt = 0
        while True:
            attempt += 1
            try:
                response = await self.api.get("get_login_info")
                data = response.get("data") if isinstance(response, dict) else None
                if not isinstance(data, dict) or "user_id" not in data:
                    raise OneBotError("get_login_info response has no data.user_id")
                self.bot_qq = int(data["user_id"])
                return
            except (OneBotError, TypeError, ValueError) as exc:
                self.log.warning(f"waiting for OneBot get_login_info (attempt {attempt}): {exc}")
                await asyncio.sleep(10)

    async def start(self) -> None:
        if self._started:
            return
        self.paths.ensure_runtime_dirs()
        try:
            await self.http.start()
            await self.api.start()
            await self._fetch_login_info()
            self.log.set_qq(self.bot_qq)
            self.log.info(f"botqq:{self.bot_qq}")
            self._load_policies()
            self._worker_task = asyncio.create_task(self._worker_loop(), name="shinxbot-worker")
            await self.manager.load_enabled()
            if self.config.backup.enabled and self.config.backup.include_config:
                self.backup.add("MAIN", self.paths.config_dir)
            self.server = OneBotServer(
                self.config.onebot.listen_host,
                self.config.onebot.listen_port,
                self.submit_event,
                log=self.log,
                event_token=self.config.onebot.event_token,
            )
            port = await self.server.start()
            self._started = True
            self.log.info(f"Server is starting on port {port}...")
            if self.config.recovery.enabled:
                self._heartbeat_task = asyncio.create_task(
                    self._heartbeat_loop(), name="shinxbot-heartbeat"
                )
            await self.bot.send_all_op("Love you!")
        except BaseException:
            await self._cleanup_start_failure()
            raise

    async def _cleanup_start_failure(self) -> None:
        self._started = False
        if self.server is not None:
            with contextlib.suppress(BaseException):
                await self.server.stop()
            self.server = None
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._heartbeat_task
            self._heartbeat_task = None
        if self._worker_task is not None:
            self._worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker_task
            self._worker_task = None
        await self._cancel_event_tasks()
        await self.manager.stop_all()
        await self.api.close()
        await self.http.close()

    async def stop(self) -> None:
        if not self._started and self.server is None:
            return
        self._started = False
        # Stop the worker first and resolve every waiting future. Reverse-HTTP
        # handlers blocked on those futures then finish immediately, so the
        # server cleanup cannot linger for a graceful-timeout period.
        if self._worker_task is not None:
            self._worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker_task
            self._worker_task = None
        self._fail_queued_events()
        await self._cancel_event_tasks()
        if self.server is not None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.server.stop(), timeout=10.0)
            self.server = None
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._heartbeat_task
            self._heartbeat_task = None
        for task in list(self._notification_tasks):
            task.cancel()
        if self._notification_tasks:
            await asyncio.gather(*list(self._notification_tasks), return_exceptions=True)
        await self.manager.stop_all()
        await self.api.close()
        await self.http.close()
        self.log.close()

    async def run_forever(self) -> None:
        await self.start()
        await asyncio.Event().wait()

    # ----------------------------------------------------------- event intake
    async def submit_event(self, payload: dict[str, Any]) -> None:
        """Called by the reverse HTTP server; waits until the event is processed."""

        if not self._started or self._worker_task is None:
            return
        loop = asyncio.get_running_loop()
        future: asyncio.Future[None] = loop.create_future()
        await self._queue.put((payload, future, frozenset()))
        await future

    async def _worker_loop(self) -> None:
        try:
            while True:
                payload, future, policy_exempt = await self._queue.get()
                try:
                    task = asyncio.create_task(
                        self._run_event(payload, policy_exempt), name="shinxbot-event"
                    )
                    self._event_tasks.add(task)
                    task.add_done_callback(
                        lambda done, waiter=future: self._finish_event(waiter, done)
                    )
                finally:
                    self._queue.task_done()
        finally:
            self._fail_queued_events()

    async def _run_event(
        self, payload: dict[str, Any], policy_exempt: frozenset[str] = frozenset()
    ) -> None:
        """Process one event independently so slow plugins cannot stall intake."""

        token = _in_dispatch.set(True)
        try:
            try:
                await self.process_payload(payload, policy_exempt=policy_exempt)
            except asyncio.CancelledError:
                if _task_being_cancelled():
                    raise
                # A command/handler raised CancelledError on its own.
                self.log.error("handler raised CancelledError")
                raise OneBotError("handler cancelled") from None
            except BaseException as exc:
                self.log.error(f"unhandled error while processing event: {exc!r}")
                if isinstance(exc, Exception):
                    raise
                raise OneBotError(f"handler failed: {type(exc).__name__}") from None
        finally:
            _in_dispatch.reset(token)

    def _finish_event(self, future: asyncio.Future[None], task: asyncio.Task[None]) -> None:
        self._event_tasks.discard(task)
        if future.done():
            return
        if task.cancelled():
            future.cancel()
            return
        error = task.exception()
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(None)

    async def _cancel_event_tasks(self) -> None:
        tasks = list(self._event_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._event_tasks.clear()
        self._plugin_locks.clear()
        self._busy_plugins.clear()

    def _fail_queued_events(self) -> None:
        while True:
            try:
                _, future, _ = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if not future.done():
                future.cancel()
            self._queue.task_done()

    async def inject_payload(
        self,
        payload: dict[str, Any],
        *,
        policy_exempt: tuple[str, ...] = (),
    ) -> None:
        """Re-enter the pipeline. From the worker it is a direct nested call."""

        exempt = frozenset(policy_exempt)
        if _in_dispatch.get() or asyncio.current_task() is self._worker_task:
            await self.process_payload(payload, policy_exempt=exempt)
            return
        if not self._started or self._worker_task is None:
            await self.process_payload(payload, policy_exempt=exempt)
            return
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        await self._queue.put((payload, future, exempt))
        await future

    async def _run_exclusive(self, loaded: Any, callback: Any) -> None:
        """Run one plugin handler without letting it block other features.

        Each plugin is single-flight: only one handler invocation runs at a
        time. While it is waiting, new events skip only that busy plugin;
        other plugins continue on separate tasks and those events complete.
        After the handler returns, the plugin accepts events again. Nested
        injected events may re-enter the plugin already held by the current
        task's dispatch stack.
        """

        plugin_id = id(loaded.plugin)
        if plugin_id in _held_plugins.get():
            await callback()
            return
        lock = self._plugin_locks.setdefault(plugin_id, asyncio.Lock())
        if lock.locked():
            if plugin_id not in self._busy_plugins:
                self._busy_plugins.add(plugin_id)
                self.log.warning(
                    f"plugin {loaded.name} is busy; new events are skipped for this plugin only"
                )
            return
        async with lock:
            token = _held_plugins.set(_held_plugins.get() | {plugin_id})
            try:
                await callback()
            finally:
                _held_plugins.reset(token)
                self._busy_plugins.discard(plugin_id)

    def _handler_timeout(self, loaded: Any) -> float:
        """Resolve per-plugin override; None inherits global, <=0 disables."""

        override = getattr(loaded.plugin, "handler_timeout_seconds", None)
        timeout = (
            self.config.plugins.handler_timeout_seconds if override is None else float(override)
        )
        return max(0.0, timeout)

    async def _dispatch_event_plugin(self, loaded: Any, payload: dict[str, Any]) -> None:
        async def invoke() -> None:
            timeout = self._handler_timeout(loaded)
            try:
                if timeout > 0:
                    async with asyncio.timeout(timeout):
                        await loaded.plugin.on_event(payload)
                else:
                    await loaded.plugin.on_event(payload)
            except TimeoutError:
                self.log.error(f"event plugin {loaded.name} timed out after {timeout:g}s")
            except asyncio.CancelledError:
                if _task_being_cancelled():
                    raise
                self.log.error(f"event plugin {loaded.name} failed: CancelledError")
            except BaseException as exc:
                self.log.error(f"event plugin {loaded.name} failed: {exc!r}")

        await self._run_exclusive(loaded, invoke)

    async def _dispatch_message_plugin(self, loaded: Any, message: Message, meta: MsgMeta) -> None:
        async def invoke() -> None:
            timeout = self._handler_timeout(loaded)
            try:
                if timeout > 0:
                    async with asyncio.timeout(timeout):
                        await loaded.plugin.on_message(message, meta)
                else:
                    await loaded.plugin.on_message(message, meta)
            except TimeoutError:
                await self._send_plugin_error(
                    meta, f"handler timed out after {timeout:g}s", loaded.name
                )
            except asyncio.CancelledError:
                if _task_being_cancelled():
                    raise
                await self._send_plugin_error(meta, "CancelledError", loaded.name)
            except BaseException as exc:
                detail = str(exc) or type(exc).__name__
                await self._send_plugin_error(meta, detail, loaded.name)

        await self._run_exclusive(loaded, invoke)

    async def process_payload(
        self,
        payload: dict[str, Any],
        *,
        policy_exempt: frozenset[str] = frozenset(),
    ) -> None:
        if not isinstance(payload, dict):
            return
        post_type = payload.get("post_type")
        if post_type is None:
            return
        if post_type in {"request", "notice"}:
            if not self.bot_enabled:
                return
            jobs = [
                self._dispatch_event_plugin(loaded, payload)
                for loaded in list(self.manager.active.values())
            ]
            if jobs:
                await asyncio.gather(*jobs)
            return
        if post_type == "message":
            if "message_type" not in payload or "message" not in payload:
                return
            raw_message = payload.get("message")
            text = message_array_to_string(raw_message)
            segments = expand_string_to_message_array(text)
            message_id = self._to_int(payload.get("message_id"), 0)
            message_type = str(payload.get("message_type") or "")
            if message_type not in {"group", "private", "internal"}:
                return
            user_id = self._to_int(payload.get("user_id"), 0)
            group_id = self._to_int(payload.get("group_id"), 0)
            meta = MsgMeta(message_type, user_id, group_id, message_id)
            if message_type in {"group", "private"}:
                if len(self._message_targets) >= 4096 and message_id not in self._message_targets:
                    self._message_targets.pop(next(iter(self._message_targets)))
                self._message_targets[message_id] = (message_type, group_id, user_id)
            raw_text = payload.get("raw_message")
            message = Message(
                text=text,
                meta=meta,
                segments=segments,
                raw=payload,
                raw_message=raw_text if isinstance(raw_text, str) else None,
            )
            if await self.commands.handle(message, meta):
                return
            if not self.bot_enabled:
                return
            jobs: list[Any] = []
            for loaded in list(self.manager.active.values()):
                if (
                    message_type == "group"
                    and self.is_plugin_blocked(group_id, loaded.name)
                    and loaded.name not in policy_exempt
                ):
                    continue
                jobs.append(self._dispatch_message_plugin(loaded, message, meta))
            if jobs:
                await asyncio.gather(*jobs)
            return
        if post_type == "meta_event" and payload.get("meta_event_type") == "heartbeat":
            self.inform_heartbeat(payload)

    @staticmethod
    def _to_int(value: Any, default: int = 0) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    # ------------------------------------------------------------- heartbeat
    def inform_heartbeat(self, payload: Any = None) -> None:
        self._last_heartbeat = asyncio.get_running_loop().time()
        self._recovering = False

    async def _heartbeat_loop(self) -> None:
        interval = self.config.recovery.check_interval_seconds
        timeout = self.config.recovery.timeout_hours * 3600
        loop = asyncio.get_running_loop()
        try:
            while True:
                await asyncio.sleep(interval)
                if self._last_heartbeat is None or self._recovering:
                    continue
                if loop.time() - self._last_heartbeat >= timeout:
                    self._recovering = True
                    self.log.warning("heartbeat timeout: running configured recovery commands")
                    for command in self.config.recovery.commands:
                        if not command.strip():
                            continue
                        try:
                            proc = await asyncio.create_subprocess_shell(command)
                            await proc.wait()
                        except Exception as exc:
                            self.log.error(f"recover command failed to launch: {command}: {exc}")
        except asyncio.CancelledError:
            raise

    # ---------------------------------------------------------------- backup
    async def create_backup(self) -> Path:
        password = self.config.backup.password or str(self.bot_qq)
        destination = self.paths.backup_dir / self.now().strftime("%Y-%m-%d_%H-%M-%S.zip")
        self.paths.backup_dir.mkdir(parents=True, exist_ok=True)
        return await self.backup.create(destination, password)

    def json_dumps(self, data: Any) -> str:
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


__all__ = ["BotRuntime", "GroupPolicy"]
