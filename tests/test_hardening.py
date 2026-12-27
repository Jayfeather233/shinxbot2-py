from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

import aiohttp
import pytest
import pyzipper
from conftest import FakeOneBot, wait_until, write_plugin
from pydantic import ValidationError

from shinxbot.backup import BackupRegistry
from shinxbot.config import AppConfig, load_config
from shinxbot.errors import ConfigError, MigrationError, OneBotError
from shinxbot.log import BotLog
from shinxbot.migration import ZipSource, migrate_from_backup, migrate_from_directory
from shinxbot.paths import RuntimePaths
from shinxbot.runtime import BotRuntime


def _config(fake: FakeOneBot, *, event_token: str = "") -> AppConfig:
    config = AppConfig()
    config.onebot.api_base = fake.api_base
    config.onebot.listen_host = "127.0.0.1"
    config.onebot.listen_port = 0
    config.onebot.access_token = "outbound-token"
    config.onebot.event_token = event_token
    config.onebot.request_timeout = 5.0
    config.admin.operators = [10001]
    config.recovery.enabled = False
    return config


def _empty_registry(root: Path) -> None:
    registry = root / "data" / "core" / "plugins.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text('{"version":1,"enabled":[],"external":{}}', encoding="utf-8")


async def _start(fake: FakeOneBot, root: Path, **kwargs: Any) -> BotRuntime:
    _empty_registry(root)
    runtime = BotRuntime(RuntimePaths.at(root), _config(fake, **kwargs))
    await runtime.start()
    return runtime


def _private(text: str, uid: int = 10001, mid: int = 1) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "private",
        "user_id": uid,
        "message_id": mid,
        "message": text,
    }


@pytest.mark.asyncio
async def test_reverse_http_event_token_is_enforced(fake_onebot, tmp_path: Path):
    runtime = await _start(fake_onebot, tmp_path, event_token="inbound-only-secret")
    try:
        url = f"http://127.0.0.1:{runtime.server.bound_port}/"
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json=_private("/off")) as response:
                assert response.status == 401
            assert runtime.bot_enabled is True
            # The outbound API token is not accepted as the inbound secret.
            async with session.post(
                url, json=_private("/off"), headers={"Authorization": "Bearer outbound-token"}
            ) as response:
                assert response.status == 401
            assert runtime.bot_enabled is True
            fake_onebot.clear()
            async with session.post(
                url, json=_private("/off"), headers={"X-ShinxBot-Token": "inbound-only-secret"}
            ) as response:
                assert response.status == 200
                assert await response.json() == {}
            assert runtime.bot_enabled is False
            fake_onebot.clear()
            async with session.post(
                url,
                json=_private("/on"),
                headers={"Authorization": "Bearer inbound-only-secret"},
            ) as response:
                assert response.status == 200
            assert runtime.bot_enabled is True
            assert any("已开启" in m["message"] for m in fake_onebot.sent_messages())

            # NapCat HTTP callbacks sign the raw body with HMAC-SHA1(token).
            def signed(event: dict[str, Any], token: str) -> tuple[bytes, dict[str, str]]:
                raw = json.dumps(event, ensure_ascii=False).encode("utf-8")
                sig = hmac.new(token.encode("utf-8"), raw, hashlib.sha1).hexdigest()
                return raw, {"Content-Type": "application/json", "X-Signature": f"sha1={sig}"}

            raw, headers = signed(_private("/off", mid=2), "inbound-only-secret")
            async with session.post(url, data=raw, headers=headers) as response:
                assert response.status == 200
            assert runtime.bot_enabled is False
            raw, headers = signed(_private("/on", mid=3), "wrong-secret")
            async with session.post(url, data=raw, headers=headers) as response:
                assert response.status == 401
            assert runtime.bot_enabled is False
            raw, headers = signed(_private("/on", mid=4), "inbound-only-secret")
            async with session.post(url, data=raw, headers=headers) as response:
                assert response.status == 200
            assert runtime.bot_enabled is True
    finally:
        await runtime.stop()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("SHINXBOT_ONEBOT__LISTEN_PORT", "not-a-port"),
        ("SHINXBOT_ADMIN__OPERATORS", "123"),
        ("SHINXBOT_ADMIN__OPERATORS", '["abc"]'),
        ("SHINXBOT_RECOVERY__ENABLED", "maybe"),
        ("SHINXBOT_BOT__TIMEZONE", "Mars/Olympus"),
    ],
)
def test_invalid_env_overrides_raise_config_error(tmp_path: Path, monkeypatch, key, value):
    paths = RuntimePaths.at(tmp_path)
    monkeypatch.setenv(key, value)
    with pytest.raises(ConfigError) as caught:
        load_config(paths)
    if key != "SHINXBOT_BOT__TIMEZONE":
        assert key in str(caught.value)
    # Invalid numeric/boolean/list raw values are not echoed into the error.
    if key != "SHINXBOT_BOT__TIMEZONE":
        assert value not in str(caught.value)


