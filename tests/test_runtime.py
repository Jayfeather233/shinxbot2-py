from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from conftest import write_plugin

from shinxbot.config import AppConfig
from shinxbot.paths import RuntimePaths
from shinxbot.runtime import BotRuntime


def make_config(fake, root: Path, *, operators=None) -> AppConfig:
    config = AppConfig()
    config.onebot.api_base = fake.api_base
    config.onebot.listen_port = 0
    config.onebot.listen_host = "127.0.0.1"
    config.onebot.access_token = "test-token"
    config.onebot.request_timeout = 5.0
    config.admin.operators = operators or [10001]
    config.recovery.enabled = True
    config.recovery.check_interval_seconds = 3600
    return config


async def start_runtime(fake, root: Path, **kwargs) -> BotRuntime:
    registry = root / "data" / "core" / "plugins.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    # Keep core-runtime unit tests isolated from the built-in plugin catalogue.
    registry.write_text('{"version":1,"enabled":[],"external":{}}', encoding="utf-8")
    runtime = BotRuntime(RuntimePaths.at(root), make_config(fake, root, **kwargs))
    await runtime.start()
    return runtime


def private_event(text: str, uid: int = 20001, mid: int = 1) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "private",
        "user_id": uid,
        "message_id": mid,
        "message": text,
        "raw_message": text,
    }


def group_event(text: str, uid: int = 20001, gid: int = 30001, mid: int = 2) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "group",
        "group_id": gid,
        "user_id": uid,
        "message_id": mid,
        "message": text,
        "raw_message": text,
    }


