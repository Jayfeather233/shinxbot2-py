from __future__ import annotations

from pathlib import Path

import pytest

from shinxbot.config import AppConfig
from shinxbot.paths import RuntimePaths
from shinxbot.runtime import BotRuntime

EXPECTED_BUILTINS = {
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


@pytest.mark.asyncio
async def test_fresh_root_enables_and_loads_all_37_default_plugins(fake_onebot, tmp_path: Path):
    config = AppConfig()
    config.onebot.api_base = fake_onebot.api_base
    config.onebot.listen_host = "127.0.0.1"
    config.onebot.listen_port = 0
    config.onebot.access_token = "token"
    config.onebot.request_timeout = 5.0
    config.admin.operators = [10001]
    config.recovery.enabled = False
    runtime = BotRuntime(RuntimePaths.at(tmp_path), config)
    await runtime.start()
    try:
        assert len(EXPECTED_BUILTINS) == 37
        assert set(runtime.manager.active) == EXPECTED_BUILTINS
        assert set(runtime.manager.enabled) == EXPECTED_BUILTINS
        assert runtime.manager.errors == {}
        registry = tmp_path / "data/core/plugins.json"
        assert registry.exists()
        # All plugins came from the same contract and expose their id.
        for name, loaded in runtime.manager.active.items():
            assert loaded.plugin.name == name or type(loaded.plugin).name == name
            assert loaded.source.entry.exists()

        fake_onebot.clear()
        await runtime.submit_event(
            {
                "post_type": "message",
                "message_type": "private",
                "user_id": 10001,
                "message_id": 77,
                "message": "/plugin list",
            }
        )
        listing = fake_onebot.find("send_msg", user_id=10001)[-1]["message"]
        assert "已加载 37" in listing
        assert "openai" in listing and "talkative" in listing

        fake_onebot.clear()
        await runtime.submit_event(
            {
                "post_type": "message",
                "message_type": "private",
                "user_id": 10001,
                "message_id": 78,
                "message": "/管理帮助",
            }
        )
        help_text = fake_onebot.find("send_msg", user_id=10001)[-1]["message"]
        assert "功能插件管理命令" in help_text
        assert "approve.help" in help_text or "approve.status" in help_text
        assert "date.help" in help_text
        assert "/plugin install" in help_text

        # The exported plugin SDK is usable by every built-in.
        from shinxbot import Plugin

        assert all(isinstance(item.plugin, Plugin) for item in runtime.manager.active.values())
    finally:
        await runtime.stop()