def test_invalid_timezone_in_toml_is_config_error(tmp_path: Path):
    paths = RuntimePaths.at(tmp_path)
    paths.config_dir.mkdir(parents=True)
    paths.config_file.write_text('[bot]\ntimezone = "Moon/Base"\n', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(paths)
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"bot": {"timezone": "Moon/Base"}})


def test_backup_rejects_unsafe_arcnames_and_empty_password(tmp_path: Path):
    log = BotLog(RuntimePaths.at(tmp_path))
    registry = BackupRegistry(log)
    source = tmp_path / "secret.txt"
    source.write_text("secret", encoding="utf-8")
    for unsafe in ("../outside", "a/../../b", "/absolute", "C:drive", "a\\..\\b"):
        with pytest.raises(ValueError):
            registry.add("p", source, rele_path=unsafe)
    registry.add("p", source)
    target = tmp_path / "out.zip"
    with pytest.raises(ValueError):
        registry.build(target, "")
    assert not target.exists()
    assert not list(tmp_path.glob("out.zip.*.tmp"))
    registry.build(target, "pw")
    with pyzipper.AESZipFile(target) as archive:
        archive.setpassword(b"pw")
        assert archive.namelist() == ["secret.txt"]
        assert archive.read("secret.txt") == b"secret"


def _write_minimal_legacy(root: Path) -> None:
    (root / "config/core").mkdir(parents=True)
    (root / "config/port.txt").write_text("3100 8100 tok\n", encoding="utf-8")
    (root / "config/core/op_list.json").write_text("[101]", encoding="utf-8")
    (root / "config/core/blocklist.json").write_text(
        '{"30001":{"block":["dice","fudu"],"white":[],"mode":true},'
        '"30002":{"block":[],"white":["luck"],"mode":false}}',
        encoding="utf-8",
    )


def test_migration_imports_group_policies_and_reports_dry_run_overwrite(tmp_path: Path):
    legacy = tmp_path / "legacy"
    _write_minimal_legacy(legacy)
    target = tmp_path / "new"
    paths = RuntimePaths.at(target)
    report = migrate_from_directory(legacy, paths, copy_resources=False)
    assert report.groups_written
    data = __import__("json").loads((target / "data/core/groups.json").read_text(encoding="utf-8"))
    assert data == {
        "30001": {"mode": "blocklist", "block": ["dice", "fudu"], "white": []},
        "30002": {"mode": "whitelist", "block": [], "white": ["luck"]},
    }
    # A real run would overwrite both; a dry-run reports that consistently.
    dry = migrate_from_directory(legacy, paths, copy_resources=False, overwrite=True, dry_run=True)
    assert dry.config_written is True
    assert dry.registry_written is True
    assert dry.groups_written is True
    assert "config/shinxbot.toml" not in " ".join(dry.skipped)


def test_migration_rejects_target_inside_source(tmp_path: Path):
    legacy = tmp_path / "legacy"
    _write_minimal_legacy(legacy)
    before = sorted(p.relative_to(legacy).as_posix() for p in legacy.rglob("*"))
    for target in (legacy, legacy / "nested-new"):
        with pytest.raises(MigrationError):
            migrate_from_directory(legacy, RuntimePaths.at(target), copy_resources=False)
    assert not (legacy / "config/shinxbot.toml").exists()
    assert not (legacy / "nested-new").exists()
    assert sorted(p.relative_to(legacy).as_posix() for p in legacy.rglob("*")) == before