@pytest.mark.asyncio
async def test_startup_login_and_admin_help(fake_onebot, tmp_path: Path):
    runtime = await start_runtime(fake_onebot, tmp_path)
    try:
        assert runtime.bot_qq == 10000
        # startup sends Love you! to all operators
        assert fake_onebot.find("send_msg", user_id=10001, message="Love you!")
        assert fake_onebot.calls[0]["authorization"] == "Bearer test-token"
        fake_onebot.clear()

        await runtime.submit_event(private_event("/帮助", uid=10001))
        reply = fake_onebot.find("send_msg", user_id=10001)[-1]["message"]
        assert "shinxbot2-py" in reply
        assert "https://github.com/Jayfeather233/shinxbot2-py" in reply
        assert "/plugin reload" not in reply
        assert "/管理帮助" in reply
        fake_onebot.clear()
        await runtime.submit_event(private_event("bot.help", uid=10001))
        legacy_reply = fake_onebot.find("send_msg", user_id=10001)[-1]["message"]
        assert legacy_reply == reply

        fake_onebot.clear()
        await runtime.submit_event(private_event("/管理帮助", uid=10001))
        help_text = fake_onebot.find("send_msg", user_id=10001)[-1]["message"]
        assert "/plugin reload <name|all>" in help_text
        assert "/插件 安装" in help_text
        assert "/backup" in help_text

        fake_onebot.clear()
        await runtime.submit_event(private_event("/管理帮助", uid=99999))
        assert "仅机器人管理员" in fake_onebot.find("send_msg", user_id=99999)[-1]["message"]

        fake_onebot.clear()
        await runtime.submit_event(private_event("/off", uid=10001))
        assert runtime.bot_enabled is False
        assert "已关闭" in fake_onebot.find("send_msg", user_id=10001)[-1]["message"]
        fake_onebot.clear()
        await runtime.submit_event(private_event("/on", uid=10001))
        assert runtime.bot_enabled is True
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_http_server_dispatch_and_plugin_hot_reload(fake_onebot, tmp_path: Path):
    code_v1 = """
from shinxbot import Plugin

class Demo(Plugin):
    name = "demo"
    description = "hot reload demo"
    version = "1.0"
    async def setup(self):
        self.ctx.every(3600, lambda: None)
        self.ctx.backup_add(self.ctx.data_dir / "marker.txt")
    async def on_message(self, message, meta):
        if message.text == "ping":
            marker = self.ctx.load_data("marker.txt", "v1")
            await self.ctx.bot.send("pong:" + marker, meta)
        elif message.text == "who":
            await self.ctx.bot.send("demo", meta)
    async def teardown(self):
        self.ctx.save_data("marker.txt", self.ctx.load_data("marker.txt", "v1"))
    async def help(self, meta, level):
        return "ping -> pong"
    async def reload_state(self, meta):
        return True

PLUGIN = Demo
"""
    source = write_plugin(tmp_path, code_v1)
    runtime = await start_runtime(fake_onebot, tmp_path)
    try:
        result = await runtime.manager.enable("demo")
        assert result.ok, result.message
        assert runtime.manager.enabled == ["demo"]
        assert "demo" in runtime.manager.active

        fake_onebot.clear()
        port = runtime.server.bound_port
        import aiohttp

        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"http://127.0.0.1:{port}/", json=private_event("ping")
            ) as response:
                assert response.status == 200
                assert await response.json() == {}
        assert fake_onebot.find("send_msg", user_id=20001)[-1]["message"] == "pong:v1"

        # Public help includes plugin help.
        fake_onebot.clear()
        await runtime.submit_event(private_event("bogus"))  # plugin ignores
        await runtime.submit_event(group_event("/帮助"))
        assert fake_onebot.find("send_msg", group_id=30001)

        # Hot reload code without restarting the bot process or transport.
        source.write_text(code_v1.replace("pong:", "pong2:"), encoding="utf-8")
        result = await runtime.manager.reload_code("demo")
        assert result.ok, result.message
        fake_onebot.clear()
        await runtime.submit_event(private_event("ping"))
        assert fake_onebot.find("send_msg", user_id=20001)[-1]["message"] == "pong2:v1"

        # State reload hook.
        fake_onebot.clear()
        await runtime.submit_event(private_event("/plugin reload-config demo", uid=10001))
        assert "已重载 demo" in fake_onebot.find("send_msg", user_id=10001)[-1]["message"]

        # Disable removes the handler and its timer/backup registrations.
        result = await runtime.manager.disable("demo")
        assert result.ok
        assert "demo" not in runtime.manager.active
        assert runtime.manager.enabled == []
        assert "demo" not in runtime.backup.snapshot()
        fake_onebot.clear()
        await runtime.submit_event(private_event("who"))
        assert fake_onebot.sent_messages() == []
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_group_policy_and_legacy_alias(fake_onebot, tmp_path: Path):
    code = """
from shinxbot import Plugin
class Demo(Plugin):
    name = "demo"
    async def on_message(self, message, meta):
        if message.text == "hi":
            await self.ctx.bot.send("hello group", meta)
PLUGIN = Demo
"""
    write_plugin(tmp_path, code)
    runtime = await start_runtime(fake_onebot, tmp_path)
    try:
        assert (await runtime.manager.enable("demo")).ok
        gid = 30001
        fake_onebot.roles[(gid, 20001)] = "admin"
        fake_onebot.roles[(gid, 20002)] = "member"

        # Group admin blocks via new bilingual command.
        fake_onebot.clear()
        await runtime.submit_event(group_event("/群 屏蔽 demo", uid=20001))
        assert "已屏蔽插件" in fake_onebot.find("send_msg", group_id=gid, user_id=20001)[-1][
            "message"
        ] or any(
            "已屏蔽插件" in m.get("message", "")
            for m in fake_onebot.find("send_msg", user_id=20001)
        )
        assert runtime.is_plugin_blocked(gid, "demo")
        assert (tmp_path / "data" / "core" / "groups.json").exists()
        fake_onebot.clear()
        await runtime.submit_event(group_event("hi"))
        assert fake_onebot.sent_messages() == []

        # Regular member cannot change policy.
        fake_onebot.clear()
        await runtime.submit_event(group_event("/群 重置", uid=20002))
        assert any(
            "权限不足" in m.get("message", "") for m in fake_onebot.find("send_msg", user_id=20002)
        )
        assert runtime.is_plugin_blocked(gid, "demo")

        # Status and whitelist mode.
        fake_onebot.clear()
        await runtime.submit_event(group_event("/group status", uid=20001))
        assert any(
            "黑名单模式" in m.get("message", "")
            for m in fake_onebot.find("send_msg", user_id=20001)
        )
        fake_onebot.clear()
        await runtime.submit_event(group_event("/group whitelist demo", uid=20001))
        assert runtime.policy(gid).mode == "whitelist"
        assert not runtime.is_plugin_blocked(gid, "demo")
        fake_onebot.clear()
        await runtime.submit_event(group_event("hi", uid=20002))
        assert any(
            "hello group" in m.get("message", "")
            for m in fake_onebot.find("send_msg", group_id=gid)
        )
        assert any(
            "hello group" in m.get("message", "")
            for m in fake_onebot.find("send_msg", group_id=gid, user_id=20002)
        )

        # Legacy bot.* aliases require @bot in group and preserve old wording.
        fake_onebot.clear()
        await runtime.submit_event(group_event("bot.unblock demo", uid=20001))
        assert runtime.policy(gid).mode == "whitelist"  # no @bot => ignored
        fake_onebot.clear()
        await runtime.submit_event(group_event("[CQ:at,qq=10000] bot.blockclear", uid=20001))
        assert runtime.policy(gid).mode == "blocklist"
        assert not runtime.is_plugin_blocked(gid, "demo")
        assert any(
            "已清除屏蔽功能" in m.get("message", "")
            for m in fake_onebot.find("send_msg", group_id=gid)
        )
    finally:
        await runtime.stop()