@pytest.mark.parametrize(
    "bad_name",
    ["../escaped.txt", "resource/../../escaped.txt", "/abs.txt", "resource\\..\\x", "C:/evil.txt"],
)
def test_migration_zip_source_rejects_traversal(tmp_path: Path, bad_name: str):
    archive = tmp_path / "evil.zip"
    with pyzipper.AESZipFile(archive, "w", encryption=pyzipper.WZ_AES) as zf:
        zf.setpassword(b"pw")
        zf.writestr("config/port.txt", "3100 8100 tok\n")
        zf.writestr(bad_name, b"evil")
    with pytest.raises(MigrationError):
        ZipSource(archive, "pw")
    target = tmp_path / "target"
    with pytest.raises(MigrationError):
        migrate_from_backup(archive, "pw", RuntimePaths.at(target), copy_resources=True)
    assert not (tmp_path / "escaped.txt").exists()
    assert not (target / "escaped.txt").exists()
    assert not any(target.rglob("escaped.txt")) if target.exists() else True


@pytest.mark.asyncio
async def test_hot_reload_preserves_new_backup_and_progress_registrations(
    fake_onebot, tmp_path: Path
):
    template = """
from shinxbot import Plugin

class Demo(Plugin):
    name = "demo"
    async def setup(self):
        self.ctx.backup_add(self.ctx.data_dir / "state.txt")
        self.ctx.progress_register("LABEL", 0.5)
        self.ctx.every(3600, lambda: None)
    async def on_message(self, message, meta):
        if message.text == "ping":
            await self.ctx.bot.send("REPLY", meta)
    async def teardown(self):
        self.ctx.save_data("state.txt", "saved")

PLUGIN = Demo
"""
    source = write_plugin(
        tmp_path, template.replace("LABEL", "old-progress").replace("REPLY", "v1")
    )
    runtime = await _start(fake_onebot, tmp_path)
    try:
        assert (await runtime.manager.enable("demo")).ok
        assert "old-progress" in runtime.progress.describe()
        assert "demo" in runtime.backup.snapshot()
        source.write_text(
            template.replace("LABEL", "new-progress").replace("REPLY", "v2"), encoding="utf-8"
        )
        result = await runtime.manager.reload_code("demo")
        assert result.ok, result.message
        # The old instance's cleanup must not erase the new instance's staged registrations.
        assert "new-progress" in runtime.progress.describe()
        assert "old-progress" not in runtime.progress.describe()
        assert "demo" in runtime.backup.snapshot()
        assert len(runtime.backup.snapshot()["demo"]) == 1
        fake_onebot.clear()
        await runtime.submit_event(_private("ping"))
        assert fake_onebot.find("send_msg", user_id=10001)[-1]["message"] == "v2"

        # A failed candidate cleans up its spawned task and staged progress,
        # while the old active instance keeps serving.
        broken = """
import asyncio
from shinxbot import Plugin

class Demo(Plugin):
    name = "demo"
    async def setup(self):
        self.ctx.progress_register("bad-progress", 0.1)
        self.ctx.backup_add(self.ctx.data_dir / "other.txt")
        self.ctx.spawn(self._forever())
        await asyncio.sleep(0)
        raise RuntimeError("boom")
    async def _forever(self):
        await asyncio.sleep(3600)

PLUGIN = Demo
"""
        source.write_text(broken, encoding="utf-8")
        result = await runtime.manager.reload_code("demo")
        assert not result.ok
        assert "demo" in runtime.manager.active
        assert "bad-progress" not in runtime.progress.describe()
        assert "new-progress" in runtime.progress.describe()
        assert len(runtime.backup.snapshot()["demo"]) == 1
        assert not any(
            task.get_name() == "plugin:demo" and not task.done() for task in asyncio.all_tasks()
        )
        assert sum(task.get_name() == "timer:demo" for task in asyncio.all_tasks()) == 1
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_worker_survives_plugin_cancelled_and_system_exit(fake_onebot, tmp_path: Path):
    code = """
import asyncio
from shinxbot import Plugin

class Bad(Plugin):
    name = "bad"
    async def on_message(self, message, meta):
        if message.text == "cancel":
            raise asyncio.CancelledError()
        if message.text == "exit":
            raise SystemExit(7)
        if message.text == "ok":
            await self.ctx.bot.send("still alive", meta)

PLUGIN = Bad
"""
    write_plugin(tmp_path, code, "bad")
    runtime = await _start(fake_onebot, tmp_path)
    try:
        assert (await runtime.manager.enable("bad")).ok
        fake_onebot.clear()
        await asyncio.wait_for(runtime.submit_event(_private("cancel", mid=1)), 2)
        assert runtime._worker_task is not None and not runtime._worker_task.done()
        await asyncio.wait_for(runtime.submit_event(_private("exit", mid=2)), 2)
        assert not runtime._worker_task.done()
        await asyncio.wait_for(runtime.submit_event(_private("ok", mid=3)), 2)
        messages = [item["message"] for item in fake_onebot.find("send_msg", user_id=10001)]
        assert any("still alive" == message for message in messages)
        assert any("Throw an exception: CancelledError" in message for message in messages)
        assert any("Throw an exception: 7" in message for message in messages)
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_child_task_can_reenter_pipeline_without_deadlock(fake_onebot, tmp_path: Path):
    code = """
from shinxbot import Plugin

class Reentrant(Plugin):
    name = "reentrant"
    async def on_message(self, message, meta):
        if message.text == "go":
            async def child():
                await self.ctx.bot.inject_message({
                    "post_type": "message", "message_type": "private",
                    "user_id": meta.user_id, "message_id": meta.message_id + 1,
                    "message": "ping",
                })
            await self.ctx.spawn(child())
        elif message.text == "ping":
            await self.ctx.bot.send("pong", meta)

PLUGIN = Reentrant
"""
    write_plugin(tmp_path, code, "reentrant")
    runtime = await _start(fake_onebot, tmp_path)
    try:
        assert (await runtime.manager.enable("reentrant")).ok
        fake_onebot.clear()
        await asyncio.wait_for(runtime.submit_event(_private("go", mid=10)), 3)
        assert fake_onebot.find("send_msg", user_id=10001)[-1]["message"] == "pong"
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_slow_plugin_does_not_block_other_plugins_or_events(fake_onebot, tmp_path: Path):
    slow_code = """
import asyncio
from shinxbot import Plugin

class Slow(Plugin):
    name = "slow"
    def __init__(self, ctx):
        super().__init__(ctx)
        self.calls = []
        self.started = False
        self.release = asyncio.Event()

    async def on_message(self, message, meta):
        self.calls.append(message.text)
        if message.text == "both":
            self.started = True
            await self.release.wait()

PLUGIN = Slow
"""
    fast_code = """
from shinxbot import Plugin

class Fast(Plugin):
    name = "fast"
    async def on_message(self, message, meta):
        if message.text in {"both", "fast again"}:
            await self.ctx.bot.send("fast:" + message.text, meta)

PLUGIN = Fast
"""
    write_plugin(tmp_path, slow_code, "slow")
    write_plugin(tmp_path, fast_code, "fast")
    runtime = await _start(fake_onebot, tmp_path)
    try:
        assert (await runtime.manager.enable("slow")).ok
        assert (await runtime.manager.enable("fast")).ok
        fake_onebot.clear()
        warnings: list[str] = []
        original_warning = runtime.log.warning

        def capture_warning(message: str, *args: Any, **kwargs: Any) -> None:
            warnings.append(message)
            original_warning(message, *args, **kwargs)

        runtime.log.warning = capture_warning  # type: ignore[method-assign]

        # A handler waiting on the same event must not hold back other plugins.
        first = asyncio.create_task(runtime.submit_event(_private("both", mid=1)))
        plugin = runtime.manager.active["slow"].plugin
        await wait_until(lambda: plugin.started, timeout=2)
        await wait_until(
            lambda: any(m["message"] == "fast:both" for m in fake_onebot.sent_messages()),
            timeout=2,
        )
        assert not first.done()

        # New events are processed normally. Only the busy plugin is skipped.
        await asyncio.wait_for(runtime.submit_event(_private("fast again", mid=2)), timeout=2)
        assert any(m["message"] == "fast:fast again" for m in fake_onebot.sent_messages())
        assert plugin.calls == ["both"]
        assert any(
            "plugin slow is busy; new events are skipped for this plugin only" in message
            for message in warnings
        )

        # Once the slow handler finishes, its next event runs normally.
        plugin.release.set()
        await asyncio.wait_for(first, timeout=2)
        await asyncio.wait_for(runtime.submit_event(_private("after", mid=3)), timeout=2)
        assert plugin.calls == ["both", "after"]
    finally:
        if "plugin" in locals():
            plugin.release.set()
        await runtime.stop()


@pytest.mark.asyncio
async def test_stop_cancels_inflight_event_after_others_complete(fake_onebot, tmp_path: Path):
    code = """
import asyncio
from shinxbot import Plugin

class Slow(Plugin):
    name = "slow"
    async def on_message(self, message, meta):
        if message.text == "slow":
            self.started = True
            await asyncio.Event().wait()

PLUGIN = Slow
"""
    write_plugin(tmp_path, code, "slow")
    runtime = await _start(fake_onebot, tmp_path)
    assert (await runtime.manager.enable("slow")).ok
    first = asyncio.create_task(runtime.submit_event(_private("slow", mid=1)))
    plugin = runtime.manager.active["slow"].plugin
    await wait_until(lambda: getattr(plugin, "started", False), timeout=2)
    second = asyncio.create_task(runtime.submit_event(_private("second", mid=2)))
    await asyncio.wait_for(second, timeout=2)
    assert not first.done()
    await asyncio.wait_for(runtime.stop(), timeout=4)
    result = (await asyncio.wait_for(asyncio.gather(first, return_exceptions=True), timeout=2))[0]
    assert isinstance(result, asyncio.CancelledError)
    assert runtime._worker_task is None
    assert runtime._queue.empty()
    assert runtime._event_tasks == set()


@pytest.mark.asyncio
async def test_generic_handler_timeout_recovers_after_async_hang(fake_onebot, tmp_path: Path):
    code = """
import asyncio
from shinxbot import Plugin

class Slow(Plugin):
    name = "slow"
    async def on_message(self, message, meta):
        if message.text == "hang":
            await asyncio.Event().wait()
        if message.text == "ok":
            await self.ctx.bot.send("recovered", meta)

PLUGIN = Slow
"""
    write_plugin(tmp_path, code, "slow")
    runtime = await _start(fake_onebot, tmp_path)
    try:
        assert (await runtime.manager.enable("slow")).ok
        runtime.config.plugins.handler_timeout_seconds = 0.05
        fake_onebot.clear()
        await asyncio.wait_for(runtime.submit_event(_private("hang", mid=1)), timeout=1.5)
        messages = [item["message"] for item in fake_onebot.sent_messages()]
        assert any("handler timed out after 0.05s" in message for message in messages)
        assert runtime._busy_plugins == set()

        # The same plugin instance accepts later events after its wait is cancelled.
        fake_onebot.clear()
        await asyncio.wait_for(runtime.submit_event(_private("ok", mid=2)), timeout=1.5)
        assert [item["message"] for item in fake_onebot.sent_messages()] == ["recovered"]
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_plugin_can_disable_or_extend_handler_timeout(fake_onebot, tmp_path: Path):
    code = """
import asyncio
from shinxbot import Plugin

class LongJob(Plugin):
    name = "longjob"
    handler_timeout_seconds = 0
    async def on_message(self, message, meta):
        if message.text == "export":
            await asyncio.sleep(0.12)
            await self.ctx.bot.send("export finished", meta)

PLUGIN = LongJob
"""
    write_plugin(tmp_path, code, "longjob")
    runtime = await _start(fake_onebot, tmp_path)
    try:
        assert (await runtime.manager.enable("longjob")).ok
        runtime.config.plugins.handler_timeout_seconds = 0.03
        fake_onebot.clear()
        await asyncio.wait_for(runtime.submit_event(_private("export", mid=1)), timeout=1.5)
        assert [item["message"] for item in fake_onebot.sent_messages()] == ["export finished"]
        assert runtime._busy_plugins == set()
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_backup_file_transfer_uses_separate_long_timeout_budget(fake_onebot, tmp_path: Path):
    runtime = await _start(fake_onebot, tmp_path)
    try:
        # Ordinary API calls stay on the short default; uploads get their own budget.
        runtime.api.timeout = 0.05
        runtime.config.onebot.file_transfer_timeout_seconds = 0.5
        fake_onebot.response_delays["upload_private_file"] = 0.15
        archive = tmp_path / "backup.zip"
        archive.write_bytes(b"encrypted backup")
        fake_onebot.clear()
        response = await runtime.bot.send_file_private(10001, archive)
        assert response["status"] == "ok"
        assert fake_onebot.find("upload_private_file", name="backup.zip")

        # The same delay on an ordinary API exceeds the normal request budget.
        fake_onebot.response_delays["get_status"] = 0.15
        with pytest.raises(OneBotError):
            await runtime.bot.call("get_status", {})
    finally:
        fake_onebot.response_delays.clear()
        await runtime.stop()
